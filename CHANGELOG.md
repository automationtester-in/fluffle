# Changelog

## Unreleased

- Pin every GitHub Action in CI, Security, and Publish to a full commit SHA (with the release
  in a comment for Dependabot), and stop checkouts from persisting the workflow token.
- Resolve repository paths the same way in `review`, `batch`, `request start`, `add`, and
  `upstream`: absolute as given, otherwise from the current directory if the folder exists
  there, otherwise from `root`. Root-relative paths now work for `review` and `batch` from
  outside the root.
- `fluffle setup` on Linux offers `sudo systemctl enable --now docker` after an apt install
  and `systemctl --user enable --now podman.socket` for Podman, never `podman machine start`.
  When the daemon refuses the user, it explains the `docker` group
  (`sudo usermod -aG docker $USER`, then log out and back in or `newgrp docker`) instead of
  offering a start command.
- One onboarding path: the README quick start (`uv tool install fluffle` or
  `pipx install fluffle`, `fluffle setup`, `fluffle add <repo>`, `fluffle review <repo>`),
  `fluffle setup`'s new `Next step:` line, the `fluffle` home screen's **Get started** group,
  and the dashboard's first-run note all name the same commands. A test keeps them in sync.
- Stop running programs named by a reviewed checkout's own Git config. Host Git calls and the
  runner override `core.fsmonitor`, hooks, the pager, credential and askpass helpers, transports,
  and automatic maintenance, and disable the checkout's filter and textconv drivers. The runner
  refuses a checkout whose own config sets `diff.external` or `diff.<driver>.command` (exit 64).
  When the checkout's config cannot be read, saving a request and the runner refuse instead of
  leaving filters enabled. Fluffle now needs Git 2.31 or newer, and `fluffle setup` checks it.
- Take the CodeRabbit API key from `--api-key-file PATH`, `--api-key-file -` (standard input), or
  `FLUFFLE_CODERABBIT_API_KEY` for `fluffle review` and `batch`. The key reaches the container as a
  private read-only file under the state folder's `secrets/.api-keys/` that is removed afterwards
  (a later review sweeps folders left by a hard kill), so it is no longer in the `docker` command
  line or `docker inspect`. `--api-key VALUE` still works but prints a deprecation warning and uses
  the same file. Missing, empty, or multi-line key sources are refused before any container starts.
- Add `fluffle prune [--older-than AGE] [--dry-run] [--archive PATH [--identity-file FILE]] [--remove-fences]`.
  It deletes reports, evidence, retained logs, launch logs, saved request inputs, cached Git
  packs, and pinned Docker targets older than the cutoff (30 days by default), and old
  create-fence containers when `--remove-fences` confirms the daemon restarted, and prints a table of what it found, removed, and kept. It skips queued and running
  reviews, requests with unfinished attempts, and symbolic links. Run history and request records
  stay. `fluffle logs`, the dashboard, and report links say when an artifact was pruned. A request
  whose saved input was pruned records `input_expired_at`; the dashboard shows "Input expired",
  and Retry and Add are refused in the CLI, the API, and the page. With `--archive`, saved inputs
  are deleted only when the verified archive holds them with matching checksums.
- Group common commands on the `fluffle` home screen and keep descriptions visible in narrow
  terminals. Include `setup`, `list`, `usage`, and `batch`.
- Retain only the latest history row when showing last-run measurements during onboarding.
- Let free profiles start batch reviews while other profiles are at their concurrency limit.
  Reuse workers across jobs and keep the summary in file order.
- Stop reading the run index at the first matching ID for `fluffle logs` and dashboard
  reports. When no report is available, `fluffle logs` now prints the retained log if present.

- Add a private [review policy](docs/SCANNERS.md) for nine optional offline scanners,
  experimental local PR-Agent and Aider checks, host CPU and RAM admission, and per-run usage
  in the CLI and dashboard. Reuse completed checks within a grouped dispatch.
  A waiting profile can stop independently. Include findings from every zizmor SARIF run.

- Protect the live dashboard with a random per-launch token on every endpoint. POST requests
  require same-origin `Origin` and `Sec-Fetch-Site` headers; the printed and opened URL carries
  the token and must be kept private. A private redirect page keeps the token out of browser
  launch arguments.
- Measure POSIX permissions, command formatting, platform reporting, the CLI entry point
  and settings cleanup in coverage. Only Windows-specific paths remain excluded.
- Ignore `./profiles.conf` during settings lookup. `setup --check` and `doctor` report the
  selected settings path, and setup checks the selected file and its Docker context.
- Skip unreadable or malformed saved request records while listing requests. The CLI warns on
  stderr, and the dashboard keeps other requests and their controls available with a warning.
- Use the same review exit codes in `review`, `batch`, and grouped requests. Grouped requests
  return 76 for CodeRabbit plan limits and keep other runner failure codes. An interrupted
  attempt takes precedence when `batch` or `request` reports a combined result.
- Report grouped stop intent, Docker confirmation, and saved attempt status separately
  in the CLI, API, and dashboard. Stop intent is recorded even when Docker context
  inspection fails. Grouped attempts use their saved Docker target. `fluffle stop`
  recognizes grouped run IDs and directs unknown IDs to `fluffle runs`.
- Start a saved local-edit request with `--uncommitted` and no `--base`. The dashboard
  disables the base field for local edits and shows the saved HEAD for existing requests.
- Save checksummed private review archives, encrypt them with age, and recreate saved Git input offline.
- Submit a frozen request to an enrolled rootless Docker worker over restricted OpenSSH. The worker
  keeps one attempt per run ID and the client can reconnect to stop, inspect or fetch it.
  Every job operation enforces the key's profile allowlist. The worker enforces the input limit,
  and Fetch waits for confirmed Docker cleanup. The worker records startup probe failures and
  acknowledges Stop before creating a grouped attempt. Omit the run ID on `worker submit`
  to allocate another attempt for the same saved request.
- Bind remote Stop and Fetch to the worker's own attempt. Keep admitted jobs queued when
  spawning fails, and remove redundant staging input after the attempt settles.
  `worker serve` requires `--checkout-root` on a separate filesystem for expanded checkouts.
- Preserve Git index timestamps during capture so same-timestamp local edits stay in the patch.
  Verify cached packs before reuse and bind newly captured packs to their saved requests.
  Replay uses the saved Git attributes and ignores host attributes.
- Profile names that match Fluffle's internal state folders are refused. The name `evidence` is
  reserved in every letter case so profile reports cannot collide with structured review evidence.
- State directories and files are created with owner-only modes on first use, including the first
  `fluffle request start` and `fluffle dash`. The dashboard snapshot is written atomically and
  replaces an existing permissive `dashboard.html` with a private file.
- Settings refuse a profile name that differs from an existing one only by case, so macOS and
  Windows defaults can no longer give two profiles one credential and report folder. The rule
  applies when settings load (`check-config`, `login`, `review`, `request start`) and when a
  profile is created by `fluffle add` or the dashboard.
- Documentation: the roadmap is now an ordered 0.0.1 checklist with acceptance checks. New
  `docs/FEATURES.md` lists every shipped command, the current exit codes, and known issues.
  User journeys describe grouped requests as shipped. README, AGENTS, ARCHITECTURE, DASHBOARD,
  SECURITY, CONTRIBUTING, and RELEASING were corrected against the code (exit codes, advisory
  hourly target, dashboard trust boundary, state layout, the `profiles.conf` example's inline
  comments).
- Fixes from the full review of main: a linked worktree's Git metadata is
  mounted only when it links back to its checkout; a request is no longer
  refused for an LFS word in a `.gitattributes` comment; a failed state write
  removes its temp file without masking a successful publish; legacy grouped
  data migrates safely when two processes start together; `fluffle setup`
  confirms Git is on PATH after installing it; a denied organization lookup
  keeps the verified GitHub login; onboarding reads origin with the same Git
  environment cleanup as the other Git calls.
  A checkout whose .git file names metadata that is neither its own linked worktree nor a
  Git directory is refused before a review starts, so no quota is spent on it. Separate
  Git directories still work. `fluffle upstream --repo` refuses such a checkout too,
  before it starts a container with profile credentials. A checkout whose `.git` is
  deleted or whose metadata becomes unusable while a review is being prepared is
  refused before launch.
- The history PII scan checks author and committer fields with the same rules
  as file contents again. Addresses the owner approves go in the
  `FLUFFLE_PII_ALLOWED_EMAILS` variable, not in tracked files.
- Dependency review in CI runs only when the repository variable
  `FLUFFLE_DEPENDENCY_REVIEW` is `true`, for public and private repositories.
  The PII scan checks the pull request head and its base, not GitHub's
  synthetic merge commit. Restored checkouts keep line endings exact, even
  when a user's git sets `core.autocrlf`. Windows stop commands quote each
  argument for PowerShell.
- Show 25 finished standalone reviews per dashboard page to speed up refreshes on long histories.
  Search and sorting still cover every matching review.
- Redesign the dashboard. A side rail links Overview, New request, History
  and Profiles. The overview shows Active now, Needs attention and Recent
  requests beside a Quota this hour column. Status chips are coloured by
  outcome, and a dark theme follows the system setting. Phone widths get
  a top bar with a menu, stacked columns and 44-pixel controls. Long
  repository names are shortened and show the full name on hover.
  Expanded repository lists stay open across refreshes, and Skip to
  content keeps the current view. Endpoints and security checks are
  unchanged.

## Next milestone

- Profile names can no longer start with '-'.
- Long options must be spelled in full.
- `fluffle login PROFILE --relogin` signs out a saved CodeRabbit session, verifies
  it was cleared, and starts a fresh browser login.
- Add CodeRabbit profiles, check their sign-in, and map Git checkouts in the
  live dashboard. First-run setup asks for the repository root.
- Open a saved request at its own URL. Read original reports as they arrive
  and search requests by repository, revision, reviewer, run, or result.
- Release report text from browser memory when its reader closes; reopening
  fetches the original report again. Restart the dashboard after changing its
  configured state directory unless a state-directory override is active.
- Changing the Docker context in `profiles.conf` also requires a dashboard restart unless a
  Docker context override is active; until then, saves and sign-in checks are refused.
- If `profiles.conf` disappears while the dashboard runs, setup is withheld and
  saves are refused until it is restored; history and stop controls keep working.

- New profiles default to a target of 20 reviews per rolling hour. Fluffle submits
  requested reviews at the local target unless waiting is enabled, and reports
  provider refusals.

- Group CodeRabbit reviews of one saved Git change under a request ID. Each profile
  gets an independent run and quota decision. Add a reviewer or retry from the same
  saved input, and inspect or stop individual runs from the CLI or live dashboard.

- Recover grouped attempts after launch or worker failure. Keep Retry blocked
  until Docker confirms cleanup, and keep the original run log readable.
- Share Git packs across requests with the same saved revisions, and show
  per-profile queue positions in the dashboard.
- Grouped attempts record the Docker context they start on. Stop, Retry and
  recovery check that daemon even after the active context changes. Retry also
  confirms the previous attempt's container is gone, and a Stop accepted while
  Docker creates a container keeps it from starting.
- The dashboard cleans up abandoned attempts in the background, so a slow Docker
  daemon no longer delays refreshes. `fluffle request start .` now resolves the
  path from the current folder, as `fluffle review` does.
- When CodeRabbit's own plan limit refuses a review, Fluffle gives the slot
  back, records the run as `rate_limited` with CodeRabbit's reset time, shows
  that time in `fluffle list`, and has `fluffle check-config` warn when a
  profile's limit is above the plan's included reviews.
- `fluffle review --uncommitted` works in a checkout with no fetched remote: the
  local edits are reviewed against HEAD without writing to the repository.
- `fluffle doctor` reports missing runtime dependencies and editable installs.
- Add `fluffle setup`. It creates `~/.fluffle`, checks Git, the `docker` command
  and the daemon, offers the matching install or start command for the system,
  and builds the runner image. `--check` only reports.
- The grouped panel shows each attempt's provider and profile. A request allows
  one active attempt per profile, so a second tab cannot spend quota twice.
- Review requests refuse Git LFS files and edits inside submodules before saving,
  because the saved input could not restore them. Recovery rereads history saved
  during cleanup, and an attempt started through `DOCKER_HOST` is cleaned up only
  on that same daemon.
- Keep grouped attempts recoverable after uncertain Docker cleanup or a timed-out
  container create. Pinned Docker clients also retain configured proxy settings,
  Docker CLI plugins, HTTP headers and verified TLS options. For an uncertain
  create, Fluffle removes the old container by ID or reserves its name with an
  inert marker on the original daemon. Dashboard snapshots read saved state
  without running recovery. Automatic local review
  bases are refreshed after image builds, and the runner refuses before quota
  admission if the checkout HEAD moved after pinning.
- Check cancellation under the state lock before starting a created container,
  record all grouped stop requests before contacting Docker, and route live grouped
  Stop controls through their pinned Docker target. Recheck local patches before
  publishing a saved request, and reconcile terminal attempts with pending cleanup.
- Keep ledger reservations distinct when concurrent reviews share an epoch second.
  Reject duplicate profile names and Git replacement refs when saving requests, and
  keep grouped snapshots in their own hidden state namespace so profile names remain
  available. Return cleanly when a review is cancelled before container startup.

## 0.0.1 (unreleased)

- `fluffle add --profile NAME` can map a repository to an existing CodeRabbit profile when its GitHub owner has no matching CodeRabbit account. This can use CodeRabbit's free allowance for unmatched repositories when eligible; profile selection remains explicit.
- Record the CodeRabbit version, checkout, scope, elapsed time, and reported coverage in JSON history and the dashboard.
- Cancel queued and active batch reviews with Ctrl+C. Validate batch options before launching and report individual job errors with the remaining results.
- Preserve drive and UNC path separators when reading batch jobs on Windows.
- Record dashboard and CLI stops as interrupted while keeping the Docker exit code and retained log.
- Run CI and security checks on the release tag before the publish job can start.
- Interpret CodeRabbit terminal events in managed agent-mode reviews and show incomplete, skipped, reused, and blocked runs in history.
- Record runner admission after the authentication check and ledger write, and recover an empty run index on append.
- Report the CodeRabbit CLI version with `fluffle coderabbit-version`. CI checks the installed version against the Dockerfile pin on amd64 and ARM64.
- Query CodeRabbit allowance with `fluffle usage PROFILE` without spending a review slot.
- Run CodeRabbit commands with `fluffle upstream PROFILE -- COMMAND`. The runner forwards input, output, errors, and exit codes.

### Installation and CLI

- Build the wheel and source archive with uv, including the runner assets and MIT license.
- Use uv and a shared lockfile for development, Ruff checks, tests, hooks, and CI.
- Generate Bash, Zsh, Fish, and PowerShell completions with `fluffle completion`.
- Find global options, examples, and per-command usage through `fluffle --help`.
- Use IANA time zones on Windows with the packaged time zone dependency.

### Reviews and dashboard

- Renamed the distribution, import package, CLI, configuration environment variables, Docker image, and local state root to Fluffle.
- The shared user directory is `~/.fluffle` on macOS, Linux, and Windows. Settings default to `~/.fluffle/profiles.conf`; state defaults to `~/.fluffle/state`.
- The package metadata now uses the SPDX license field, and the project has a PyPI release plan based on Trusted Publishing.
- The PII scanner can check every reachable commit, including commit metadata. The security workflow checks the repository owner's account name against history.
- Onboarding prints a follow-up login command with the same config, state directory, and Docker context.
- Finished reviews record the checkout observed inside the runner when that label is available.
- Each review generates a request ID with 128 random bits. The run index and settings writes use OS locks that release when the owning process exits.
- The runner publishes a report only after it finishes writing the file. A report write failure makes the run fail.
- The privacy scan reads committed blobs, including paths excluded from Git archives, and fails if an explicitly configured denylist cannot be read.
- Onboarding resolves SSH aliases only for SSH remotes. An `https://` origin is matched on its literal host, so it no longer selects a GitHub-owner profile through an SSH alias.
- If the Docker CLI cannot be killed after a failed read, the container is still stopped, and neither cleanup failure replaces the original error.
- Launch logs in the dashboard's `launches/` folder are removed on the next start once they are older than seven days, except logs this server still tracks.
- `fluffle review --wait` waits on the host only. The container starts with `WAIT_FOR_SLOT=0`; if it refuses because another review took the last slot, the runner waits again and records one run for the review that ran. The review stays listed as waiting during that pause, so Stop and the dashboard log keep working.
- The dashboard reports a start as "not started", with the runner's reason, when the container refuses at its own quota check. It was previously shown as finished.
- The dashboard's launch log is created owner-only (mode 0600) in a folder created owner-only (0700).
- `fluffle review --dry-run` prints the container command the review will actually run (`WAIT_FOR_SLOT=0`).
- Tests cover a one-run `--profile` override on a mapped repository (the mapping is kept), an override onto a full profile (refused, nothing recorded), and a wait that the container refuses.
- The README and the architecture notes describe the quota and profile-override journeys.
- A Stop accepted while a queued review checks its branch and base is honoured before Docker starts. The queued-to-running change and the queued cancel now take one lock, so one of them always wins.
- The dashboard log falls back to the kept copy when a live log moves to `logs/` during the read, so the final output is not reported as missing.
- After Ctrl+C, an unconfirmed container stop prints the `docker stop` command to run, because the live entry is gone once the runner exits.
- A failure to check whether a finished review's log exists is reported, and no longer stops its history row from being written.
- `docker stop` has its own 30-second cap, so a stop against an unresponsive Docker returns "not confirmed" promptly.
- On Windows, a review started from the dashboard is detached with creation flags, so closing the dashboard's console does not interrupt it.
- The dashboard reports a start as accepted only after the runner image prints its admission line (after the container's quota check), not when the runner's live entry appears. A launch that the container then refuses shows its reason.
- Review fixes from the self-review: a base branch deleted while a review waits is refused before any container starts; `fluffle review` refuses an unresolvable base before a slot is spent.
- Dashboard: a finished review's last output is kept for seven days, so a final error is still shown; the log view stops at the end of the output.
- Dashboard and `fluffle stop` report success only after Docker confirms the stop; otherwise they say so and can be retried.
- Dashboard "Run again" keeps the profile the review used.
- `profiles.conf` creation holds the same lock as `fluffle add`, so two first-time onboardings cannot overwrite each other.
- The PII scanner skips only the `uses: owner/action@version` reference, so an address later on that line, or an email given as the `uses:` value, is still reported.
- A queued review is cancelled with a marker file that its runner reads, on every platform (the signal was not safe on Windows). Stop reports a cancel only after the runner has been asked.
- If a container's output capture fails after launch, the container is stopped by name; if Docker cannot confirm that, the error says so.
- The dashboard log reads only the requested range of a file, and the panel polls one request at a time. The panel is a dialog: focus stays inside it and returns to the control that opened it.
- A negative `Content-Length` is refused.
- A failure to keep a finished review's log is reported and no longer stops its history row from being written.
- A first `fluffle add` checks the repository and asks before it writes `profiles.conf`; a mistyped path writes nothing.
- A queued review's cancel is honoured if it arrives as a slot opens. The dashboard and `fluffle stop` say "cancel requested", not "cancelled".
- A failed close of the live log, or a failed container stop, no longer changes a review's result or hides the error that caused it.
- The dashboard does not report a start as done when no verdict arrived.
- Permission-bit assertions run only on POSIX; Windows CI checks the content.
- `fluffle batch` runs many reviews at once, with per-profile concurrency limits.
- Linked git worktrees are reviewed by mounting the shared `.git` read-only.
- A profile can use `--api-key` without a stored CodeRabbit login. The runner passes the key to CodeRabbit and redacts it in dry-run output. `--preflight` refuses repositories with no commits.
- Each review container is named and stopped if the host is interrupted.
- Dashboard reads live data on every request.
- Dashboard: live output of each running review in a full-screen log view (from a file written by the runner, or `docker logs` for reviews started earlier); the same view shows a finished review's report with a copy button.
- Dashboard: sortable run table; running and queued reviews are listed under "Running now", with queued ones marked "waiting for a slot".
- Dashboard: start a review from a repository path (inside the configured root), stop a running or queued review, and run a finished review again. Start never waits. (Superseded: at the local target the review is now submitted with a warning.)
- A repository that has no profile mapping can be reviewed with `--profile NAME` for that run; the mapping file is unchanged.
- Container output is also written to a per-review log file while the review runs.
- The command is `fluffle`. Short subcommands include `runs`, `dash`, and `check`.
- `fluffle add <repo>` onboards a repository. It reads the owner from `origin` and your signed-in GitHub accounts from `gh`, maps the repository to a profile named after the owner when they match, and offers CodeRabbit sign-in. Remotes through SSH aliases are resolved with `ssh -G`.
- `fluffle` with no arguments shows a guide. `fluffle stop <id>` and `fluffle logs <id>` act on a review by its ID.
- Terminal output uses `rich`: tables for `status`, `list` and `runs` (`runs --wide` adds branches), and coloured sign-in and result states.
- Settings default to `~/.fluffle/profiles.conf` when no `profiles.conf` is found in the current folder.
- Default limit is 5 reviews per profile per rolling hour (was 3), in the example settings, the entrypoint fallback and `fluffle add`.
- The runner image's Dockerfile and entrypoint live in `src/fluffle/image/` and ship in the package.
- Documentation: `AGENTS.md` (rules for coding agents), `CLAUDE.md`, `ROADMAP.md`, `docs/ARCHITECTURE.md`; README gains a testing section and a documentation index.
- Fixed: the gate passed `GIT_*` variables to every step, which broke staged scanning during `commit -a` and `commit <path>`. Only the unit tests now run without them.
- The runner image pins the CodeRabbit CLI to 0.9.7 (`CODERABBIT_VERSION`), and the installer verifies its signed checksums.
- Fixed: `probe_status` returned an account even when the status command failed to print one.

## Initial Python package

The first Python implementation replaced the earlier shell runner with a package that runs on macOS, Windows, and Linux.

- `fluffle` command with `login`, `status`, `list`, `history`, `review`, `dashboard`, `check-config`, and `doctor`.
- Per-profile credentials, read-only repository mounts, and hardened containers, as before.
- Cross-platform file locking and permissions handling; Windows paths and Docker Desktop supported.
- Local dashboard: static snapshot or a loopback-only server with live refresh, report viewing, and DNS-rebinding protection.
- `--dry-run`, `--wait`, `--profile` overrides, scope warnings for large diffs, and time zone selection.
- Security tooling: gitleaks, trufflehog, PII and forbidden-file scanner, bandit, pip-audit, CodeQL, dependency review, Dependabot, and pre-commit hooks.
