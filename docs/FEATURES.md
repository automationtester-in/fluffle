# Fluffle features

What the current code does. Planned work is in the [roadmap](../ROADMAP.md); tasks a user can
complete are in [user journeys](USER-JOURNEYS.md).

Fluffle's primary reviewer is the CodeRabbit CLI in the runner image.
It also supports [local reviewers](SCANNERS.md) and [GitHub app reviews](#reviews-posted-by-apps). A *profile* is one CodeRabbit account with its own sign-in and hourly target.

## Machine setup and diagnostics

With no arguments, `fluffle` groups common commands by task, including `setup`, `list`,
`usage PROFILE`, and `batch FILE`. Below 72 columns, descriptions move under their commands.
**Get started** lists the onboarding path in order: `fluffle setup`, `fluffle add <repo>`,
`fluffle review <repo>`, then the dashboard. `fluffle setup`'s last line and the dashboard's
first-run screen name the same next step, `fluffle add <repo>`.

| Feature | Command | Notes |
| --- | --- | --- |
| Prepare the machine | `fluffle setup [--check] [--yes]` | Creates `~/.fluffle`, checks Git (2.31 or newer), `docker`, and the daemon, offers install or start commands (Homebrew and Colima on macOS, apt or dnf on Linux, winget on Windows), and builds the runner image, which with Docker needs the buildx plugin. When Docker is missing, setup includes `docker-buildx` with Homebrew (follow its plugin configuration note) and with apt when the local index lists a candidate. On Linux it offers `sudo systemctl enable --now docker` (Docker, when a `docker.service` unit exists) or `systemctl --user enable --now podman.socket` (Podman), never `podman machine start`, and explains the `docker` group when the daemon refuses the user. When Docker is unreachable and Colima's disk is still marked as in use after a crash, it names the disk and prints the command that clears the mark, and never clears it itself. Ends with the next step: `fluffle add <repo>`, or `fluffle review <repo>` once a repository is mapped. `--check` changes nothing. Without a terminal it asks nothing and prints the commands to run; `--yes` runs them. Converts a pre-release `profiles.conf` to `config.toml` after confirmation. |
| Check the environment | `fluffle doctor` | Python, Docker, settings, and permissions. |
| Validate settings | `fluffle check-config` (`check`) | Parses `config.toml` and prints mappings. Warns when a profile's target exceeds the plan CodeRabbit reports. |
| Runner version | `fluffle coderabbit-version` | The CodeRabbit CLI version in the runner image (pinned in `image/Dockerfile`, with the SHA-256 of that release's installer and the Debian base image's digest). |
| Shell completion | `fluffle completion bash\|zsh\|fish\|powershell` | Works without settings or Docker. |

## Profiles, accounts, and mapping

| Feature | Command | Notes |
| --- | --- | --- |
| Map a checkout | `fluffle add REPO [--profile NAME] [--limit N] [-y]` | Infers the profile from the `origin` GitHub owner using `gh` (your accounts, your organizations, other `gh` accounts, SSH host aliases via `ssh -G`). On first run, creates `~/.fluffle/config.toml` with the repository's parent as `root`. For a checkout mapped to another profile, `--profile` asks before moving it; without a terminal, with `--yes`, or when declined, nothing changes and the commands that move it are printed (with `--limit` for a new profile). Keeps the previous settings in `backups/`. Offers sign-in for a new profile. |
| Move or remove a mapping | `fluffle map REPO PROFILE`, `fluffle unmap REPO` | `map` needs an existing profile; for an unknown one it suggests `fluffle profile add NAME`. `unmap` names the profile the repository had when it saved, also works after the checkout was deleted, and leaves reports and the profile in place. |
| Profiles from the terminal | `fluffle profile add NAME [--limit N]`, `fluffle profile set-limit NAME N` | The hourly target must be a positive whole number (default 3). `profile add` prints the sign-in command and refuses a name that differs from an existing one only by case. `set-limit` reports the target it replaced. |
| Move the root folder | `fluffle root set FOLDER` | Refuses, naming the repositories, when a mapped repository is not a Git checkout at the same path under the new folder. Works when the old root is already gone. Mapped repository paths stay relative to root; they are not rewritten. A repository outside the root and a missing root folder both point here. |
| Sign in | `fluffle login PROFILE [--relogin]` | CodeRabbit's browser sign-in inside a disposable container. `--relogin` signs out and verifies before signing in again. |
| Sign-in state | `fluffle status [PROFILE] [--show-account]` | `--show-account` prints the CodeRabbit identity in the terminal. |
| Profiles and usage | `fluffle list [--json]` | Profiles, sign-in state, hourly use, provider plan limit if known, repositories. |
| Provider allowance | `fluffle usage PROFILE [--agent]` | CodeRabbit's own allowance and billing-period usage. |
| Provider commands | `fluffle upstream [--repo REPO] [--write-repo] [--persist-home] PROFILE -- CMD` | Runs an allowlisted CodeRabbit command (for example `auth org`, `usage`, `config`, `pullrequest`) in the runner. `review` and `update` are refused. |

Only GitHub owners are matched to an account. For a repository on GitLab, Bitbucket or another host, pass
`--profile`. Without it, `add` changes nothing, says where `origin` points (with the owner on gitlab.com and
bitbucket.org) and prints the command to run. The dashboard shows the same reason and lets you choose. A saved
request keeps only a GitHub origin, so CodeRabbit reviews a saved request from another host without knowing its
repository.

Every settings command validates the new settings, takes the settings lock, and keeps the previous
version in `backups/`.

A repository path means the same thing to `add`, `map`, `unmap`, `review`, `batch` jobs, `request start`, and
`upstream --repo`: an absolute path is used as given; a relative path is taken from the current
directory when that folder exists there, and otherwise from the configured `root`. The result
must be inside `root`.

Profile names are case-insensitively reserved when they would share Fluffle's internal state
folders. In particular, `evidence` is reserved for structured review evidence.

## Reviewing the current checkout

| Feature | Command | Notes |
| --- | --- | --- |
| One review | `fluffle review REPO [--profile NAME] [--wait] [--preflight] [--dry-run] [--max-files N] [--api-key-file PATH] [CodeRabbit options]` | Mounts the live checkout read-only. CodeRabbit options such as `--base`, `--dir`, `--uncommitted`, and `--agent` pass through. |
| API key | `--api-key-file PATH`, `--api-key-file -` (standard input), or `FLUFFLE_CODERABBIT_API_KEY` | Mounted read-only into the container from a private file under `secrets/.api-keys/` in the state folder, removed when the review ends (a later review sweeps folders left by a hard kill after an hour); only its path is in the container's environment. Never in the `docker` command line, `docker inspect`, the run index, evidence, or logs. A typed `--api-key VALUE` or `--api-key=VALUE` is refused in `review` (also after `--`), `batch` jobs files, `login`, and `upstream`, before any container starts. On a Linux host, `review` and `batch` warn once that CodeRabbit sees the key on its command line. |
| Dry run | `--dry-run` | Prints the container command. A key shows only as the `<temporary-key-file>` mount. |
| Container resource limits | `[runner-limits]` with `memory`, `cpus`, `pids` in `config.toml` | Review, login, upstream and usage containers run with `--memory=4g --cpus=2 --pids-limit=1024` by default. Each key overrides one limit; `none` turns it off. An invalid value stops before any container starts. Sizing for Colima and Docker Desktop: [README](../README.md#container-resource-limits). |
| Scope checks | automatic | Refuses a checkout that contains the state folder, Git metadata that is not the checkout's own (see below), and an unresolvable base before using a slot. Warns above 150 files (`--max-files`). Pins HEAD for local edits (`--uncommitted`, `--type uncommitted`, `--type=uncommitted`, `-t uncommitted`, or `-tuncommitted`) when no base is given and no branches have been fetched from `origin`. |
| Repository without commits | `--preflight` | Refuses before any container starts. Without it, the runner warns and runs. |
| Many reviews | `fluffle batch FILE [--jobs N] [--wait] [--api-key-file PATH]` | One job per line. Workers rotate among profiles below their concurrency target. Results follow file order. Ctrl+C cancels waiting jobs and stops active ones. |
| Linked worktrees | automatic | Live reviews preserve relative paths to initialized submodules, including nested ones. The checkout and shared Git directory stay read-only. |
| [Repository defaults](../README.md#repository-defaults) | `[defaults."projects/app"]` | Optional `scope` and `base` for CLI reviews, batch jobs and new CLI requests. `profiles` applies only to new CLI requests. Explicit scope or base replaces both defaults. Explicit profiles replace the list. |
| Started inside a checkout | automatic | Programs and Python modules in the current folder do not run on the host. Limits: [SECURITY.md](../SECURITY.md). |

Live reviews and dry runs check metadata before choosing a base or counting files. A review, an upstream command and a
saved request use a checkout only when its Git metadata is its own. Ordinary checkouts, linked worktrees and
submodules pass. A separate Git directory (`git init --separate-git-dir`) must be inside the root folder and name its
checkout, because Git does not record it: run `git config fluffle.checkout "$PWD"` in the checkout, and again if you
move it. Every submodule that Git enters must pass the same checks. `--dir` may select a folder of the checkout, by a path that stays inside it, or of
one of its submodules. Review any other repository inside it by its own path. Refused are a `.git` file that names
another repository, a link inside the Git directory (except `hooks`, `info`, `lfs` and `modules`), a symbolic ref
outside `refs/`, a `commondir` file in an ordinary checkout, a `core.worktree` or `extensions.refStorage` that names
another folder, a named pipe or a device, a folder that cannot be read, and control characters in its path. A shared
clone (`objects/info/alternates`) is refused too: run `git repack -a -d` in it, then remove that file.

### Pre-run estimates

Before a live review, Fluffle looks at the last 200 run records and uses those for the same
root folder, repository and profile. It matches equivalent scope arguments, runner image
ID after the build, limits, worker mode, optional check configuration and approximate change
size (1 file, 2–3, 4–7, 8–15 and so on). A directory filter limits the count to that directory. If another build
changes the runner image during a wait, the run does not count as a sample.
It needs a file count from Git and
scope arguments that Fluffle can replay. The count follows CodeRabbit's scope: local edits count with `--base` unless
`--committed` is given, and files that are not in Git count only with `--include-untracked`. Older records without a comparison key,
unsuccessful reviews and runs with reused, failed or partial checks do not count.
Fluffle checks the file count again before launch and omits the sample if the
size group has changed or the count is unavailable. If it already printed an estimate and
the size group or the runner image has changed, it says to ignore that estimate.

With at least five matching durations, Fluffle prints the median, observed
minimum and maximum, and sample size to standard error before dispatch. CPU,
peak RAM and reported USD cost each need five measurements of their own.
Unknown cost is distinct from a reported zero. The range describes past runs.
It is neither a guarantee nor a spending limit. Dry runs do not contribute samples.

## Hourly target and provider limits

- Each profile has a local hourly target (default 3 per rolling hour, CodeRabbit's Free-plan CLI
  limit), counted in a ledger inside the container under a file lock. Set it to the account's
  plan limit; CodeRabbit's limit is the one that applies.
- **Default is advisory.** At the target, Fluffle warns and submits anyway. CodeRabbit decides.
- `--wait` makes the host wait for a free slot and retry if another review took it first.
- A structured CodeRabbit plan refusal is recorded as `rate_limited`, refunds the local slot,
  and shows the reset time in `list` and the dashboard. A plain-text refusal keeps the slot.
- Fluffle never switches profiles automatically.

## Saved changes reviewed by several profiles (grouped requests)

| Feature | Command | Notes |
| --- | --- | --- |
| Start | `fluffle request start REPO [--profile A ...] [--base REF] [--uncommitted] [--include-untracked] [--wait] [--detach]` | Supply profiles and a committed base with flags or repository defaults. Local edits use saved HEAD as the base and save a checksummed patch. One request ID and one run ID per attempt. Blocks until every attempt finishes, or with `--detach` returns once a background worker has the attempts. Output is one JSON document; with `--detach` its attempts name the worker's process, and the hints go to stderr. |
| Inspect | `fluffle request show REQ [--json]`, `fluffle request list [--json]` | Tables, or JSON with `--json`. Tables show control characters in saved text as escapes such as `\x1b`. An attempt whose worker died shows as "worker exited"; retry it. `request list` warns to stderr and skips damaged saved records. |
| Add a reviewer | `fluffle request add REQ --profile C [--provider coderabbit] [--wait]` | Uses the saved input even after a branch switch. |
| Add a local reviewer | `fluffle request add REQ --provider pr-agent --profile local` | Requires the pinned [local image](PR-AGENT.md#local-policy-adapter). No sign-in, hosted fallback or hourly slot. The wait flag affects CodeRabbit only. |
| Retry | `fluffle request retry REQ RUN [--wait]` | New run ID linked to the earlier attempt. |
| Stop | `fluffle request stop REQ [RUN]` | JSON object keyed by run ID, with `stop_requested`, `docker_confirmed`, and saved `status`. Queued attempts stop without Docker. Running CodeRabbit attempts record intent before contacting their saved Docker target. A running local attempt sees the request itself. |

An explicit terminal attempt returns `stop_requested: false` and its current status. Bulk stop
returns only attempts that accepted the request. `docker_confirmed` is null when stopping
the attempt requires no Docker call.

- Any configured profile can review a request, mapped to the checkout or not.
- One active attempt per provider and profile per request. A retry preserves both.
- A local PR-Agent attempt receives a frozen diff. Evidence records the image, input digest when
  available, completion, reported omissions, locations and reuse. Partial or failed reports
  exit 1. An empty patch skips the check. Stopping it signals the offline check directly.
  It needs macOS or Linux and uses this machine's Docker, like every offline check, also when the
  selected Docker context is another machine.
- Grouped CodeRabbit attempts run in agent mode and use the profile's saved sign-in
  (API keys are not supported here).
- Each CodeRabbit attempt is pinned to the Docker daemon it started on. Recovery checks the worker's
  process identity and confirms container cleanup on that daemon before Retry.
- If the worker of a local attempt dies, Retry is possible at once. Its scanner is removed when the next
  check takes the same slot, so with several slots the old scanner can run on for a while.
- Refused inputs: Git LFS (any tracked LFS attribute), edits inside a submodule, replace refs.

## History and results

| Feature | Command | Notes |
| --- | --- | --- |
| Run index | `fluffle history` (`runs`) `[-n/--last N] [--wide] [--json]` | `--json` includes evidence. |
| Output | `fluffle logs ID` | Live output while running. For finished reviews, the report or, if unavailable, the retained log. |
| Stop | `fluffle stop ID` | Cancels a queued review or stops a started review. For grouped attempts, reports whether stop intent was recorded, whether Docker confirmed the stop, and the saved attempt status. Uses the attempt's saved Docker target. Unknown IDs point to `fluffle runs`. |
| Evidence | automatic | Per run: requested scope, observed base, provider review type, completion status. |
| Retention | `fluffle prune [--older-than AGE] [--dry-run] [--archive PATH [--identity-file FILE]] [--remove-fences]` | Deletes reports, evidence, retained logs, launch logs, saved request inputs, cached packs, and `docker-targets/` folders older than AGE (default 30d). Old create-fence containers are removed only with `--remove-fences`, after the daemon restarted. Skips active reviews, requests with unfinished attempts, and symbolic links. Keeps history rows and request records, and records what it pruned. With `--archive`, a saved input is deleted only when the verified archive holds it with matching checksums. Exit 1 if a removal failed. |

## Archive and remote worker

- `fluffle archive export`, `verify`, `show`, and `restore` preserve private artifacts, read saved results,
  and replay opted-in saved inputs.
  See [archive setup](ARCHIVE.md) for age encryption and historical limits.
- `fluffle worker prepare` freezes a request. `worker submit`, `status`, `stop`, and `fetch` operate
  on that attempt over explicitly enrolled OpenSSH. Omit the run ID when submitting a new
  attempt for the same request. Worker administrators set `--checkout-root` to isolate
  temporary Git checkouts on a separate filesystem. See [worker setup](REMOTE-EXECUTION.md).
- `request start` or `worker prepare` can save the verified active GitHub CLI account with
  `--record-github-account`. It is independent of the CodeRabbit login recorded privately when the runner sees it.

The [two-profile worker pilot](REMOTE-EXECUTION.md#live-result) passed on a Linux VM.
The k3s backend remains deferred pending tests of Pod replacement.

## Dashboard

`fluffle dashboard` (`dash`) writes a static `dashboard.html`. `--serve [--open]` serves a live
page on `127.0.0.1` (port 8765 by default).

- First run: choose the repository root, create a CodeRabbit profile, copy the sign-in
  command, check sign-in, map a checkout.
- Optional [browser notifications](DASHBOARD.md#completion-notifications) for finished reviews in the live tab.
- Start, stop, and rerun single reviews; create, add to, retry, and stop grouped requests.
- Live logs, inline reports (up to 5 MiB; larger reports link to the file), evidence,
  approximate queue position for waiting reviews, per-profile quota bars.
- After `fluffle prune`: "Report pruned" and "Evidence pruned" in history, and "Input expired" on
  a saved request whose input was pruned, with Retry and Add disabled.
- Search, filter and sort standalone history across pages of 25 reviews. Each refresh sends one
  page, within one second for 5,000 runs; [Dashboard](DASHBOARD.md#finished-standalone-runs) lists
  what it reads. Request and attempt IDs persist across launches. Their private links expire when the
  server stops.
- `--serve --open` launches a temporary redirect page to keep the token out of process arguments,
  and prints the address without the token. Without `--open`, or when no browser opens, the printed
  URL carries the token.
- A connection that sends nothing for 30 seconds is dropped. The page polls; nothing streams.
- Security: loopback only, random per-launch token on every endpoint, `Host` check, and
  same-origin `Origin` plus `Sec-Fetch-Site` checks on POST. CSP uses a per-page nonce; report
  text is inserted as text. Keep the printed access URL private.

Details: [dashboard guide](DASHBOARD.md).

## Exit codes

`review`, batch jobs, and grouped request attempts use the same terminal codes. Batch and
request execution return 130 if any attempt was interrupted. Otherwise they return the highest
failure code or 0 if all attempts succeeded. Request control commands have their own results. Run history
and runner evidence keep the underlying result for each attempt.

With `request start --detach`, the exit code covers only the handoff: 0 when the background worker
took over, 1 when it could not start. A mistake found before the handoff, such as an unknown profile
or a missing `--base`, still exits 2. Read each attempt's result with `request show`.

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

Any other code comes from the CodeRabbit CLI or the container runtime; 137 and 143 mean the
review container was killed or stopped without a recorded cancel. Exit 0 also covers a skipped review and a dry run. Automation that must know a review ran
should check the run record (`fluffle runs --json`), not only the exit code.

## Known issues

Tracked in the [roadmap](../ROADMAP.md). Until fixed:

- With an API key, the pinned CodeRabbit CLI receives it as `--api-key` inside the container. On
  a Linux host, other local users can read it from the process list while the review runs;
  `review` and `batch` print a warning there. Prefer browser sign-in on shared machines.
- On Windows, if you turned on case sensitivity for a folder, do not keep two root folders there
  whose names differ only by case: `fluffle unmap` can take a path in one for the same path in the
  other. Checkouts inside one root are told apart.
- A linked worktree made with `git worktree add --relative-paths` cannot be reviewed live, because its relative path
  does not lead to the Git directory inside the runner. Run `git worktree repair --no-relative-paths` in it first.

## Optional review checks

[Private review policy](SCANNERS.md) applies to CLI, batch and dashboard reviews.
Choose Ruff, Bandit, ShellCheck, zizmor, Gitleaks, OpenGrep, Semgrep CE, Trivy or
OSV-Scanner, with experimental local PR-Agent and Aider adapters. Both local adapters
reject reports with more than 100 findings or a location outside the added lines of
the frozen diff. Scanners use the
local socket of the Docker selected for reviews, including Colima, and compatible file access. Review evidence distinguishes skipped,
partial and failed checks and reports measured time, CPU, RAM, tokens and cost where
available. Static checks are advisory.

## Reviews posted by apps

`fluffle hosted REPO PR [--json]` reads a GitHub pull request through `gh` and shows, for each app that reviewed it,
the review of the newest commit, or else the app's latest review. **Reviewed** says `newest commit`, `OLDER COMMIT`
when commits were pushed since, or `UNKNOWN COMMIT` when GitHub names none. Replies in a thread do not count as
reviews. The commit is where the review was posted: an app may have read only the latest changes, not the whole pull
request. An app that reports only through a comment or a check is not listed. `--json` adds the file of each comment
and a link to it, but not its text or line.

To save the result, use `fluffle hosted REPO PR --save-to ID`. Choose an existing committed request whose
GitHub origin, base SHA and head SHA match the pull request exactly. Local edits cannot match. If the base
branch advanced, even an unchanged head is insufficient. An empty result or a mismatch leaves the previous
snapshot intact. A successful save replaces the request's one snapshot, including any older or unknown reviews.

`fluffle request show ID` reads that snapshot offline. With `--json`, the optional `hosted` field contains
the same data as `hosted --json` plus `saved_at_utc`. The newest commit and review states reflect the PR when
Fluffle collected the snapshot. Opening a saved request never refreshes it from GitHub. GitHub does not
establish which base an app reviewed. The snapshot stays in private local history,
including after input pruning. It is excluded from worker submissions and archives. It adds no attempts
and changes no review exit codes. If the snapshot is damaged, plain `request show` prints the request
and attempts first. Save again or remove only that request's `hosted.json` in the private state folder.

### Request a Greptile review

First authorize the GitHub App and enable the repository in Greptile. Check the active account with
`gh auth status` and check the [credit terms](REVIEWER-RESEARCH.md#greptile) before posting.

```bash
fluffle greptile alice-example/app 7         # offline preview
fluffle greptile alice-example/app 7 --post  # post @greptileai on the open PR
fluffle hosted . 7                          # check for results later
```

Only `greptile --post` writes to GitHub. It checks the named open PR and posts a
[documented mention](https://www.greptile.com/docs/quickstart) visible to readers of that PR.
Each invocation can post another comment and use credits. Success confirms the comment only.
Check GitHub before retrying if the command times out. Fluffle does not install the app, verify its
subscription or wait for a review. The comment requests a review of the PR as it changes and cannot
pin a commit. Use `hosted` to check the commit that actually received a review.
