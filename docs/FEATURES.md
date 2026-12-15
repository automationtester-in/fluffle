# Fluffle features

What the current code does. Planned work is in the [roadmap](../ROADMAP.md); tasks a user can
complete are in [user journeys](USER-JOURNEYS.md).

Fluffle has one review provider today: the CodeRabbit CLI, running inside Fluffle's runner
image. A *profile* is one CodeRabbit account with its own sign-in and hourly target.

## Machine setup and diagnostics

| Feature | Command | Notes |
| --- | --- | --- |
| Prepare the machine | `fluffle setup [--check] [--yes]` | Creates `~/.fluffle`, checks Git, `docker`, and the daemon, offers install or start commands (Homebrew and Colima on macOS, apt or dnf on Linux, winget on Windows), and builds the runner image. `--check` changes nothing. |
| Check the environment | `fluffle doctor` | Python, Docker, settings, and permissions. |
| Validate settings | `fluffle check-config` (`check`) | Parses `profiles.conf` and prints mappings. Warns when a profile's target exceeds the plan CodeRabbit reports. |
| Runner version | `fluffle coderabbit-version` | The CodeRabbit CLI version in the runner image (pinned in `image/Dockerfile`). |
| Shell completion | `fluffle completion bash\|zsh\|fish\|powershell` | Works without settings or Docker. |

## Profiles, accounts, and mapping

| Feature | Command | Notes |
| --- | --- | --- |
| Map a checkout | `fluffle add REPO [--profile NAME] [--limit N] [-y]` | Infers the profile from the `origin` GitHub owner using `gh` (your accounts, your organizations, other `gh` accounts, SSH host aliases via `ssh -G`). On first run, creates `profiles.conf` with the repository's parent as `root`. Offers sign-in for a new profile. |
| Sign in | `fluffle login PROFILE [--relogin]` | CodeRabbit's browser sign-in inside a disposable container. `--relogin` signs out and verifies before signing in again. |
| Sign-in state | `fluffle status [PROFILE] [--show-account]` | `--show-account` prints the CodeRabbit identity in the terminal. |
| Profiles and usage | `fluffle list [--json]` | Profiles, sign-in state, hourly use, provider plan limit if known, repositories. |
| Provider allowance | `fluffle usage PROFILE [--agent]` | CodeRabbit's own allowance and billing-period usage. |
| Provider commands | `fluffle upstream [--repo REPO] [--write-repo] [--persist-home] PROFILE -- CMD` | Runs an allowlisted CodeRabbit command (for example `auth org`, `usage`, `config`, `pullrequest`) in the runner. `review` and `update` are refused. |

Owner detection works for GitHub remotes only. For any other remote, pass `--profile`.

Profile names are case-insensitively reserved when they would share Fluffle's internal state
folders. In particular, `evidence` is reserved for structured review evidence.

## Reviewing the current checkout

| Feature | Command | Notes |
| --- | --- | --- |
| One review | `fluffle review REPO [--profile NAME] [--wait] [--preflight] [--dry-run] [--max-files N] [CodeRabbit options]` | Mounts the live checkout read-only. CodeRabbit options such as `--base`, `--dir`, `--uncommitted`, `--agent`, and `--api-key` pass through. |
| Dry run | `--dry-run` | Prints the container command with `--api-key` redacted. |
| Scope checks | automatic | Refuses broken worktree metadata and an unresolvable base before using a slot. Warns above 150 files (`--max-files`). Pins HEAD for `--uncommitted` in a repository without a remote. |
| Repository without commits | `--preflight` | Refuses before any container starts. Without it, the runner warns and runs. |
| Many reviews | `fluffle batch FILE [--jobs N] [--wait]` | One job per line. Per-profile concurrency is capped at the profile's target. Ctrl+C cancels waiting jobs and stops active ones. |
| Linked worktrees | automatic | The shared `.git` directory is mounted read-only. |

## Hourly target and provider limits

- Each profile has a local hourly target (default 20 per rolling hour), counted in a ledger
  inside the container under a file lock.
- **Default is advisory.** At the target, Fluffle warns and submits anyway. CodeRabbit decides.
- `--wait` makes the host wait for a free slot and retry if another review took it first.
- A structured CodeRabbit plan refusal is recorded as `rate_limited`, refunds the local slot,
  and shows the reset time in `list` and the dashboard. A plain-text refusal keeps the slot.
- Fluffle never switches profiles automatically.

## Saved changes reviewed by several profiles (grouped requests)

| Feature | Command | Notes |
| --- | --- | --- |
| Start | `fluffle request start REPO --profile A [--profile B ...] [--base REF] [--uncommitted] [--include-untracked] [--wait]` | Committed reviews require `--base REF`. Local edits use saved HEAD as the base and save a checksummed patch. One request ID and one run ID per attempt. Blocks until every attempt finishes. Output is JSON. |
| Inspect | `fluffle request show REQ`, `fluffle request list` | JSON. |
| Add a reviewer | `fluffle request add REQ --profile C [--wait]` | Uses the saved input even after a branch switch. |
| Retry | `fluffle request retry REQ RUN [--wait]` | New run ID linked to the earlier attempt. |
| Stop | `fluffle request stop REQ [RUN]` | JSON object keyed by run ID, with `stop_requested`, `docker_confirmed`, and saved `status`. Queued attempts stop without Docker. Running attempts record intent before contacting their saved Docker target. |

An explicit terminal attempt returns `stop_requested: false` and its current status. Bulk stop
returns only attempts that accepted the request. `docker_confirmed` is null when stopping
the attempt requires no Docker call.

- Any configured profile can review a request, mapped to the checkout or not.
- One active attempt per profile per request.
- Grouped attempts run CodeRabbit in agent mode and use the profile's saved sign-in
  (`--api-key` is not supported here).
- Each attempt is pinned to the Docker daemon it started on. Recovery checks the worker's
  process identity and confirms container cleanup on that daemon before Retry.
- Refused inputs: Git LFS (any tracked LFS attribute), edits inside a submodule, replace refs.

## History and results

| Feature | Command | Notes |
| --- | --- | --- |
| Run index | `fluffle history` (`runs`) `[-n/--last N] [--wide] [--json]` | `--json` includes evidence. |
| Output | `fluffle logs ID` | The finished report, or the live log of a running review. |
| Stop | `fluffle stop ID` | Cancels a queued review or stops a started review. For grouped attempts, reports whether stop intent was recorded, whether Docker confirmed the stop, and the saved attempt status. Uses the attempt's saved Docker target. Unknown IDs point to `fluffle runs`. |
| Evidence | automatic | Per run: requested scope, observed base, provider review type, completion status. |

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

## Dashboard

`fluffle dashboard` (`dash`) writes a static `dashboard.html`. `--serve [--open]` serves a live
page on `127.0.0.1` (port 8765 by default).

- First run: choose the repository root, create a CodeRabbit profile, copy the sign-in
  command, check sign-in, map a checkout.
- Start, stop, and rerun single reviews; create, add to, retry, and stop grouped requests.
- Live logs, inline reports (up to 5 MiB; larger reports link to the file), evidence,
  approximate queue position for waiting reviews, per-profile quota bars.
- Search and filter history; stable request and attempt links.
- Security: loopback only, `Host` check, `X-Fluffle` header on actions, CSP with per-page
  nonce, report text inserted as text. No per-user authentication (see Known issues).

Details: [dashboard guide](DASHBOARD.md).

## Exit codes

`review`, batch jobs, and grouped request attempts use the same terminal codes. Batch and
request execution return 130 if any attempt was interrupted. Otherwise they return the highest
failure code or 0 if all attempts succeeded. Request control commands have their own results. Run history
and runner evidence keep the underlying result for each attempt.

| Code | Meaning |
|---|---|
| 0 | Completed, skipped, or dry run where supported. |
| 1 | Review execution failure, including Docker, image build, or daemon failure. |
| 2 | Usage or settings error. |
| 64 | Runner input is invalid. |
| 75 | The runner refused a local slot. With `--wait`, the host waits again and returns the final outcome. The local target is advisory by default. |
| 76 | CodeRabbit refused under its plan limit and Fluffle refunded the local slot. |
| 77 | HEAD moved after Fluffle pinned it. |
| 78 | The profile is not signed in. |
| 130 | Interrupted. |

## Known issues

Tracked in the [roadmap](../ROADMAP.md). Until fixed:

- Dashboard **Run again** and **Start** review the whole repository with default options; the
  original `--base`, `--dir`, and `--agent` are not reused.
- The live dashboard does not authenticate local users. Use it only on a machine where you
  are the only user.
- A damaged `request.json` makes `request list` and the dashboard fail.
- A `profiles.conf` in the current directory is used automatically.
- In `batch`, a job for a free profile can wait behind a job for a full profile.
- `fluffle logs` does not show a retained log when no report exists; the dashboard does.
- Root-relative paths work for `request start` and `add` but not for `review` and `batch`
  run from outside the root. Use absolute paths.
- Review containers have no CPU, memory, or process limits.
- Nothing prunes old reports, launch logs, saved inputs, or create-fence containers. Retained
  review logs are deleted after seven days.
