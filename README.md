# Fluffle

Fluffle runs [CodeRabbit CLI](https://docs.coderabbit.ai/cli) reviews of local Git repositories.
Each review runs in a disposable Docker container and uses the CodeRabbit account assigned to its
profile. Fluffle can also save one change and send it to several CodeRabbit accounts under a single
request ID. It tracks a local hourly target per account, keeps review history and evidence, and
provides a local dashboard with live logs and reports.

Status: early release. See [Features](https://github.com/automationtester-in/fluffle/blob/main/docs/FEATURES.md)
for what works today, including [known issues](https://github.com/automationtester-in/fluffle/blob/main/docs/FEATURES.md#known-issues), and the
[roadmap](https://github.com/automationtester-in/fluffle/blob/main/ROADMAP.md) for what is next.

## Quick start

You need Git 2.31 or newer, Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/)
or [pipx](https://pipx.pypa.io/). Fluffle runs on macOS, Linux, and Windows and needs a
Docker engine for Linux containers; `fluffle setup` offers to install and start one. With Docker, the
runner image also needs the [buildx plugin](https://docs.docker.com/go/buildx/), which Docker Desktop includes.

```bash
uv tool install fluffle                      # or: pipx install fluffle
fluffle setup                                # check Git and Docker, build the runner image
fluffle add ~/code/projects/service-one      # map the repository and sign in to CodeRabbit
fluffle review ~/code/projects/service-one   # run a review
```

To run unreleased code, use `uv tool install .` in a source checkout instead of the first line.
Every later step is the same.

`fluffle setup`, the `fluffle` home screen, and the dashboard's first-run screen all point to
`fluffle add <repo>` as the next step. `fluffle add` asks before it writes any settings and offers
CodeRabbit sign-in for a new profile. `--profile` is optional: Fluffle names the profile after the
repository's GitHub owner when `gh` is signed in to that account or one of its organizations.
Without a signed-in GitHub CLI or a GitHub `origin`, add `--profile NAME`.
Prefer a browser? After `fluffle setup`, run
`fluffle dash --serve --open` and use **Provider setup**; it writes the same `config.toml`.

## Install

If your shell cannot find the command, run `uv tool update-shell` and open a new terminal.
Upgrade with `uv tool upgrade fluffle` or `pipx upgrade fluffle`.
From a development checkout, run `uv run --locked fluffle --help`.
Install [GitHub CLI](https://cli.github.com/) and run `gh auth login` if you want Fluffle to infer
a profile from a repository's GitHub owner.

```bash
fluffle setup --check   # report what is missing
fluffle setup           # create ~/.fluffle, offer to install or start a runtime, build the runner image
```

`fluffle setup` checks Git, the `docker` command, and the Docker daemon. When something is
missing it shows the install or start command for your system (Homebrew with Colima on macOS,
apt or dnf on Linux, winget on Windows) and asks before running it. `--yes` runs them without
asking. Without a terminal, for example in CI, setup asks nothing and prints the commands instead.
When Docker is missing, the Homebrew command includes `docker-buildx`. Follow Homebrew's note
to let Docker find the plugin. On apt systems, setup includes `docker-buildx` only when
`apt-cache policy` lists an install candidate in the local package index.
The CodeRabbit CLI runs inside Fluffle's image, so you do not install it on the host.
If the image build says that `--mount` requires BuildKit, unset `DOCKER_BUILDKIT` if it is `0`. If
`docker buildx version` fails, the buildx plugin is missing: install
`docker-buildx` (Homebrew, where you also follow the note it prints, or Ubuntu) or `docker-buildx-plugin`
(Docker's own repositories), then run setup again.
When everything passes, setup ends with `Fluffle is ready. Next step: fluffle add <repo>`, or
`fluffle review <repo>` once a repository is mapped.

On Linux, when the daemon installed by apt is not running, setup offers
`sudo systemctl enable --now docker`. Using Docker without sudo needs your user in the `docker` group: run
`sudo usermod -aG docker $USER`, then log out and back in (or run `newgrp docker`) and run
`fluffle setup` again. Members of that group have root-level access to the machine. After a dnf
install, Podman needs no daemon or group; if its `docker` command cannot reach Podman, setup
offers `systemctl --user enable --now podman.socket`.

## Automatic checks

[Set up offline checks once](https://github.com/automationtester-in/fluffle/blob/main/docs/SCANNERS.md) to scan every repository reviewed
with the same Fluffle state: Ruff, Bandit, ShellCheck, zizmor, Gitleaks, OpenGrep,
Semgrep CE, Trivy and OSV-Scanner. Choose individual tools, cap concurrency and wait for
available CPU and memory. Review summaries show actual time, resource use and any
reported tokens and cost. Before a live review, Fluffle prints an estimate when it
has at least five similar successful runs. The policy is optional. You can also try local PR-Agent
and Aider checks on a frozen diff using your own model images. Both accept findings
only on added lines. CodeRabbit remains the primary reviewer.

## Everyday use

```bash
fluffle doctor
fluffle review ~/code/projects/service-one --uncommitted --dry-run
fluffle review ~/code/projects/service-one --uncommitted
fluffle runs --last 5
```

Use `fluffle add <repo> --profile <name>` to choose a profile explicitly, for example when the
repository has no GitHub `origin`. The dry run
prints the container command without starting the review. Use the run ID with
`fluffle logs <id>` to read its output or `fluffle stop <id>` to request a stop.
For a finished review, `fluffle logs <id>` prints the report if available. If a run
was cancelled or its report is missing, it prints the retained log when available. If
`fluffle prune` removed both, it says so and when.
For a grouped attempt, the output distinguishes the recorded stop request, Docker
confirmation, and the attempt's saved status. The worker records the final outcome.

In the dashboard's **Provider setup**, choose your repository root, create a CodeRabbit
profile, and sign in using the displayed terminal command. Check a local Git checkout and
map it to its default reviewer. Select reviewers explicitly when you start a
saved review request. Open the request to read the original reports as they arrive.

To get a browser notification for finished reviews, choose **Notify when reviews finish** in
the live dashboard and allow notifications. Keep the tab open. Reloading turns alerts off.

With Colima, make sure the VM shares both the repository and the state directory.
Use `fluffle --docker-context <context> doctor` to check a particular context.

### Where settings live

The default settings file is `~/.fluffle/config.toml` on macOS, Linux, and Windows.
Fluffle checks `--config`, then `FLUFFLE_CONFIG`, then this default. It does not discover a
settings file in the current directory. `fluffle setup --check` and `fluffle doctor` print the
effective settings path; setup checks that selected file and uses its Docker context.
Fluffle stores reports, credentials and quota data in `~/.fluffle/state` by default.
Set `--state-dir`, `FLUFFLE_STATE_DIR` or the `state` setting to override it, in that order.

The `root` setting in `config.toml` is the parent directory for the repositories you review.
If you move that directory, run `fluffle root set <new folder>`; each repository must be at the
same path under the new folder. You can move the Fluffle source checkout independently of this setting.

Commands that take a repository path (`add`, `map`, `unmap`, `review`, `batch` jobs,
`request start`, and `upstream --repo`) look it up the same way. An absolute path is used as given. A relative path
is taken from the current directory if that folder exists there, otherwise from `root`, so
`fluffle review projects/app` works from any directory. The repository must be inside `root`.

Even a dry run checks Git metadata before it chooses a base.
If you used `git init --separate-git-dir`, keep that Git directory inside `root` too, and run
`git config fluffle.checkout "$PWD"` once in the checkout, so that no other folder can claim its history.
Linked worktrees can share their main checkout's Git directory. Live reviews of local edits
also work with initialized submodules. Share both the checkout and the common Git directory with Docker. For shared clones and
other setups, see [Git metadata checks](docs/FEATURES.md#reviewing-the-current-checkout).

### Repository defaults

To review the same scope regularly, add a table for a mapped path in your private `config.toml`.
Quote the path below `root` with `/` between folders and no leading `./` or trailing `/`, even if
`repos` spells it differently. Run `fluffle check-config` after editing.

```toml
[defaults."projects/service-one"]
scope = "committed"
base = "main"
profiles = ["team-a", "team-b"]
```

With these settings, `fluffle review projects/service-one` reviews commits against `main`
with the mapped profile. Batch jobs use the same scope. `fluffle request start projects/service-one`
saves that comparison and starts **both** named profiles, each using its own allowance.
A supplied `--profile` replaces the list. Repeat the flag to choose several profiles for a request.

Each field is optional. For local edits set `scope = "uncommitted"` and omit `base`.
An explicit scope or base replaces the configured pair. To change just the base of a
committed-only live review, pass both `--committed --base trunk`. Dashboard actions and
saved retries keep their explicit selections. Defaults are not added to `findings`, `--usage`,
`--show-prompts` or `--help`, which start no review. Put `findings` first, before its options. Remapping keeps the defaults, including the
request profiles. Unmapping removes the table with the mapping.

### Onboarding with GitHub

`fluffle add <repo>` reads the repository's `origin` remote and your GitHub accounts from `gh`.

- If the owner is an account you are signed in to with `gh`, or an organization your active account belongs to, the repository is mapped to a profile named after that owner, with no further questions beyond one confirmation.
- Remotes through SSH aliases (for example `git@github-work:team/app`) are resolved with `ssh -G`, so a second account behind an alias works. An `https://` remote is matched on its literal host only, because git does not use SSH aliases for HTTPS.
- For a repository on GitLab, Bitbucket or another host, choose the profile yourself: `fluffle add <repo> --profile NAME`. Without `--profile`, Fluffle changes nothing, says where `origin` points, and prints that command. For gitlab.com and bitbucket.org it also names the owner, and suggests the profile with that name if you have one. It never picks it for you, because the same name on another service can be someone else.
- For a repository without a matching CodeRabbit account, pass `--profile NAME` to map it to an existing CodeRabbit profile. Use only accounts you are entitled to use. CodeRabbit decides what each account may review and applies its limits per developer. A name not already configured creates a new profile instead.
- `--profile` is an explicit onboarding choice. Fluffle does not switch profiles automatically. For a one-run choice without changing the repository mapping, use `fluffle review <repo> --profile NAME`.
- `config.toml` is changed only after you confirm, and only if the new version parses. Before each change, Fluffle keeps a copy of the previous version in `backups/` next to the settings file (`~/.fluffle/backups/` by default) under a timestamped name, such as `config.20261222T093015Z.toml`. Fluffle never deletes backups; remove old ones yourself.
- A repository that is already mapped keeps its profile: `fluffle add` with a different `--profile` asks before moving it. Without a terminal, with `--yes`, or if you decline, nothing changes and Fluffle prints the command that moves it.
- CodeRabbit's own sign-in is separate. The browser decides which CodeRabbit account is used, so check it when the sign-in page opens.

### Change settings from the terminal

```bash
fluffle map ~/code/projects/service-one team-b   # map a repository, or move it to another profile
fluffle unmap ~/code/projects/service-one        # remove its mapping; the checkout and reports stay
fluffle profile add team-c --limit 5             # add a profile (default target: 3 per hour)
fluffle profile set-limit team-c 8               # match the account's CodeRabbit plan limit
fluffle root set ~/work/code                     # after moving your repositories folder
```

Each command validates the new settings before it saves them and keeps the previous version in
`backups/`. `map` needs an existing profile. `unmap` also works after the checkout was deleted.
`root set` changes nothing if a mapped repository is not a Git checkout at the same path under the new
folder, and names each one. It works when the old root is already gone. The dashboard can add
profiles and change mappings too.

## Review a saved change with several profiles

```bash
fluffle request start ~/code/projects/service-one --base main --profile team-a --profile team-b
fluffle request start ~/code/projects/service-one --base main --profile team-a --detach
fluffle request list
fluffle request show REQUEST_ID
fluffle request add REQUEST_ID --profile team-c
fluffle request retry REQUEST_ID RUN_ID
fluffle request stop REQUEST_ID            # all active attempts
fluffle request stop REQUEST_ID RUN_ID     # one attempt
```

To review the same saved change with a local model, pin a
[PR-Agent image](https://github.com/automationtester-in/fluffle/blob/main/docs/PR-AGENT.md#local-policy-adapter)
in `reviewers.toml`, then run
`fluffle request add REQUEST_ID --provider pr-agent --profile local`.
The new attempt gets a frozen diff and runs offline. It uses no CodeRabbit slot.
Read its locations with `fluffle logs RUN_ID` within seven days; after that, open the
**PR-Agent (local)** line of the run in the dashboard. Retry keeps the provider and profile.

`request start` needs at least one profile, from `--profile` or the
[repository defaults](#repository-defaults). Any `--profile` replaces the default list.
The command waits until every attempt finishes. With
`--detach` it returns once a background worker has taken over, and prints how to follow and stop the
reviews. The worker keeps running after you close the terminal; its output is in `launches/` in the
state folder. If it dies, `request show` lists the attempt as "worker exited" and `request retry`
starts it again.

`request show` and `request list` print tables; pass `--json` for JSON. The other `request` commands
print JSON. `request stop` returns an object keyed by run ID.
Each result reports `stop_requested`, `docker_confirmed`, and the saved `status`.
`request list` skips damaged saved-request records and prints a warning to stderr; valid
requests remain in the output.
Queued attempts are marked stopped without Docker. For a running attempt, Fluffle
records stop intent before contacting the Docker daemon saved for that attempt. If
Docker cannot confirm a stop, Fluffle still returns the recorded intent. An explicit
terminal attempt returns `stop_requested: false` with its current status. Bulk stop
includes only attempts that accepted the request.

Committed requests need a configured base or `--base REF`. Fluffle resolves the base and HEAD when you start the
request. For local edits, use `fluffle request start . --uncommitted --profile team-a`.
Fluffle records the saved HEAD as the base and ignores any supplied `--base`. Add
`--include-untracked` to include files that Git does not ignore. The checkout needs at least
one commit. The saved input lives in private Fluffle state. Adding a reviewer or retrying
uses that input even after you switch branches. Each attempt has a run ID for
`fluffle logs RUN_ID` and a separate result in the dashboard.

A request saves Git objects and a patch, so it refuses checkouts with a Git LFS attribute rule
(even if no LFS file is in the change), local edits inside a submodule, and replace refs.
Submodule contents are not included. Commit or stash those edits, or use
`fluffle review` for that checkout.

Each profile uses its own allowance. A quota refusal on one profile leaves the
other runs available. Pass `--wait` to `start`, `add`, or `retry` to wait for an available slot;
the dashboard's Add and Retry never wait. Grouped attempts use the profile's saved sign-in and run
CodeRabbit in agent mode; an API key applies only to `fluffle review` and `batch`. To stop an
individual attempt, pass its run ID after the request ID. After a Docker create
timeout, Retry checks the original daemon before it starts a new attempt. `fluffle stop RUN_ID`
also stops a grouped attempt through its saved Docker target. If that run ID is unknown,
the hint points to `fluffle runs`.

Saved inputs stay until you prune them. After `fluffle prune` removes a request's saved input, the
request and its attempts remain in `request list` and `request show`, marked as expired
(`input_expired_at` with `--json`), and `request add`, `request retry`, and the dashboard refuse to
start new attempts for it.

## Delete old artifacts

```bash
fluffle prune --dry-run                  # preview, removes nothing
fluffle prune --older-than 2w            # default cutoff: 30d; units h, d, w
fluffle prune --archive /path/to/reviews.tar.age --identity-file /path/to/identity.txt
```

`prune` deletes reports, evidence, retained logs, background launch logs, saved request inputs
(Git packs and patches), cached Git packs, pinned `docker-targets/` folders, and (with `--remove-fences`) create-fence
containers older than the cutoff. It prints how many it found, removed, and kept, with the reason
for each kept item. It never touches a queued or running review, a request with an unfinished
attempt or pending Docker cleanup, or anything reached through a symbolic link. Run history rows
and request records stay; `fluffle logs` and the dashboard say when an artifact was pruned.

With `--archive`, Fluffle first verifies the [archive](https://github.com/automationtester-in/fluffle/blob/main/docs/ARCHIVE.md) (pass `--identity-file`
for an encrypted one) and deletes a saved input only when the archive holds that request's input
with matching checksums; otherwise the input is kept as "not in archive". Without `--archive`,
saved inputs past the cutoff are deleted without a backup check. Create-fence containers are
listed on the selected Docker context and kept unless you pass `--remove-fences`. Pass it only after
the Docker daemon has restarted, or when you are sure no old container create can still arrive. If
Docker cannot be reached, that row is skipped. Launch logs are kept while any review or
grouped attempt is active, because a launch log is not tied to a run ID.

For an [enrolled remote worker](https://github.com/automationtester-in/fluffle/blob/main/docs/REMOTE-EXECUTION.md), give `worker submit` an existing run
ID to resend that attempt. Omit the run ID to submit the same saved request as a new attempt.
Set `--checkout-root` on the worker to keep expanded checkouts on a separate filesystem.

## Authentication

Each profile needs one of these. Neither stores credentials in the repository or in the run index.

**Browser login (default).** Run `fluffle login <profile>`. It starts CodeRabbit's sign-in flow inside a disposable container and saves the login in that profile's private credential directory. Check it with `fluffle status <profile>`. If the saved session needs to be replaced, run `fluffle login <profile> --relogin`; Fluffle signs out the saved session first, verifies it was cleared, then starts a new browser login.

**API key.** If you hold a CodeRabbit API key for the account, give it to Fluffle from a file,
standard input, or the `FLUFFLE_CODERABBIT_API_KEY` environment variable.

```bash
fluffle review /path/to/repo --uncommitted --api-key-file ~/.config/coderabbit/key
secret-tool lookup service coderabbit | fluffle review /path/to/repo --api-key-file -
FLUFFLE_CODERABBIT_API_KEY="$(cat ~/.config/coderabbit/key)" fluffle batch jobs.txt
```

`batch` takes the same `--api-key-file`. Without one, the environment variable is used if set, and
otherwise the profile's saved sign-in. The file must hold only the key; surrounding whitespace is
ignored. Fluffle writes the key to a private file (mode 0600, in a new owner-only folder under
`secrets/.api-keys/` in the state folder, beside the profile logins), mounts it read-only into the
review container, and removes it when the review ends, fails, or is interrupted with Ctrl+C or
SIGTERM. A folder left by a hard kill is removed by a later review once it is an hour old and its
process is gone. Any Docker setup that can mount the profile logins can mount the key. Only the
file's path reaches the container's environment. The key is not on the `docker` command line, in
`docker inspect`, in dry-run output, or in the run index, evidence, or logs. `--region` is
forwarded to CodeRabbit.

When using a key, keep these limits in mind.

1. Make sure the key belongs to the account the profile is mapped to. The runner cannot check this for you.
2. Inside the container the runner hands the key to CodeRabbit as `--api-key`. On a Linux host,
   other local users can see the command lines of container processes while the review runs, so
   `review` and `batch` print a one-line warning there. On a shared machine, prefer the browser login.
3. Fluffle refuses a key typed as `--api-key VALUE` or `--api-key=VALUE`, in `review` (also after
   `--`), in a `batch` jobs file, and in `login` and `upstream`, before any container starts. A typed
   key would stay in your shell history or the jobs file and in the process list. Give the key as
   shown above, or sign the profile in through the browser. Replace a key you have already typed.

If a login stops working, `fluffle status <profile>` shows it as not signed in. Sign in again, or pass a current API key.

## Command help

Run `fluffle` on its own for common commands grouped by task. On narrow screens, each description appears below its command.

Run `fluffle --help` for all commands and `fluffle <command> --help` for command options.
Help also works after the repository or profile argument. `fluffle login PROFILE --relogin` forces a fresh CodeRabbit browser login.
Put global options, such as `--config` and `--docker-context`, before the command.

| Command | Use |
|---|---|
| `setup` | Check and prepare Git, Docker, and the runner image. |
| `add` | Map a Git repository to a CodeRabbit profile. |
| `map`, `unmap` | Move a repository to an existing profile, or remove its mapping. |
| `profile` | Add a profile (`profile add`) or change its hourly target (`profile set-limit`). |
| `root` | Change the folder that holds your repositories (`root set`). |
| `login`, `status`, `list` | Sign in, check authentication, or list profile mappings and usage. |
| `review`, `batch` | Review one repository or run the jobs in a file. |
| `request` | Save one Git change and review it with one or more named CodeRabbit profiles. |
| `hosted REPO PR` | Read GitHub app reviews and their commits. Add `--save-to ID` to keep a snapshot with a matching committed request. |
| `greptile OWNER/REPO PR` | Preview a Greptile review request. Only `--post` posts a GitHub comment and may spend Greptile credits. |
| `history` (`runs`), `logs`, `stop` | Find a review, read its output, or stop it by ID. |
| `prune` | Delete old reports, logs, saved inputs, and Docker leftovers. History stays. |
| `dashboard` (`dash`) | Write an HTML snapshot or serve the live dashboard. |
| `check-config` (`check`), `doctor` | Validate settings and check your environment. |
| `coderabbit-version` | Print the upstream CLI version in the runner image. |
| `usage` | Show CodeRabbit review allowance and billing-period usage for one profile. |
| `upstream` | Forward a CodeRabbit command and return its terminal output and exit code. |
| `completion` | Generate a tab-completion script for your shell. |

With Greptile already enabled on the repository, run `fluffle hosted . 7 --save-to ID` to save
the reviews on PR 7. Read them offline with `fluffle request show ID`. The repository, base and head
must match. See [hosted reviews](https://github.com/automationtester-in/fluffle/blob/main/docs/FEATURES.md#reviews-posted-by-apps)
for the scope and how to request another review.

See [CodeRabbit CLI compatibility](https://github.com/automationtester-in/fluffle/blob/main/docs/CODERABBIT.md) for the runner version, supported commands, and current gaps.

Pass Fluffle review options such as `--dry-run`, `--profile`, and `--wait` before or
after the repository path. Put CodeRabbit options such as `--base`, `--dir`, and
`--uncommitted` after the path. A literal `--` ends Fluffle option handling for the review.

```bash
fluffle review ~/code/app --base main --dir src --dry-run
fluffle review --profile team-b ~/code/app --uncommitted
fluffle review ~/code/app --uncommitted --wait
fluffle --config ~/settings/config.toml list --json
```

For local edits, `--uncommitted`, `--type uncommitted`, `--type=uncommitted`, `-t uncommitted`,
and `-tuncommitted` use the same base. If you omit the base and have no fetched branches
from `origin`, Fluffle uses HEAD. If there is no commit yet, make the first commit before reviewing.

### Shell completions

Load the script in your current shell. To load it in future sessions, put the same line in
your shell's startup file. For Zsh, run `autoload -Uz compinit && compinit` first if your
configuration has yet to initialize completions.

| Shell | Command |
|---|---|
| Bash | `eval "$(fluffle completion bash)"` |
| Zsh | `eval "$(fluffle completion zsh)"` |
| Fish | `fluffle completion fish \| source` |
| PowerShell | `fluffle completion powershell \| Out-String \| Invoke-Expression` |

Completion reads the CLI parser and offers Fluffle commands, aliases and options.
It runs without profile settings or Docker.

### Repositories without commits

CodeRabbit resolves the branch from `HEAD`, so a repository with no commits may fail. By default the runner warns, runs the review anyway, and records any failure in the run index, where it appears in `history` and on the dashboard. Pass `--preflight` to refuse such a repository before any container starts. A refused run uses no quota.

### Exit codes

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

### Environment variables

| Variable | Purpose |
|---|---|
| `FLUFFLE_CONFIG` | Path to the settings file (default: `~/.fluffle/config.toml`) |
| `FLUFFLE_STATE_DIR` | State directory (default: `~/.fluffle/state`) |
| `FLUFFLE_DOCKER_CONTEXT` | Docker context, e.g. `colima-<profile>` or `desktop-linux` |
| `FLUFFLE_CODERABBIT_API_KEY` | CodeRabbit API key for `review` and `batch` when `--api-key-file` is not given |
| `FLUFFLE_SOURCE` | Folder with a different Dockerfile to build the image from (normally not needed) |

## Parallel reviews and batches

Several reviews can run at once, and different profiles run in parallel. Two separate rules apply:

- **Concurrency (batch only, always on):** within one `fluffle batch`, at most N jobs run at the same time for a profile, where N is the profile's `reviews-per-hour`, and at most `--jobs` run overall.
- **Rolling-hour target (all reviews):** each container records its start under a file lock on the profile's ledger, so the count is exact. Without `--wait`, Fluffle warns at the target and submits anyway. With `--wait`, it waits for a free slot.

Workers take turns across profiles with available capacity, skipping full profiles. Each profile’s jobs are assigned in file order. The summary follows file order even when reviews finish out of order.

Put the jobs in a file (outside the repository if it names your repositories), one per line:

```text
/path/to/your/code/service-one --base-commit <sha> --dir apps
/path/to/your/code/service-one --base-commit <sha> --dir packages/db
/path/to/your/code/website --profile team-b --uncommitted
```

```bash
fluffle batch jobs.txt --jobs 4
```

Each non-empty, non-comment line has the form `<repository-path> [--profile NAME] [CodeRabbit options...]`. The profile override, when present, must immediately follow the repository path. A relative repository path is taken from the current directory if it exists there, otherwise from `root`. Quote paths or option values containing spaces with single or double quotes. On Windows, the jobs file preserves backslashes in drive and UNC paths. Fluffle sends each submitted job to its selected profile. Pass `--wait` to hold jobs at the local hourly target. Use a positive worker count with `--jobs`. Pass `--api-key-file` to the batch command to use one [API key](#authentication) for every job. Use `fluffle review` for Fluffle options such as `--dry-run` and `--preflight`. Ctrl+C cancels waiting jobs and asks Docker to stop active reviews. The batch summary includes completed results and per-job exit codes.

Linked git worktrees are supported. The runner mounts the shared `.git` directory read-only at its own path, so a worktree reviews like any repository.

## Quota and profile overrides

Three user journeys cover a busy profile and a one-off profile choice.

**Without `--wait` (the default).** Fluffle warns when the chosen profile reaches its local hourly target and still sends the review to CodeRabbit. The provider can accept it or refuse it under its own plan limit. Fluffle records the result and reports the reset time when available. New profiles default to a target of 3 per rolling hour, CodeRabbit's Free-plan CLI limit. Set the target to your plan's limit ([CodeRabbit plans](https://docs.coderabbit.ai/management/plans)); CodeRabbit's limit is the one that applies.

**A full profile, with `--wait`.** The host waits, and the dashboard shows its position among reviews waiting for that profile. When a slot opens, the review starts. The container checks the ledger again under its lock. If another review took the last slot in between, the container refuses without running CodeRabbit, and the runner prints `Another review took the last slot. Waiting again...` and waits again. A refused attempt is not recorded, so the run index has one row for the review that actually ran.

**A one-run profile override (`--profile NAME`).** The review runs on the named profile, and the repository's mapping in `config.toml` does not change, so the next run uses the mapped profile again. The override uses the selected profile’s hourly target and provider account. Nothing falls back to another profile automatically.

```bash
fluffle review --profile team-b ~/code/app --uncommitted
```

On the dashboard, a start shows as accepted only after the container prints its admission line. If the launch fails or CodeRabbit refuses it, the dashboard shows the runner’s reason.

## Configure config.toml

Settings are [TOML](https://toml.io). [config.example.toml](https://github.com/automationtester-in/fluffle/blob/main/config.example.toml) describes every setting.

```toml
# relative to this file if not absolute
root = "/path/to/your/code"

[profiles.team-a]
reviews-per-hour = 3          # target per rolling hour
repos = [                     # paths under root
  "projects/service-one",
]
```

On Windows, write paths in single quotes (`root = 'C:\code'`) or with forward slashes
(`root = "C:/code"`). In double quotes, TOML reads a backslash as the start of an escape.

Fluffle rewrites the file whenever it saves a change: profiles and repositories are sorted, and
comments are not kept. The previous version is always kept in `backups/` next to the file.

**Settings from an older Fluffle.** Earlier builds used a line-based `profiles.conf`. If
`~/.fluffle/config.toml` is missing and `~/.fluffle/profiles.conf` exists, Fluffle asks you to run
`fluffle setup`, which converts it. The old file stays in place for older builds that share the
folder, and a copy goes into `backups/`. For a file elsewhere, run
`fluffle --config <its folder>/config.toml setup`, then point `--config` or `FLUFFLE_CONFIG` at
that `config.toml`.

- Profile names start with a letter, digit, or `_`, then use letters, digits, `-`, and `_` (64 characters at most). Fluffle
  refuses two names that differ only in case, because macOS and Windows defaults would give them
  one credential folder and one report folder. The name `evidence`, in any letter case, is reserved for Fluffle's
  review evidence. Stop active reviews for the existing profile before migrating it. Rename the
  profile's `[profiles.NAME]` table in `config.toml` (or, before `fluffle setup` converts it, its lines in `profiles.conf`), then copy `secrets/<original-name>` to `secrets/<new-name>` using the exact spelling
  chosen for the new profile. Create `data/<new-name>` with owner-only access and copy the old
  profile's `.ledger` and `.coderabbit-limit.json`, if present, into it to preserve quota history.
  Use the original profile's exact spelling to locate those files. Keep existing reports and
  structured evidence at their original paths so the run index can still find them. New reviews
  use `data/<new-name>`. Saved grouped requests still name the original
  profile and cannot be retried after that profile is renamed.
- Optional settings: `state = "<folder>"` for the state folder and `context = "<name>"` for the
  Docker context. Command-line options and environment variables override both.
- Optional table: `[runner-limits]` sets the memory, CPU and process limits of CodeRabbit
  containers. See [container resource limits](#container-resource-limits).
- Fluffle refuses unknown settings and values of the wrong type, and names the setting to fix.

- Each repository appears once, under one profile.
- Paths must stay under `root`. `..`, absolute paths, and drive letters are rejected.
- `config.toml` is git-ignored because it names your repositories. Only `config.example.toml` is committed.
- You can keep `config.toml` and the state directory outside the repository. Set `--config` and `--state-dir`.

### Container resource limits

Every CodeRabbit container that `review`, `login`, `upstream` and `usage` start runs with Docker
memory, CPU and process limits. The defaults are 4 GiB of memory (`--memory=4g`), 2 CPUs
(`--cpus=2`) and 1,024 processes and threads (`--pids-limit=1024`). A normal review uses far less;
the limits cap what one runaway container can take. They protect the rest of the Docker VM only when
they are lower than what the VM has, so see the sizing notes below. To change them, add a `[runner-limits]` table to `config.toml` with any of the three keys:

```toml
[runner-limits]
memory = "6g"
cpus = 4
pids = 2048
```

- `memory` is a whole number of megabytes or gigabytes, such as `3072m` or `6g` (at least `6m`).
- `cpus` is a number of CPUs from `0.01`, with at most two decimals, such as `1.5`.
- `pids` is a positive whole number of processes and threads.
- `"none"` turns that limit off, for example `memory = "none"`. Keys you leave out keep
  their defaults. Fluffle refuses any other value before it starts a container. `fluffle review
  --dry-run` prints the flags.

Size the limits for the Docker VM, not the computer:

- **Colima** starts a 2-CPU, 2 GiB VM by default. The 2-CPU limit fits; the memory limit only
  bites if you give the VM more than 4 GiB (`colima start --cpu 4 --memory 8`). For parallel
  reviews or batches, give the VM about 1 GiB plus 1 GiB per concurrent review, or lower
  `memory` so several reviews fit.
- **Docker Desktop** sets the VM's CPUs and memory under Settings → Resources. Keep `cpus` at or
  below the VM's CPU count.
- A Docker VM or host with **one CPU** refuses `--cpus=2` with `range of CPUs is from 0.01 to 1.00`.
  Set `cpus = 1` under `[runner-limits]`, or give the VM more CPUs.
- **Rootless Docker** (the remote worker) applies the limits only when systemd delegates the
  cgroup v2 `memory`, `cpu` and `pids` controllers to the user; otherwise Docker warns and runs
  without them.

## The dashboard

`fluffle dashboard` writes a read-only `dashboard.html` into the state directory. It has no network dependencies and links to report files by relative path, so move them together.

`fluffle dashboard --serve` serves a live page on loopback (port 8765 by default). It prints a
private access URL for this launch; treat it as a secret. With `--open`, a temporary local page
redirects your browser to that URL so the token stays out of the browser launch command, and the
terminal shows only the address without the token (the full URL if no browser could be opened). Anyone with the URL can use the dashboard until
the server stops. After a restart, use the newly printed URL, or start with `--open` again.
The server drops a connection that sends nothing for 30 seconds.

- Loopback only. Requests with any other `Host` header are refused, which blocks DNS-rebinding attacks.
- A random token for this launch is required on every page, API, report, and log request. POST requests also require a same-origin `Origin` and `Sec-Fetch-Site` value.
- Refreshes review history every four seconds and streams logs for active reviews.
- Starts and stops reviews through the local server. **Run again with same scope** repeats the saved scope options on the current checkout and profile.
- Creates and manages grouped review requests.
- Shows per-profile quota bars and the next free slot.
- Shows 25 finished standalone runs per page. Search, sort, and filter the full history by profile or result.
- Shows incomplete, skipped, reused, and gate-blocked CodeRabbit agent-mode runs in review history.
- Opens any report in a dialog. Report text is inserted with `textContent`, never as HTML.
- Sends a strict Content-Security-Policy with a per-page nonce, and no third-party resources.

See the [dashboard guide](https://github.com/automationtester-in/fluffle/blob/main/docs/DASHBOARD.md) and [user journeys](https://github.com/automationtester-in/fluffle/blob/main/docs/USER-JOURNEYS.md)
for setup, live review, and history workflows.

Times default to your computer's time zone. Use `--tz` with an IANA name such as `Asia/Kolkata` or `UTC`.

## Data flow and terms

Fluffle is an independent project. It is not made by or affiliated with CodeRabbit.

Fluffle runs CodeRabbit's own CLI as published. When you build the runner image on your machine,
CodeRabbit's official installer downloads the pinned CLI release from CodeRabbit and verifies its
signed checksums. Fluffle does not modify, bundle, or redistribute the CLI: the Python package
contains no CodeRabbit code, and no runner image is published. Use of the CLI and the CodeRabbit
service is governed by [CodeRabbit's terms of service](https://www.coderabbit.ai/legal/terms-of-service).

| Destination | What is sent | When |
|---|---|---|
| CodeRabbit | The review input: committed changes, and uncommitted or untracked files with `--uncommitted`; the files the CodeRabbit CLI reads from the mounted checkout; the profile's sign-in or API key | Every review, login, and `upstream` command |
| GitHub | Your account and organization names, read with `gh` | `fluffle add` and onboarding |
| Docker registries, Debian, CodeRabbit's download site | Image and package downloads | `fluffle setup` and image builds |
| PyPI | Package downloads | Install and update |
| Your remote worker | The saved change and job data, over SSH | Only if you configure the worker pilot |

Optional scanners run without network access. An optional model reviewer sends code wherever its
model endpoint is; that provider's terms then apply.

Locally, Fluffle keeps reports, logs, saved changes, the quota ledger, and sign-ins under the state
folder (default `~/.fluffle/state`). Logs older than seven days are removed the next time a review finishes
(launch logs, the next time the dashboard or `request start --detach` starts a review);
`fluffle prune` removes older reports and saved inputs.

Each profile signs in to its own CodeRabbit account. Use only accounts you are entitled to use, and
follow [CodeRabbit's terms](https://www.coderabbit.ai/legal/terms-of-service), its
[privacy policy](https://www.coderabbit.ai/privacy-policy), and its
[plan limits](https://docs.coderabbit.ai/management/plans). Fluffle does not raise or pool
CodeRabbit's limits. Docker Desktop requires a paid subscription for larger organizations; see
[Docker's licence terms](https://docs.docker.com/subscription-billing/desktop-license/).

## Security and platform support

Fluffle mounts the repository and the chosen profile's credentials read-only during a review,
and the profile's report folder read-write. The container has a read-only root filesystem, drops
Linux capabilities, and uses no Docker socket. It has network access, because CodeRabbit needs it,
and [memory, CPU and process limits](#container-resource-limits). This protects your machine from the container;
it does not limit what CodeRabbit receives. Fluffle and the runner ignore programs named by the Git config of the checkout
or any of its submodules (fsmonitor, hooks, filters, textconv, signature programs) and refuse a
checkout whose config sets an external diff command. They refuse a checkout that contains the state
folder. Once started, the installed `fluffle` command does not run programs or Python modules from the
current folder; [SECURITY.md](https://github.com/automationtester-in/fluffle/blob/main/SECURITY.md) lists the
limits, including `cmd.exe` on Windows. CodeRabbit receives review input, and reports can contain source excerpts. Treat
`~/.fluffle/state`, logs, and dashboard screenshots as private.

The dashboard listens on loopback. Use the live dashboard from the machine running Fluffle.
See [SECURITY.md](https://github.com/automationtester-in/fluffle/blob/main/SECURITY.md) for the reporting process and [architecture](https://github.com/automationtester-in/fluffle/blob/main/docs/ARCHITECTURE.md)
for container and dashboard details.

The runner targets `linux/arm64` and `linux/amd64`. Use the native ARM image on Apple Silicon.
On Windows, use Docker Desktop in Linux container mode and keep the state directory under your
private user profile.

## Development and releases

See [CONTRIBUTING.md](https://github.com/automationtester-in/fluffle/blob/main/CONTRIBUTING.md) for local checks and [the release guide](https://github.com/automationtester-in/fluffle/blob/main/docs/RELEASING.md)
for building and verifying distributions before publishing.

## Troubleshooting

- **Docker unavailable, or doctor shows the daemon as FAIL:** start Docker Desktop or Colima, then retry. For Colima, choose its context with `--docker-context colima-<profile>`. After a crash, Colima can refuse to start because its disk is still marked as in use. `fluffle setup --check` then names the disk and prints the command that clears the mark. Fluffle never clears it for you.
- **`bind source path does not exist`:** the state directory or repository is not under a path the Docker engine shares. Move them under a shared folder, or change the Colima mount.
- **Profile not signed in (exit 78):** run `fluffle login <profile>` and finish the browser flow, or pass a current key with `--api-key-file`.
- **CodeRabbit plan limit (exit 76):** CodeRabbit refused the review. `fluffle list` and the dashboard show the reset time when CodeRabbit reports it. Wait for the reset; CodeRabbit's limit applies to the account.
- **Local hourly target reached:** Fluffle warns and submits anyway. Add `--wait` to wait for a slot instead.
- **HEAD moved (exit 77):** the checkout changed after the review started. Run it again.
- **`has no profile mapping`:** run `fluffle add <repo>`, or add the path to a profile's `repos` in `config.toml`.
- **`Too many files` from CodeRabbit:** narrow the scope with `--base`, `--dir`, or a single commit. The runner warns when a scope exceeds 150 files.
- **Review failed on a repository without commits.** Create the first commit or pass `--preflight` to refuse the run before starting a container.
- **A large review fails with exit 137 or `Killed` in its log:** the container probably hit its
  memory limit. Raise `memory` in [`runner-limits`](#container-resource-limits), or narrow the scope.
- **`range of CPUs is from 0.01 to 1.00`:** the Docker VM has fewer CPUs than `runner-limits` asks
  for. Set `cpus = 1` under `[runner-limits]` in `config.toml`, or give the VM more CPUs.
- **Ledger and run index disagree:** the ledger is written by the container when a review starts. The run index is written by the host when a run ends. A run that fails before the container starts appears in neither.

## License

MIT. See [LICENSE](https://github.com/automationtester-in/fluffle/blob/main/LICENSE).

## Documentation

| Document | For |
|---|---|
| [AGENTS.md](https://github.com/automationtester-in/fluffle/blob/main/AGENTS.md) | Repository instructions for coding agents. |
| [CLAUDE.md](https://github.com/automationtester-in/fluffle/blob/main/CLAUDE.md) | Claude Code notes. Points to AGENTS.md. |
| [docs/ARCHITECTURE.md](https://github.com/automationtester-in/fluffle/blob/main/docs/ARCHITECTURE.md) | How the modules, files and security model fit together. |
| [Dashboard](https://github.com/automationtester-in/fluffle/blob/main/docs/DASHBOARD.md) | Provider setup, saved requests, history, and reports. |
| [Features](https://github.com/automationtester-in/fluffle/blob/main/docs/FEATURES.md) | Every command and feature in the current code, exit codes, and known issues. |
| [User journeys](https://github.com/automationtester-in/fluffle/blob/main/docs/USER-JOURNEYS.md) | Tasks users can complete today and planned multi-provider workflows. |
| [CodeRabbit](https://github.com/automationtester-in/fluffle/blob/main/docs/CODERABBIT.md) | Provider login, commands, and review evidence. |
| [Private review archives](https://github.com/automationtester-in/fluffle/blob/main/docs/ARCHIVE.md) | Use `fluffle archive export`, `verify`, `show`, and `restore` to preserve, read, and replay reviews. |
| [Automatic checks](https://github.com/automationtester-in/fluffle/blob/main/docs/SCANNERS.md) | The optional review policy: offline scanners, local PR-Agent and Aider, limits and evidence. |
| [PR-Agent](https://github.com/automationtester-in/fluffle/blob/main/docs/PR-AGENT.md) | Offline reviewer setup and synthetic pilot results. |
| [Reviewer research](https://github.com/automationtester-in/fluffle/blob/main/docs/REVIEWER-RESEARCH.md) | Provider candidates and evaluation criteria. |
| [Remote execution](https://github.com/automationtester-in/fluffle/blob/main/docs/REMOTE-EXECUTION.md) | Enroll a rootless Docker worker over OpenSSH and submit reviews with `fluffle worker`. |
| [Release guide](https://github.com/automationtester-in/fluffle/blob/main/docs/RELEASING.md) | Check, package, and publish an approved candidate. |
| [ROADMAP.md](https://github.com/automationtester-in/fluffle/blob/main/ROADMAP.md) | The ordered plan with acceptance checks, and the decisions on record. |
| [CHANGELOG.md](https://github.com/automationtester-in/fluffle/blob/main/CHANGELOG.md) | What changed in each release. |
| [CONTRIBUTING.md](https://github.com/automationtester-in/fluffle/blob/main/CONTRIBUTING.md) | How to set up, test and send a change. |
| [SECURITY.md](https://github.com/automationtester-in/fluffle/blob/main/SECURITY.md) | How to report a vulnerability, and the threat model. |
| [CODE_OF_CONDUCT.md](https://github.com/automationtester-in/fluffle/blob/main/CODE_OF_CONDUCT.md) | Participation standards and reporting. |
