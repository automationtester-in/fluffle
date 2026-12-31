# Architecture

## Review lifecycle

`fluffle` is a host-side program that starts a short-lived Docker container for each CodeRabbit
review. The host resolves the profile and repository mapping, checks the scope, and waits for a
slot only with `--wait`. The container checks sign-in and the pinned HEAD, records the review in the
profile's ledger (warning at the target unless `--wait` is set), runs `coderabbit review` on a
read-only bind mount of the repository with one profile's credentials, and writes the report to
the profile's report folder.

```
 fluffle review <repo>
      │
      ▼
 cli.py ──► review.py ──► checks: repo mapped to a profile, scope, Git repository; waits only with --wait
      │          │
      │          ├──► state.py: running entry (running/<id>.json)
      │          │
      │          ▼
      │     docker.py: docker run --rm (read-only repo, profile credentials, reviews folder)
      │          │         │
      │          │         └── image: entrypoint.sh
      │          │               ├── flock on the profile ledger (advisory by default; refuses only with --wait)
      │          │               └── coderabbit review ... ──► data/<profile>/<id>.txt
      │          │
      │          ▼
      │     state.py: run index (data/runs.csv), finished entry removed from running/
      │
      └──► dashboard.py (optional): reads state, starts and stops reviews, serves logs and reports
```

## Batch scheduling

Before starting reviews, Fluffle groups jobs by profile and records each job’s position
in the input file. Up to `--jobs` workers take turns picking from eligible profiles.
A worker takes one job from the front of a profile’s queue and moves that profile to
the back of the rotation if it still has capacity and pending jobs. A full profile
rejoins when a review finishes. Each worker has one future for the whole batch.
Waiting jobs need only their input positions. Ctrl+C signals active reviews to stop
and leaves unassigned positions at exit 130.

## Upstream commands

`fluffle upstream` sends an argument vector to CodeRabbit through a disposable Docker
container. Its stdin, stdout, stderr, and exit status go directly to the caller. This path
does not attach the review ledger or report directory. Reviews continue through the
review lifecycle above.

The profile home and optional repository are mounted read-only by default. The upstream
runner creates a temporary writable home for CodeRabbit runtime files. Account management
commands and explicit `--persist-home` calls can write the selected private profile home.
Only `--write-repo` makes the selected repository writable.

## Modules

| Module | Responsibility | Notes |
|---|---|---|
| `cli.py` | argument parsing, each command, the front page, error-to-exit-code mapping | The argument parser supplies help and shell completion before loading profile settings. |
| `config.py` | `config.toml` reader and writer, `profiles.conf` converter | Settings: `root`, `state`, `context`, `[runner-limits]`, `[profiles.NAME]` with `reviews-per-hour` and `repos`, optional `[defaults."PATH"]` for each mapped repository. Errors name the setting. Writes render a fixed, sorted order. The old line parser is used only to convert. |
| `review.py` | one review from start to result | `select_repo` is the only place a repository is matched to a profile. `_wait_for_slot` only runs with `--wait`. |
| `batch.py` | jobs file parser and per-profile concurrency | Bounds concurrent jobs within one batch, globally and per profile. Standalone reviews have no global cap. |
| `grouped.py` | grouped request coordinator: start, add, retry, stop, recovery | Shared by the CLI and dashboard. One active attempt per provider and profile. |
| `request_store.py` | saved inputs: Git packs, patches, request and attempt records | Captures and restores frozen input; refuses LFS, submodule edits, and replace refs. |
| `setup.py` | `fluffle setup`: Git and Docker checks, install and start commands, image build | Runs fixed package-manager and runtime commands only after confirmation or `--yes`. |
| `gitenv.py` | environment for Git commands in checkouts Fluffle does not own | Removes `GIT_DIR`, `GIT_WORK_TREE`, and similar variables, and pins Git settings that start programs (see [Security model](#security-model)). |
| `docker.py` | every runtime `docker` invocation (CI and `setup` call Docker directly) | Hardening flags are defined here and nowhere else. |
| `state.py` | the files: ledger, run index, running entries, logs, locks | `file_lock` is a cross-platform OS lock on a stable file, released when its descriptor closes. |
| `onboard.py` | GitHub identity, remote parsing, settings writes | `gh` is the only source of identity. A write is validated first, then the previous file is copied to a new timestamped file in `backups/` before the settings are replaced; the backup is removed again only if the settings provably did not change. `add`, `map`, `unmap`, `profile`, `root set` and the dashboard all save through this path. |
| `hosted.py` | Reviews that apps posted on a GitHub pull request | The `hosted` command only reads GitHub via `gh`. Only `greptile --post` sends a fixed mention to an explicitly named open PR. |
| `policy.py` | private review policy (`reviewers.toml`), snapshots, frozen diffs, `CheckSet` | Optional and advisory. Images must be pinned by ID; repository-supplied commands are rejected. |
| `scanners.py` | fixed arguments and output parsers per optional scanner | Findings are normalized to path, line and rule; unparseable output is a failed check, not a pass. |
| `admission.py` | cross-process admission against CPU and free memory | Explains each wait, names the processes that hold the slots (`admission-N.owner`), and resumes when capacity returns. Never removes a lock. |
| `archive.py` | `fluffle archive` export, verify, show, restore | Manifest with size and SHA-256 per file; optional `age` encryption; no credentials or live state. |
| `retention.py` | `fluffle prune` | Holds the transition and request-store locks while deleting; never follows symlinks; history rows stay. |
| `worker.py`, `worker_client.py`, `worker_ssh.py` | remote Docker worker pilot | The SSH transport passes one bounded JSON envelope; the worker chooses every command and mount. |
| `dashboard.py` | HTTP server on 127.0.0.1 and the page template | Per-launch token, Host and POST origin checks, action header, and a strict CSP. The page has no external resources. |
| `image/entrypoint.sh` | in-container sign-in, HEAD and quota checks, then `coderabbit review` | Runs as the host user's UID on POSIX (the image default user elsewhere). Exits: 64 bad input, 75 slot taken with `--wait`, 76 CodeRabbit plan limit, 77 HEAD moved after pinning, 78 not signed in, 143 on TERM. |

## Files on disk

State folder (default `~/.fluffle/state`, or the `state` setting in `config.toml`):

```
secrets/<profile>/home/     CodeRabbit login for one profile. Read-only into review containers.
secrets/.api-keys/<pid>-<random>/  0700 folder holding one review's API key file; removed when the review ends.
data/<profile>/.ledger      epoch-second and unique reservation ID per review started; the hourly quota reads it.
                            The runner can write it, so the local target is advisory, never a security control.
data/<profile>/<id>.txt     the output of one review.
data/runs.csv               the run index: one row per container run.
data/<profile>/.coderabbit-limit.json  the last structured CodeRabbit plan refusal and its reset time.
data/<profile>/.ledger.lock lock for the ledger.
data/.runs.lock             lock for the run index.
data/evidence/<id>.json    structured evidence for new runs. The name `evidence` is reserved for this folder,
                            including names that differ only by letter case.
data/.fluffle-requests/     grouped requests: records/<id>/ (request.json, runs.json, objects.pack,
                            changes.patch) and packs/ (shared Git packs).
docker-targets/<req>/<run>/ private Docker client config (including TLS material) pinned for one attempt.
running/.transition.lock    lock for running-entry state changes.
dashboard.html              the static snapshot written by `fluffle dashboard`.
running/<id>.json          a review in progress, or queued (status: waiting).
running/<id>.log           the live output of a review in progress; moved to logs/ when it ends.
running/<id>.cancel        stop intent for a queued or running review.
logs/<id>.log              the output of a finished review, kept seven days for the dashboard and CLI.
scans/scan-<random>/       copy of the working files for offline checks, removed when they finish.
launches/<stamp>.log       output of a review started from the dashboard or with `request start --detach`.
data/.pruned.json           run ID to the reports, evidence and logs `fluffle prune` removed, with the time.
```

A dashboard refresh reads the whole CSV, but filters, sorts and pages it on the server, and reads
evidence and reports only for the page of runs and the saved request that are open, plus the newest
run's evidence for the **Last run** note.

For a single report, `fluffle logs` and the dashboard read the CSV in chronological
order and stop at the first matching ID. A last-row match or miss still scans the
whole index. Memory depends on record size, not history length. The CLI can read
a retained log even if the run has no index row.

The grouped request store uses a hidden state namespace so every valid profile name remains
available. On upgrade, `records`, `runs`, `packs`, and the lock move from the former
`data/requests` store; any profile reports or ledger files in that directory stay in place.

Settings folder (default `~/.fluffle`): `config.toml`, its lock file, and `backups/` (every earlier version of the settings, owner-only, never deleted by Fluffle). A pre-release `profiles.conf` may remain there for older builds; once `config.toml` exists, Fluffle ignores it.

Everything under `secrets/` is credential material. Review containers mount it read-only. `login`
and `upstream` use a temporary writable copy, and `status --show-account` prints the account
identity in your terminal. `docker-targets/` can also hold Docker TLS material. Retained logs in `logs/` are
deleted after seven days, when a later review finishes, and launch logs after seven days, when the
dashboard or `request start --detach` launches another review.

`fluffle prune` (`retention.py`) removes the rest on request. It holds `running/.transition.lock`
and the request store lock while it decides and deletes, so a review cannot start or claim an attempt
in between. It skips anything whose run ID has a `running/` entry, every artifact of a request with a
pending, running, or cleanup-pending attempt, and anything reached through a symbolic link below the
state root. A cached pack is removed under its own capture lock; a capture holding it keeps it.
Each saved request keeps its own copy of its pack, so cache removal never breaks a request.

History is not pruned. `runs.csv`, `request.json`, and `runs.json` stay. Removed reports, evidence
and logs are listed in `data/.pruned.json`, so `fluffle logs`, the dashboard and `/report/<id>` say
"pruned". A pruned saved input sets `input_expired_at` in `request.json` before the pack and patch
are deleted. `RequestStore.add_runs` checks it under the store lock and `materialize` checks it too,
so `request add`, `request retry`, the dashboard API and a worker refuse that request.

Create-fence containers are never-started placeholders that reserve an attempt's container name
after an uncertain `docker create`. `docker.list_fence_containers` lists them by label on the
selected Docker context. Because a fence must stay until the daemon restarted or an administrator
confirmed the old create is gone, prune removes old fences only with `--remove-fences`, by exact ID
and without `--force`. When the context cannot be read, prune reports the row as skipped. Launch logs
are named by launch rather than by run, so prune keeps all of them while any review is active.
Removal records are written even when a later prune stage fails.

## Quota

- Each profile has a rolling-hour review target. New profiles default to 3, CodeRabbit's
  Free-plan CLI limit; raise it to match the account's plan.
- Without `--wait`, the container checks and updates the ledger under `flock`. It warns at the target
  and submits the review. CodeRabbit can refuse under its own plan limit.
- When CodeRabbit reports a structured plan-limit refusal before reviewing, the container refunds
  the ledger stamp. Other review failures retain their stamp.
- With `--wait`, only the host waits (`review._wait_for_slot`). The container always starts with
  `WAIT_FOR_SLOT=0`. If the container refuses with exit 75 after the host saw a free slot, nothing ran: the
  runner pauses, waits again, and records no run for that attempt. It appends the next attempt to
  the same live log so the dashboard's byte offsets remain valid.
- The dashboard counts a start as admitted only when the container prints `Admitted:`. A launch that stops
  before that line is shown as refused, with the runner's reason, not as finished. The launch ID is
  also the review request ID, so the dashboard can check the live or retained review log if the
  launch log missed the admission line.
- `--profile NAME` changes the profile for one run only. The repository's mapping is unchanged, and the
  override has the same quota check as a mapped profile.

## Security model

- Each review container mounts its profile's credential folder and the repository read-only, and
  the profile's report folder (`data/<profile>`) read-write. Git metadata for linked worktrees is
  mounted read-only too. When the checkout has external Git metadata and initialized submodules,
  the runner reproduces the relative layout of the two directories under `/fluffle-tree`. It mounts
  only those directories. The original absolute Git mount still serves the top-level `.git` pointer,
  and `/repo` still holds the checkout for other options that name files there.
  The host translates absolute `--dir /repo/…` arguments to checkout-relative paths after validation.
- `review.admit_metadata` decides whether a checkout's Git metadata is its own, so that a prepared checkout cannot
  bring another local repository's history into a review. It allows what is known to be harmless: no link
  in the Git directory outside a few folders that hold no history, no objects or refs kept in another place, no
  symbolic ref outside `refs/`, and a separate Git directory only inside the root folder and when its own
  `fluffle.checkout` or `core.worktree` setting names the checkout. What it cannot read, it refuses.
  It repeats this for every populated submodule, at any depth. A submodule's Git directory may also lie in its
  parent's checked Git directory, which for a linked worktree can be outside the root folder. `--dir` must stay in
  the checkout or in an admitted submodule, by Git's own answer. All of this runs again after every wait, before Git
  reads the checkout. Fluffle compares Git's common and per-checkout directories with the checked directories
  using `samefile`. If neither Git query returns a path, the filesystem checks still apply. A single
  missing answer, a timeout or a failure to start Git causes refusal. Before launch and before saving
  a request, Fluffle repeats admission and compares both directories by device and file number.
- Containers run with `--read-only`, `--cap-drop ALL`, `no-new-privileges`, a size-limited tmpfs,
  and the host user's UID on POSIX. They have unrestricted network access, which CodeRabbit
  needs. Review, login, upstream and usage containers get `--memory`, `--cpus` and `--pids-limit`
  from `docker.limit_args` (4 GiB, 2 CPUs and 1,024 processes by default; the `[runner-limits]` table
  in `config.toml` overrides or turns each off). The short `status` probe and `coderabbit-version`
  check run without them. The hardening protects the host from the container; it does not stop the CodeRabbit CLI from sending source to CodeRabbit,
  which is its job.
- Git config trust model. Fluffle trusts your Git installation, your system and global Git config,
  and the environment you start it with. It does not trust config that lives in a reviewed
  checkout: `.git/config`, `config.worktree`, every file they include, and the same files of each
  populated submodule at any depth (`.git/modules/<name>/config`, nested `modules/` folders, or a
  submodule's own `.git` folder). Such settings can name programs that Git starts on its own, so
  neither host Git calls nor the runner run them.
  - Every host Git call takes its environment from `gitenv.git_checkout_environment()`, which adds
    `GIT_CONFIG_COUNT` overrides (they win over every config file): `core.fsmonitor=false`,
    `core.hooksPath` set to the null device, `core.pager=cat`, empty `core.askPass` and
    `credential.helper`, `protocol.allow=never`, `gc.auto=0`, `maintenance.auto=false`,
    `core.multiPackIndex=false`, `log.showSignature=false`, `gpg.program`, `gpg.ssh.program`, and
    `gpg.x509.program` set to `false`, `commit.gpgSign=false`, `tag.gpgSign=false`, and `submodule.recurse=false`, plus
    `GIT_TERMINAL_PROMPT=0`, `GIT_NO_LAZY_FETCH=1`, and an empty `GIT_ALLOW_PROTOCOL`, which allows no
    transport and makes Git ignore every `protocol.*` setting. A unit test checks that every `git`
    subprocess in `src/fluffle` passes an explicit environment.
  - Commands that read working files (`status` in capture and the file-count warning, `add` in
    the private capture index) also empty `clean`, `smudge`, and `process`, and clear `required`,
    for each filter driver defined in the checkout's local or worktree config. `status` and `add`
    start Git inside each submodule, where that submodule's own config applies, so
    `gitenv.untrusted_filter_drivers` also reads it: for every gitlink in the index whose `.git`
    resolves (`git rev-parse --resolve-git-dir`, the check Git uses before entering), it reads the
    submodule's local and worktree config with `git -C <submodule> --git-dir=.git config`, as Git's
    own child process would, and follows that submodule's gitlinks in turn. Nothing in a submodule
    is run (no `git submodule foreach`), and each folder is read once. Git passes `GIT_CONFIG_COUNT`
    to the Git processes it starts in submodules, so the same overrides disable those drivers there.
    The file-count warning also passes `--ignore-submodules=dirty`, so it never enters a submodule.
    Drivers from your global or system config, such as Git LFS, are left alone. If the checkout or a
    submodule defines a driver with the same name, the overrides carry your values instead of empty
    ones. If yours has only `clean` and theirs sets `process`, Git cannot run yours, so files that use
    it are refused instead of saved unfiltered. LFS content is still refused for saved requests.
    The lookup uses `git config --show-scope`, and the overrides travel in `GIT_CONFIG_COUNT`, so Fluffle
    needs Git 2.31 or newer (`fluffle setup` checks the
    version). If it fails, saving a request stops with an error and the file-count warning skips
    `status`, so no filter runs. The overrides include empty values, so they are passed as `env=`
    and never copied into `os.environ`, where Windows would drop them.
  - Fluffle's own diffs pass `--no-ext-diff --no-textconv`. Restored request checkouts use a fresh
    config, an empty template, and no global or system config.
  - The runner entrypoint applies the same overrides inside the container before admission, so
    the CodeRabbit CLI's Git commands inherit them. Filter drivers from the checkout's config are
    disabled, and its `diff.<driver>.textconv` commands are replaced with `cat`. It walks populated
    submodules the same way as the host and handles each one's config alike. Git cannot switch
    off an external diff command through config, so a checkout whose own config, or a submodule's,
    sets `diff.external` or `diff.<driver>.command` is refused with exit code 64 before it uses a slot.
    A saved request (`fluffle request start`) reviews a restored copy without that config. If the
    runner cannot read the config or index of the checkout or of a submodule it would enter, it
    also refuses with exit code 64.
  - `review` (`review.reject_state_inside_checkout`), `upstream --repo`, and grouped requests refuse
    a checkout that contains the state folder, which holds every profile's sign-in and API key files.
- The dashboard listens on 127.0.0.1 only, refuses foreign `Host` headers, and requires a random
  per-launch token on every endpoint. The initial URL carries the token; the page sends it in a
  request header to APIs, reports, and logs. POST requests also require an exact same-origin
  `Origin` and `Sec-Fetch-Site: same-origin`, plus the action header. The URL is a bearer secret:
  anyone who obtains it can use the dashboard until it stops, and restart rotates the token.
  For `--serve --open`, the browser launcher receives a file URL. A redirect page in a private
  temporary directory carries the dashboard URL. The server keeps the file available for
  asynchronous browser startup and removes it on normal shutdown or Ctrl+C. With `--open` the
  terminal shows only the address, without the token, unless the launcher reports that no browser
  opened; then it prints the full URL.
  The handler sets a 30-second socket timeout (`HANDLER_TIMEOUT_SECONDS`): each connection serves one
  HTTP/1.0 request and the page polls rather than streams, so an idle connection is dropped instead
  of holding a server thread.
  Report and log text is inserted with `textContent`.
  Replayed base values are allowlisted at the dashboard boundary and resolved by host Git with
  `--end-of-options`; file-count probes use only the resulting commit ID.
  Profile creation and mapping use the onboarding settings lock and backup. Sign-in verification
  returns a boolean for the selected profile. Any login challenge or credential goes through the terminal.
- The browser login runs in a container with only that profile's credential folder mounted.
- A review API key comes from `--api-key-file PATH`, `--api-key-file -`, or
  `FLUFFLE_CODERABBIT_API_KEY`. `review.reject_inline_api_key` refuses `--api-key` in review
  arguments (in `cmd_review` before a key is read, in `batch.parse_jobs` per line, and again in
  `review.run_review` for any other caller). On a Linux host, `review.warn_api_key_exposure` prints
  one warning per `review` or `batch` command. `review.run_review` writes the key through `State.api_key_file` to a 0600 file in a
  new 0700 folder `secrets/.api-keys/<pid>-<random>/` (beside the profile logins, so any Docker
  setup that mounts credentials can mount it), mounts it read-only at
  `/run/secrets/coderabbit-api-key`, and sets only `CODERABBIT_API_KEY_FILE` to that path. The
  folder is removed on success, failure, Ctrl+C, and SIGTERM in the main thread. Each non-dry-run
  review first calls `State.sweep_api_keys`, which removes folders older than an hour whose
  process is gone (left by a hard kill). The entrypoint reads the file and passes `--api-key` to
  CodeRabbit inside the container. The key is never in the `docker` argv, `docker inspect`,
  evidence, the run index, or logs, and no state file holds it after the review. `login` and
  `upstream` pass their arguments to `docker run`, so `cli.reject_api_key_args` refuses
  `--api-key` there.
- State directories and files are created with owner-only modes (0700/0600) on first use,
  including `fluffle request start` and `fluffle dash`. The `dashboard.html` snapshot is written
  atomically and replaced with a private file if an older permissive copy exists.

## Exit codes

`review`, batch jobs, and grouped request attempts use the same terminal codes. Batch and
request execution return 130 if any attempt was interrupted. Otherwise they return the highest
failure code or 0 if all attempts succeeded. Request control commands have their own results. Run history
and runner evidence keep the underlying result for each attempt.

With `request start --detach`, the exit code covers only the handoff: 0 when the background worker
took over, 1 when it could not start. A mistake found before the handoff, such as an unknown profile
or a missing `--base`, still exits 2. Read each attempt's result with `request show`. If the command
fails without printing its JSON, for example because its output was closed, the worker may already
run: check `request list` before you start the request again.

| Code | Meaning |
|---|---|
| 0 | Completed, skipped, or dry run where supported. |
| 1 | Review execution failure, including Docker, image build, or daemon failure. |
| 2 | Usage or settings error. |
| 64 | Runner input is invalid, including a checkout whose own Git config sets an external diff command. |
| 75 | The runner refused a local slot. With `--wait`, the host waits again and returns the final outcome. The local target is advisory by default. |
| 76 | CodeRabbit refused under its plan limit and Fluffle refunded the local slot. |
| 77 | HEAD moved after Fluffle pinned it. |
| 78 | The profile is not signed in. |
| 130 | Interrupted. |

## Multi-review requests

A request owns a frozen input. Fluffle resolves the base and head and saves
the Git objects needed to reconstruct the checkout. If local edits were selected,
it also saves the patch and a checksum. Requests with the same repository,
resolved revisions, object format, and shallow boundary reuse a Git pack. Each
request retains its own link to the pack, with a copy on filesystems that lack
hard links. Keep the source checkout stable while
creating a request. Fluffle checks the branch and HEAD before publishing the
snapshot, but files can change while Git reads the working tree. A retry or
added reviewer gets a disposable checkout from private state, even if the source branch has moved.

The optional `hosted.json` beside `request.json` records app reviews and their commit scope at the
time of collection. The store replaces it atomically under its lock after checking the PR's repository,
base and head against the frozen committed request. Workers and archives omit this local snapshot.

The request store records each attempt before dispatch. A run has its own ID,
provider, profile, status, and reason when available. Reports and evidence use
the same ID and storage as single-run reviews. Legacy history IDs continue to
resolve their original reports.

The CLI and dashboard use the same coordinator. A local PR-Agent attempt
uses a fresh one-image check set on a restored request. The check gets the
patch alone. The attempt stores coverage, image and patch identity in evidence,
and records `pr-agent:local` in run history to distinguish it from any
CodeRabbit profile. Stop uses the check cancellation marker. A missing
provider in an older record means CodeRabbit. CodeRabbit profiles keep
separate authentication, quota checks, and results. One run can be refused,
stopped, or retried while the others continue. A retry adds an attempt with its
own run ID. Dashboard workers, and the worker that `request start --detach` leaves
behind, wait for a start signal until the request store records their PID. They
then read the settings file once, so an edit saved before that read sets the
runner limits and hourly target for the whole attempt. The worker also copies the
Docker context then, so changing where that context name points before the copy
moves the review to the new daemon. A foreground
`request start` uses the settings it loaded at the start. When Fluffle finds a
dead launcher it can settle an unclaimed attempt. A grouped worker creates its
container before starting it by ID.
Before the daemon probe, Fluffle snapshots the selected Docker context,
including TLS material, into a private config directory for that attempt. Build,
start, stop, and recovery commands use that snapshot. Fluffle keeps it until
Docker confirms cleanup. Fluffle records the create helper's PID before it can
invoke Docker. Recovery waits while that helper is alive. If a create times out
after it may have reached the daemon, Fluffle probes the original daemon.
Recovery removes a visible review container by ID. If the name is free,
Fluffle creates an inert marker under that exact name so Docker rejects a
late create. The marker uses the local runner image and has no mounts or
network. Fluffle never starts it. Keep containers labeled
`io.fluffle.create-fence=true` until the daemon process has restarted or
an administrator has confirmed the old create request is gone. If the daemon
is unavailable or the marker cannot be created, cleanup stays pending.
Terminal attempts with
unresolved cleanup remain eligible for recovery even when another profile is
still running in the same worker. Recovery checks the runner's history before
enabling Retry and keeps the original run ID, report and log.

[Dashboard acceptance criteria](DASHBOARD.md#acceptance-checks) ·
[Roadmap](../ROADMAP.md)

## Platform notes

- macOS and Linux use the POSIX file modes and user IDs. Windows has no POSIX modes; the
  state folder is protected by the user's profile permissions; disk encryption is recommended.
- Docker Desktop, Colima and Docker Engine all work with `--docker-context` (or `context` in
  `config.toml`).

## Testing

- Run tests with `uv run --locked python -m unittest discover -s tests -t .`. No unit test starts a container or calls GitHub or another external service; some tests use
  local Git, bash, Node, and loopback HTTP. The CI image job runs `tests/test-runner-auth.sh` against
  a real container.
- `tests/support.py` builds a temporary workspace (settings, a root folder, a state folder).
- Docker, `gh` and `ssh` are replaced by patches at the module level in `docker.py`,
  `onboard.py` and `cli.py`. `hosted.py` calls `gh` through `onboard.py`.
- The gate runs the suite under `coverage` with branch coverage and fails below 100 %.

The wheel includes the Dockerfile and entrypoint alongside the CLI. Fluffle resolves the image
folder relative to the installed module. See [the release guide](RELEASING.md) for artifact checks.

## Shared review policy

`review.run_review` loads [reviewers.toml](SCANNERS.md) from the selected state.
`policy.CheckSet` serializes snapshot checks and reuses successful results for profiles
dispatched together by the grouped coordinator. It caches each completed or
skipped check independently. Each new dispatch gets a fresh set.
`scanners` builds fixed commands and validates output. Patch reviewers share one diff capture and receive separate read-only mounts.
PR-Agent and Aider results are checked against added lines before saving evidence. Only `docker` launches
containers and samples their resource use. `admission` locks one slot per running
tool across processes and probes host load after acquiring the slot. Checks share
these slots with CodeRabbit. Before starting a scanner, Fluffle records its
container name under the slot lock, and its Docker socket unless it is the standard one. A later holder must confirm removal on
that socket before admitting work to that slot. `docker.scanner_host` finds the local socket of
the Docker the review uses. Neither scanner findings nor failures consume extra
CodeRabbit quota or change its exit code. Review evidence stores bounded metadata.
