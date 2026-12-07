# Architecture

## Review lifecycle

`fluffle` is a host-side program that starts a short-lived Docker container for each CodeRabbit
review. The host decides *whether* a review may start (profile, quota, repository mapping). The
container decides nothing else: it runs `coderabbit review` on a read-only bind mount of the repository,
using one profile's credentials, and writes its output to a folder the host reads.

```
 fluffle review <repo>
      │
      ▼
 cli.py ──► review.py ──► checks: repo mapped to a profile, quota, Git repository
      │          │
      │          ├──► state.py: running entry (running/<id>.json)
      │          │
      │          ▼
      │     docker.py: docker run --rm (read-only repo, profile credentials, reviews folder)
      │          │         │
      │          │         └── image: entrypoint.sh
      │          │               ├── flock on the profile ledger (the quota is enforced here)
      │          │               └── coderabbit review ... ──► reviews/<id>.txt
      │          │
      │          ▼
      │     state.py: run index (data/runs.csv), finished entry removed from running/
      │
      └──► dashboard.py (optional): reads state, starts and stops reviews, serves logs and reports
```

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
| `config.py` | `profiles.conf` parser | Records: `root`, escaped `root-json`, `state`, `context`, `profile`, `repo`. Errors name the line. |
| `review.py` | one review from start to result | `select_repo` is the only place a repository is matched to a profile. `_wait_for_slot` only runs with `--wait`. |
| `batch.py` | jobs file parser and per-profile concurrency | This module bounds concurrent jobs globally and per profile. |
| `docker.py` | every `docker` invocation | Hardening flags are defined here and nowhere else. |
| `state.py` | the files: ledger, run index, running entries, logs, locks | `file_lock` is a cross-platform OS lock on a stable file, released when its descriptor closes. |
| `onboard.py` | GitHub identity, remote parsing, `profiles.conf` writes | `gh` is the only source of identity. Writes keep a `.bak` and roll back if the result does not parse. |
| `dashboard.py` | HTTP server on 127.0.0.1 and the page template | Host check, action header, and a strict CSP. The page has no external resources. |
| `image/entrypoint.sh` | in-container quota check and `coderabbit review` | Runs as a non-root user. Exit 64 for unknown commands, 75 for quota. |

## Files on disk

State folder (default `~/.fluffle/state`, or the `state` record in `profiles.conf`):

```
secrets/<profile>/home/     CodeRabbit login for one profile. Read-only into review containers.
data/<profile>/.ledger      epoch-second and unique reservation ID per review started; the hourly quota reads it.
data/<profile>/<id>.txt     the output of one review.
data/runs.csv               the run index: one row per container run.
data/evidence/<id>.json    structured evidence for new runs.
data/.fluffle-requests/     grouped request snapshots, records, runs, and Git packs.
running/<id>.json          a review in progress, or queued (status: waiting).
running/<id>.log           the live output of a review in progress; moved to logs/ when it ends.
running/<id>.cancel        stop intent for a queued or running review.
logs/<id>.log              the output of a finished review, kept seven days for the dashboard.
launches/<stamp>.log       output of a review started from the dashboard.
```

The grouped request store uses a hidden state namespace so every valid profile name remains
available. On upgrade, `records`, `runs`, `packs`, and the lock move from the former
`data/requests` store; any profile reports or ledger files in that directory stay in place.

Settings folder (default `~/.fluffle`): `profiles.conf`.

Everything under `secrets/` is credential material. Nothing reads it except the runner, and nothing
prints or copies it.

## Quota

- Each profile has a rolling-hour review target. New profiles default to 20.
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

- Each review container mounts only its profile's credential folder, read-only, and the repository,
  read-only. Git metadata for linked worktrees is mounted read-only too.
- Containers run with `--read-only`, `--cap-drop ALL`, `no-new-privileges`, a size-limited tmpfs,
  and the host user's UID.
- The dashboard listens on 127.0.0.1 only, refuses foreign `Host` headers, and requires a custom
  header on every action request. Report and log text is inserted with `textContent`.
  Profile creation and mapping use the onboarding settings lock and backup. Sign-in verification
  returns a boolean for the selected profile. Any login challenge or credential goes through the terminal.
- The browser login runs in a container with only that profile's credential folder mounted.
- `--api-key` is passed through and redacted in dry-run output. It is visible to other processes of
  the same user while the review runs.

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

The request store records each attempt before dispatch. A run has its own ID,
provider, profile, status, and reason when available. Reports and evidence use
the same ID and storage as single-run reviews. Legacy history IDs continue to
resolve their original reports.

The CLI and dashboard use the same coordinator. CodeRabbit profiles keep
separate authentication, quota checks, and results. One run can be refused,
stopped, or retried while the others continue. A retry adds an attempt with its
own run ID. Dashboard workers wait for a start signal until the request store
records their PID. When Fluffle finds a dead launcher it can settle an
unclaimed attempt. A grouped worker creates its container before starting it
by ID. Before the daemon probe, Fluffle snapshots the selected Docker context,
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
[Multi-review roadmap](../ROADMAP.md#next-multi-review-requests)

## Platform notes

- macOS and Linux use the POSIX file modes and user IDs. Windows has no POSIX modes; the
  state folder is protected by the user's profile permissions and disk encryption. Those lines
  carry `pragma: no cover` and are exercised by the Windows CI job.
- Docker Desktop, Colima and Docker Engine all work with `--docker-context` (or `context` in
  `profiles.conf`).

## Testing

- Run tests with `uv run --locked python -m unittest discover -s tests -t .`. No test starts a container, calls GitHub, or touches the network.
- `tests/support.py` builds a temporary workspace (settings, a root folder, a state folder).
- Docker, `gh` and `ssh` are replaced by patches at the module level in `docker.py`,
  `onboard.py` and `cli.py`.
- The gate runs the suite under `coverage` with branch coverage and fails below 100 %.

The wheel includes the Dockerfile and entrypoint alongside the CLI. Fluffle resolves the image
folder relative to the installed module. See [the release guide](RELEASING.md) for artifact checks.
