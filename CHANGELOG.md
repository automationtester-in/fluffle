# Changelog

## Unreleased

- When Docker is missing, `fluffle setup` offers `docker-buildx` with Homebrew and on apt
  systems where the local package index lists an install candidate.

- Reviews with `-t uncommitted`, `-tuncommitted`, `--type uncommitted`, or `--type=uncommitted`
  now use the same HEAD fallback and base checks as `--uncommitted`. If you repeat `-t` or `--type`,
  Fluffle uses the last value for base selection, file counts, and review evidence.
- Live reviews preserve relative Git paths for initialized submodules in linked worktrees.
- The live dashboard can notify you when reviews finish. Alerts are off until you enable them in that tab.
- Mapped repositories can have defaults for review scope, base and grouped request profiles in `config.toml`.
- **Run again with same scope** keeps a review type written as `-tuncommitted` or `-tcommitted`. Before, it was
  dropped and the default scope ran. The file count and estimates read that form too.

- `fluffle hosted REPO PR --save-to ID` saves a snapshot of app reviews with a matching committed request.
  `fluffle request show ID` can read it offline.
- `fluffle greptile OWNER/REPO PR` previews a review request. Adding `--post` posts a GitHub comment as the
  active `gh` account and may use Greptile credits.
- `fluffle hosted REPO PR` shows what review apps posted on a GitHub pull request, and whether each review is on
  the newest commit, on an older one, or on a commit GitHub does not name. `--json` adds the file of each comment
  and a link to it. It reads GitHub through `gh`, never starts a review and uses no quota.
- `--dir` refuses a folder that the runner cannot reach: a path that leaves the checkout and comes back,
  such as `../NAME`, or one that goes through a link with an absolute target. Before, the review started,
  used quota and failed. On Windows, write `/` between folder names; a `\` or a drive is refused.
- When the runner image cannot be built because Docker's buildx plugin is missing or BuildKit is turned off, the
  error says what to check and names the package to install.
- Review estimates can appear with Podman's `docker` command, which prints image IDs in a shorter form.

## 0.0.2 - 2026-12-29

### Review estimates

- Before starting a live review, Fluffle can show the median and observed range of
  elapsed time, CodeRabbit CPU, peak RAM and reported cost for similar runs. Each
  metric needs at least five samples. Missing costs stay unknown.
- The warning about large reviews counts the files CodeRabbit reviews: local edits with `--base`, and files
  that are not in Git only with `--include-untracked`.
- An empty `--dir`, and a selected folder that disappears or is replaced by a link while a review is prepared,
  are refused.
- An option after `--dir`, as in `--dir --agent`, is no longer taken for a folder. For a folder whose name starts
  with a dash, use `--dir=NAME`. A folder that the system cannot look up is refused too.

### Local reviewer results

- PR-Agent now checks finding locations against the same frozen patch as Aider.
  A report with an unrelated location, more than 100 issues or impossible chunk
  counts fails the optional check. CodeRabbit still determines the review exit code.

### Repositories outside GitHub

- `fluffle add` on a repository whose `origin` is on GitLab, Bitbucket or another host says where it is
  and prints the command that maps it to a profile you choose. The dashboard gives the same reason.

### Waiting for the machine

- A review that waits for the machine names each limiting resource, also when it changes during the wait.
  When all review slots are in use, it names the Fluffle processes that hold them. A lock held by a process
  Fluffle does not recognize is explained and never removed.
- `fluffle setup` explains a Colima disk that is still marked as in use after its machine was killed, and
  prints the command that clears the mark.

### Settings from the command line

- `fluffle map REPO PROFILE` maps a repository to an existing profile or moves it to another one.
  `fluffle unmap REPO` removes a mapping, also after the checkout was deleted.
- `fluffle profile add NAME [--limit N]` adds a profile, and `fluffle profile set-limit NAME N`
  changes its hourly target.
- `fluffle root set FOLDER` points the settings at another root folder, including after the old one
  was moved. It refuses, and names the repositories, when a mapped repository is not a Git checkout
  at the same place under the new folder.
- `fluffle add REPO --profile OTHER` on a mapped repository asks before moving it. Without a
  terminal, with `--yes`, or when declined, it changes nothing and prints the commands that move it,
  including `--limit` for a profile that does not exist yet.
- On a disk that ignores case, every command treats another spelling of a folder under root as the same
  repository, and `root set` saves the folder name as it is on disk.
- `profile set-limit` and `unmap` report the value they replaced as read when saving, so a change
  another command made in between is not hidden. An unknown profile points to `fluffle profile add`,
  and a repository outside the root or a missing root folder points to `fluffle root set`.

### Checkouts and workers

- On Windows, Fluffle now finds submodules whose `.git` file holds a relative path, which is how Git writes it.
  Before, it checked neither their Git metadata nor their filter settings, and `--dir` could not select them.
- Reviews and dry runs check Git metadata before reading HEAD to choose a base or counting changes.
- Git calls in a reviewed checkout allow no transport at all, whatever the checkout's settings say.
- A `.git` file that names a separate Git directory is accepted only when that directory is inside the root
  folder and its settings name the checkout. **After `git init --separate-git-dir`, name it once** with `git
  config fluffle.checkout "$PWD"`. Submodules need nothing. A `.git` file naming another repository, a bare
  repository or a submodule of another checkout is refused, also when saving a request. Linked worktrees work
  as before, but metadata outside the repository's own `worktrees` folder is refused.
- The same checks cover every submodule that Git enters. They run again after an image build or a wait, before
  Git reads the checkout.
- **`--dir` selects a folder of the checkout or of one of its submodules.** A folder in any other repository
  inside the checkout is refused. Review that repository by its own path. A second `--dir` is refused too.
  With a submodule, its own HEAD is the one checked for changes, and optional checks read its files.
- Git metadata that can take its history or files from another place is refused, for an ordinary checkout, a
  linked worktree and the repository it belongs to: any link inside the Git directory (except `hooks`, `info`,
  `lfs` and `modules`), a symbolic ref outside `refs/`, a `commondir` file, a `core.worktree` or
  `extensions.refStorage` that names another folder, or shared objects (`objects/info/alternates`). The
  message says what is allowed. A named pipe or a device there is refused too, because it could hold Git up.
  Fluffle refuses to save a request if the final check rejects the metadata or detects a change in the common
  or per-checkout Git directory's identity.
- Local edits can be saved from a folder whose name has quotes, colons or letters outside the system's code page.
- A remote worker returns only regular result files, never the target of a link. Review evidence follows the
  same rule for reports, account details, the hourly ledger and saved provider limits. A link left in a report
  folder can no longer make Fluffle overwrite another file.
- Saving local changes refuses any nested repository that is not a submodule in the index, also without
  `--include-untracked`.

### Saved review requests

- Add a local PR-Agent attempt with `fluffle request add ID --provider pr-agent --profile local`.
  The dashboard shows the provider and evidence alongside CodeRabbit attempts.
  Retries preserve the selected provider. Existing commands default to CodeRabbit.
- `fluffle request show` and `fluffle request list` print tables. **Scripts that read their JSON must
  now pass `--json`**, which writes the same JSON as before. An attempt whose worker died shows as
  "worker exited". Tables show control characters in saved text as escapes such as `\x1b`.
- `fluffle request start --detach` hands the reviews to a background worker and returns. Follow them
  with `request show`, stop them with `request stop`, and retry them as usual. Exit code 0 means that
  the worker took over, not that the reviews passed; a mistake found before the handoff still exits 2.
  Its JSON names the worker's process as the owner of each attempt.
- `fluffle request start --help` and `request add --help` explain `--base` and `--profile`.

### Dashboard

- Fluffle checks that a repository path is inside the root folder before it looks at the path. When
  you check or start a repository outside the root, the dashboard no longer shows whether it exists.
- The commands that start a worker or stop a container use the ID from the saved record.
- The live dashboard filters, sorts and pages finished runs on the server. Before, every refresh read
  and sent the whole history with its evidence, about 10 MB every 4 seconds for 5,000 runs.
- A line that was cut short in the run index, for example by a full disk, no longer stops the dashboard
  or hides the next run.

### Setup and paths

- `fluffle setup` without a terminal no longer ends in a traceback when something is missing. It
  prints the command to run and exits 1. `--yes` still runs the command.
- `fluffle setup` uses the Docker context in an old `profiles.conf` that it did not convert, for
  example with `--check`. Before, it checked the active Docker context.
- Another spelling of a mapped repository is found when its parent folder cannot be listed.
- On Windows, two checkouts whose names differ only by case are told apart in a folder with case
  sensitivity turned on.

### Optional checks

- Offline checks run on the Docker that your reviews use, through its local socket. They now work
  with Colima on macOS. Before, they always used `/var/run/docker.sock`.
- The copy of your files for these checks is in the state folder, not the system temporary folder,
  which Colima does not share. Fluffle deletes the copy after the checks.
- The OSV-Scanner image includes npm data, so a project with Python and JavaScript no longer fails.
  **Rebuild an OSV-Scanner image made for 0.0.1** from the 0.0.2 source and put its new ID in `reviewers.toml`. The old image has
  no npm data.

## 0.0.1 - 2026-12-23

First public release. Fluffle runs [CodeRabbit CLI](https://docs.coderabbit.ai/cli) reviews of
local Git checkouts in disposable Docker containers, with one profile per CodeRabbit account.
[Features](docs/FEATURES.md) lists every command, exit code, and known issue.

### Install and setup

- Install with `uv tool install fluffle` or `pipx install fluffle`. Requires Python 3.11 or newer,
  Git 2.31 or newer, and a Docker engine for Linux containers. Runs on macOS, Linux, and Windows.
- `fluffle setup [--check] [--yes]` creates `~/.fluffle`, checks Git, the `docker` command and the
  daemon, offers the matching install or start command (Homebrew and Colima on macOS, apt or dnf
  on Linux, winget on Windows), and builds the runner image. On Linux it offers
  `sudo systemctl enable --now docker` or `systemctl --user enable --now podman.socket` and
  explains the `docker` group when the daemon refuses the user.
- One onboarding path: the README quick start, `fluffle setup`'s last line, the `fluffle` home
  screen, and the dashboard's first-run screen all point to `fluffle add <repo>`.
- `fluffle doctor`, `fluffle check-config`, `fluffle coderabbit-version`, and shell completion for
  Bash, Zsh, Fish, and PowerShell (`fluffle completion`).
- Settings live in `~/.fluffle/config.toml` (or `--config` / `FLUFFLE_CONFIG`) and state in
  `~/.fluffle/state`. A settings file in the current folder is never read. `setup --check` and
  `doctor` print the settings path in use.
- Settings are TOML: `root`, optional `state`, `context` and `[runner-limits]`, and one
  `[profiles.NAME]` table per profile with `reviews-per-hour` and its `repos`. Unknown settings and
  wrong types are refused by name. Fluffle writes the file in a fixed, sorted order.
- Every settings change first keeps the previous version in `backups/` next to the settings file,
  under a timestamped name. Fluffle never deletes backups.
- `fluffle setup` converts a pre-release line-based `profiles.conf` to `config.toml`, keeps the old
  file in place and puts a copy in `backups/`. Other commands ask for that conversion instead of
  starting with empty settings.

### Profiles and accounts

- `fluffle add REPO` maps a checkout to a profile named after its GitHub owner, read through `gh`,
  and offers CodeRabbit sign-in. `--profile NAME` maps it to any profile. Owner detection is
  GitHub-only. `add` with a different `--profile` on an already-mapped checkout stops before any
  question and says how to move it.
- `fluffle login PROFILE [--relogin]`, `fluffle status [--show-account]`, `fluffle list`,
  `fluffle usage PROFILE`, and `fluffle upstream PROFILE -- COMMAND` for allowlisted CodeRabbit
  commands.
- Profile names that differ only by letter case, start with `-`, or match Fluffle's internal state
  folders (such as `evidence`) are refused.
- Each profile has a local hourly target (default 3 per rolling hour, CodeRabbit's
  Free-plan CLI limit). It is advisory: at the
  target Fluffle warns and submits anyway, and `--wait` waits for a free slot instead. A CodeRabbit
  plan refusal is recorded as `rate_limited` with its reset time and refunds the local slot.
  Fluffle never switches profiles automatically.

### Reviews

- `fluffle review REPO` reviews the live checkout, mounted read-only, in a hardened container.
  CodeRabbit options such as `--base`, `--dir`, `--uncommitted`, and `--agent` pass through.
  `--dry-run` prints the container command and `--preflight` refuses a repository with no commits.
- `fluffle batch FILE [--jobs N]` runs many reviews with per-profile concurrency limits. A free
  profile does not wait behind a full one, results follow file order, and Ctrl+C cancels waiting
  jobs and stops active ones.
- A repository path means the same thing to `add`, `review`, `batch`, `request start`, and
  `upstream --repo`: absolute as given, otherwise from the current folder if it exists there,
  otherwise from the configured `root`.
- An API key comes from `--api-key-file PATH`, `--api-key-file -` (standard input), or
  `FLUFFLE_CODERABBIT_API_KEY`. It reaches the container as a private read-only file that is
  removed after the review, never in the `docker` command line, `docker inspect`, logs, or
  evidence. A key typed as `--api-key VALUE` or `--api-key=VALUE` is refused before any container
  starts, in `review` (also after `--`), in `batch` jobs files, and in `login` and `upstream`. Refusal
  does not undo typing it: replace a key left in shell history or a jobs file. On a Linux host, `review` and
  `batch` warn once that CodeRabbit sees the key on its command line inside the container, where
  other local users can read it while the review runs.
- Programs named by a reviewed checkout's own Git config, or by the config of any populated
  submodule at any depth (`core.fsmonitor`, hooks, filters, textconv, signature programs such as
  `gpg.program` with `log.showSignature`, the pager, credential helpers), do not run in Fluffle's
  host Git calls or in the runner. A checkout or submodule that sets an external diff command, or
  whose Git config cannot be read, is refused.
- Once started inside a checkout, the installed `fluffle` command does not run files from it: Fluffle's Python helpers do not
  import modules from the current folder, and on Windows programs such as `git` are not looked up there.
- `fluffle review` and `fluffle upstream --repo` refuse a checkout that contains the state folder,
  as grouped requests already did, so the runner never mounts other profiles' sign-ins.
- `review`, `batch`, and grouped requests share one exit-code table (see
  [Features](docs/FEATURES.md#exit-codes)).
- Linked worktrees are supported. Git LFS files and edits inside submodules are refused before a
  review starts.

### Grouped requests

- `fluffle request start REPO --profile A --profile B` saves one change (Git objects plus an
  optional checksummed patch) and sends it to several profiles under one request ID, with one run
  ID per attempt. `--uncommitted` reviews local edits against the saved HEAD without `--base`.
- `request add`, `retry`, `stop`, `show`, and `list` work from the saved input, even after a branch
  switch. Stop reports intent, Docker confirmation, and saved status separately.
- Each attempt is pinned to the Docker daemon it started on. Recovery confirms container cleanup
  before Retry, and one active attempt per profile per request keeps quota from being spent twice.

### History, retention, and archives

- `fluffle history` (`runs`), `fluffle logs ID`, and `fluffle stop ID`. `logs` falls back to the
  retained log when no report exists. Each run records its scope, observed base, CodeRabbit version,
  completion status, and measured usage.
- `fluffle prune [--older-than AGE]` removes old reports, evidence, logs, saved inputs, and cached
  packs while keeping history. A request whose input was pruned shows "Input expired" and refuses
  Retry and Add.
- `fluffle archive export|verify|show|restore` writes checksummed, optionally age-encrypted
  archives and restores saved Git input offline.
- A remote Docker worker pilot (`fluffle worker`) runs saved requests over restricted OpenSSH.

### Dashboard

- `fluffle dash` writes a static page; `fluffle dash --serve --open` serves a live dashboard on
  `127.0.0.1` with first-run setup, profiles, mapping, live logs, reports, evidence, per-profile
  quota, and start, stop, retry, and rerun controls for single reviews and grouped requests.
- History pages show 25 finished reviews at a time, with search and sorting across all of them.
- Every endpoint requires a random per-launch token and checks `Host`. POST requests also need the
  `X-Fluffle` header and same-origin `Origin` and `Sec-Fetch-Site`. Report text is inserted as text.
  With `--open`, the terminal shows the address without the token, unless no browser could be
  opened. A connection that sends nothing
  for 30 seconds is dropped, so idle connections cannot hold server threads.

### Optional review checks

- A private [review policy](docs/SCANNERS.md) adds advisory offline checks (Ruff, Bandit,
  ShellCheck, zizmor, Gitleaks, OpenGrep, Semgrep CE, Trivy, OSV-Scanner) and experimental local
  PR-Agent and Aider reviewers, each in its own container, with host CPU and memory admission.
  CodeRabbit stays the primary reviewer and sets the exit code.

### Security and packaging

- State folders and files are created owner-only from the first write.
- The runner image pins the CodeRabbit CLI, the SHA-256 of that release's installer, and the
  `debian:bookworm-slim` base by multi-architecture digest. A changed installer fails the build
  before it runs; the installer then verifies the CLI release's signed checksums.
- CodeRabbit review, login, upstream and usage containers run with memory, CPU and process limits
  (4 GiB, 2 CPUs and 1,024 processes by default). The `[runner-limits]` table in `config.toml`
  changes or turns off each limit.
- CI builds the runner image without a shared GitHub Actions layer cache and never pushes it.
- The wheel and source archive are built with uv and include the runner image files and the MIT
  license. Local settings, state, logs, and key files are excluded even from a build made in a
  working tree that has them. Releases are published from a tag on `main` through PyPI Trusted
  Publishing, after CI and the security workflow pass on that tag.
- CI runs the quality and secret gate, tests on macOS, Linux, and Windows with Python 3.11 to 3.14,
  both runner images, and CodeQL, gitleaks, TruffleHog, Bandit, pip-audit, and a personal-data
  scan. Every workflow action is pinned to a commit SHA, and the TruffleHog scanner image to a
  digest.
- The README lists what leaves your machine and links CodeRabbit's terms, privacy policy, and plan
  limits. Fluffle is independent of CodeRabbit and runs its published CLI unmodified, installed by
  CodeRabbit's own installer when you build the runner image; nothing from CodeRabbit is redistributed.
- README links use absolute GitHub URLs so they work on the PyPI project page; the link check
  validates them against the repository.
