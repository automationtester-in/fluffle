# Roadmap

Fluffle runs CodeRabbit CLI reviews of local Git checkouts in disposable Docker containers,
with one named profile per CodeRabbit account. It can also send one saved change to
several profiles under a single request ID. What ships today is listed in
[Features](docs/FEATURES.md) and [User journeys](docs/USER-JOURNEYS.md).

## How to use this roadmap

- Work the items **in order**. An item starts only when every item above it in the same
  milestone is done, unless the item says it can run in parallel.
- An item is done only when every acceptance check (**AC**) under it passes, the full gate
  passes (`uv run --locked python scripts/check.py --mode full`), and the docs listed under
  **Docs** describe the new behavior. Mark it `[x]` in the same pull request, except steps 4
  and 5, which are recorded privately and ticked after the release.
- Do not record commit IDs, run IDs, or account names here. Keep release evidence (SHA,
  CI run links, live-acceptance notes) in the owner's private release record.
- A finding that is deferred instead of fixed needs a written owner decision in the same
  item, with the reason.
- **Owner approval is required before any tag or publication.** Nothing in this file
  authorizes a release by itself.

## Release scope (owner decision, 3 Dec 2026)

Fluffle 0.0.1 shipped on PyPI with grouped requests and the dashboard. The
steps below record the acceptance checks for that release. The changelog lists what
[0.0.2](CHANGELOG.md#002---2026-12-29) adds.

## Milestone 0.0.1: first release

### 1. Documentation matches the code

- [x] **1.1 Docs truth pass.** README, AGENTS, ARCHITECTURE, DASHBOARD, USER-JOURNEYS,
  FEATURES, RELEASING, SECURITY, CONTRIBUTING, CODERABBIT, PR-AGENT, and this roadmap describe
  current behavior. Known defects are listed in [Known issues](docs/FEATURES.md#known-issues)
  until fixed.
  AC: no doc calls shipped behavior "planned"; no doc cites a commit that is not in public
  history; every relative link and anchor resolves.
- [x] **1.2 Link check in the gate.** Add a check to `scripts/check.py` that fails on a broken
  relative link or anchor in `*.md` and `docs/*.md`.
  AC: a test feeds a broken link and a broken anchor and both fail the gate.
  Docs: CONTRIBUTING (gate contents).

### 2. Release-blocking fixes

One pull request each, gate green, docs updated in the same pull request. Order is by risk.

- [x] **2.1 Distinct profiles stay distinct on case-insensitive filesystems.** Today
  `TeamA` and `teama` are separate profiles in `profiles.conf` but share one credential and
  report directory on macOS and Windows default volumes.
  AC: config parsing, `fluffle add`, and dashboard profile creation reject a name that
  case-folds to an existing profile; an existing conflicting config fails `check-config`,
  `login`, `review`, and `request start` with a message naming both profiles; tests cover
  each entry point.
  Docs: README (profile names), `profiles.conf.example`.
- [x] **2.2 Private state from the first write.** The state root, request store, and
  `dashboard.html` snapshot must be created private (0700 directories, 0600 files on POSIX)
  even when the first action is `request start` or `fluffle dash`.
  AC: tests create state through each first-write path under a permissive umask and assert
  the modes; an existing permissive snapshot is replaced with a private one.
  Docs: ARCHITECTURE (security model), SECURITY.
- [x] **2.3 Reserve internal state names.** A profile named `evidence` (or any other name
  used under `data/`) must not share a directory with Fluffle's own records.
  AC: the reserved names are refused with a clear message, or evidence moves to a hidden
  namespace with migration of existing records; tests cover both a new and an existing state
  folder.
  Docs: ARCHITECTURE (files on disk), README (profile names).
- [x] **2.3a Frozen Git input integrity.** Preserve the source index timestamp when saving
  local edits and verify saved packs before using them.
  AC: a same-timestamp edit survives offline restore, a corrupt cache is rebuilt, and a pack
  that fails its recorded checksum cannot be restored.
- [x] **2.4 Local-edits requests do not need `--base`.** `request start --uncommitted`
  reviews against saved HEAD.
  AC: `fluffle request start . --uncommitted --profile a` succeeds and records base = head;
  the dashboard form hides or disables the base field for local edits; `--base` stays
  required for committed scope; existing records display the effective base; tests cover
  CLI, API, and page.
  Docs: README (saved change), DASHBOARD, USER-JOURNEYS.
- [x] **2.5 Grouped Stop reports what happened.** Separate "stop requested", "Docker
  confirmed the stop", and "stopped" in CLI output, API responses, and the page. Record the
  stop intent even when the current Docker context cannot be read. `fluffle stop RUN_ID` uses
  the attempt's saved Docker target for grouped attempts. Its not-found hint points to
  `fluffle runs`, not `fluffle status`.
  AC: tests for an unreadable context, a Docker stop that returns false, and a stop after a
  context switch.
  Docs: DASHBOARD, README (stop).
- [x] **2.6 One exit-code contract.** Use the same exit codes for `review`, `batch`, and
  `request`. Code 75 is a runner slot refusal that `--wait` retries before returning a
  final exit code. Code 76 is a provider plan refusal.
  AC: a table-driven test asserts each command's code for success, review failure, local
  target refusal (`--wait`), provider plan limit, HEAD moved, not signed in, bad input, and
  interrupted; the README and ARCHITECTURE tables are generated from or checked against the
  same table.
  Docs: README (exit codes, troubleshooting), ARCHITECTURE.
- [x] **2.7 Run again keeps the original scope.** The dashboard saves supported scope options
  with standalone run evidence and replays them from **Run again with same scope** on the current
  checkout and the original profile. Scope replay excludes credentials and arbitrary arguments.
  AC: a rerun replays the recorded scope arguments (never an API key); a test reruns a
  `--base X --dir Y --agent` review and asserts the same arguments; the button text says
  what it does.
  Docs: DASHBOARD, USER-JOURNEYS.
- [x] **2.8 Dashboard access on a shared machine.** The live dashboard checks `Host` and
  requires a per-launch token on every endpoint. POST requests also require the fixed
  `X-Fluffle` header, matching `Origin` and same-origin `Sec-Fetch-Site`.
  AC: requests without the token get 403 on `/api/*`, `/report/*`, and every POST; `--open`
  opens the printed tokenized URL through a private redirect file, keeping the token out of
  launcher arguments. Tests cover the launcher, every route, missing token, foreign Origin
  and cross-site Fetch Metadata.
  Docs: SECURITY, DASHBOARD, ARCHITECTURE, USER-JOURNEYS.
- [x] **2.9 One bad saved request does not break the list.** A truncated or wrong-shaped
  `request.json` currently makes `request list` and the dashboard data endpoint fail.
  AC: the bad record is skipped and named in a warning; other requests and their Stop
  controls stay available; tests cover invalid JSON and valid JSON with the wrong shape.
- [x] **2.10 Settings found in the current directory.** Fluffle loads `./profiles.conf`
  when present. A checkout you did not write can ship one and change `root`, `state`, and
  the Docker `context`. Decide: remove current-directory discovery, or require an opt-in and
  always print the settings path in use.
  AC: a test shows the new rule; `setup --check` and `doctor` print the effective settings
  path, and `setup --check` honors `--config` and `FLUFFLE_CONFIG`.
  Docs: README (where settings live), `profiles.conf.example`.
- [x] **2.11 Coverage rule holds.** Coverage includes POSIX permissions, command formatting,
  platform reporting, the CLI entry point and settings cleanup. Only Windows-specific paths
  retain coverage exclusions.
  AC: `grep -rn "pragma: no cover" src/` shows only lines that rule 5 allows.
- [x] **2.12 Runner tests cover the default path.** `tests/test-runner-auth.sh` never runs
  the default advisory limit (`FLUFFLE_ADVISORY_LIMIT=1`) or the pinned-HEAD check
  (exit 77).
  AC: the CI image job exercises both and fails if either behavior changes.
- [x] **2.13 Release hygiene from the pre-release review.** New profiles default to CodeRabbit's
  Free-plan CLI limit; the README states what leaves the machine and links CodeRabbit's terms;
  the package has no maintainer address that the owner does not control; local builds exclude
  settings, state and key files; the TruffleHog scanner image is pinned; publishing requires a
  tag on `main`.
  AC: a build from a tree with planted `.env`, `profiles.conf` and `state/` files ships none of
  them; `fluffle add --help` shows the new default.
  Docs: README, FEATURES, ARCHITECTURE, CHANGELOG, `profiles.conf.example`.
- [x] **2.14 Settings in TOML (owner decision, 22 Dec 2026).** Settings move from the line-based
  `profiles.conf` to `~/.fluffle/config.toml`, written in a fixed, sorted order. Every save keeps the
  previous version under a timestamped name in `backups/`; Fluffle never deletes backups.
  `fluffle setup` converts an existing `profiles.conf` and leaves it in place. `fluffle add` with a
  different `--profile` on a mapped checkout stops before any question.
  AC: unknown settings and wrong types are refused by name; old-format settings are refused with
  the conversion command; conversion keeps every profile, mapping and setting; a failed save leaves
  no backup; tests cover each path.
  Docs: README, CHANGELOG, FEATURES, ARCHITECTURE, SECURITY, DASHBOARD, USER-JOURNEYS,
  `config.example.toml`.
- [x] **2.15 Nothing in the current folder runs on the host.** Fluffle can be started inside the
  checkout under review. Its Python helpers imported modules from that folder first, and Windows
  looks there first for programs such as `git`.
  AC: a planted module does not run when a container is created; a test covers every place Fluffle
  starts Python; a Windows test shows a planted program is not run.
  Docs: SECURITY, CHANGELOG.

### 3. Publishing setup

- [x] **3.1 Package metadata.** Add `[project.urls]` to `pyproject.toml`; `uv lock --check`
  passes.
- [x] **3.2 Repository settings.** GitHub private vulnerability reporting is on (done); the `pypi`
  environment is protected; a PyPI Trusted Publisher is registered for `publish.yml`.
- [x] **3.3 CHANGELOG.** One `## 0.0.1 - YYYY-MM-DD` section, dated for the planned release day, replaces the pre-release
  sections, with no entry that contradicts current behavior.

### 4. Candidate checks on one exact commit

Steps 1 to 3 must be merged first, so the candidate commit already contains the final docs,
package metadata, and changelog. Any source change after step 4 starts, docs included, begins
again at 4.1. Record step 4 and 5 results in the owner's private release record, not in this file,
so recording them does not change the candidate. Tick them here in one commit after the release.

- [x] **4.1 Hosted CI and Security green on the candidate SHA.** Every CI job (gate, test
  matrix, package builds, both runner images) and every Security job.
- [x] **4.2 Installed-package checks.** `uv build`, `twine check --strict`; install the wheel
  and the sdist on macOS, Linux, and Windows; `fluffle --version` and `--help` work; the sdist
  contains `LICENSE` and `fluffle/image/*` and no state or settings; record checksums;
  `scripts/check_pii.py --history` is clean.
- [x] **4.3 Live two-profile acceptance (owner-run, real accounts).** Record privately with
  SHA, CodeRabbit CLI version, date, and outcome per step:
  1. `fluffle setup` passes on a clean user account.
  2. Create profiles A and B (`fluffle add REPO --profile A`, then a second profile in
     `config.toml` or the dashboard), sign each in with `fluffle login A` and
     `fluffle login B`, and confirm `fluffle status --show-account` shows two different
     CodeRabbit identities.
  3. In a second terminal, run `fluffle request start . --base main --profile A --profile B`
     (it waits until both attempts finish). It gives one request ID and two run IDs, both
     visible in the dashboard with provider and profile.
  4. While both attempts run, stop B's attempt from the first terminal with
     `fluffle request stop REQ RUN_B`. A's attempt completes, and its report is readable with
     `fluffle logs RUN_A` and in the dashboard.
  5. Switch branches, then `fluffle request retry REQ RUN_B`. The retry has a new run ID linked
     to the stopped attempt and reviews the saved input, not the new branch.
  6. If a third profile C is configured, `fluffle request add REQ --profile C` also reviews the
     saved input. Without one, record this step as not run; synthetic tests cover it.
  7. A request with `--uncommitted --include-untracked` restores the same patch checksum.
  8. Killing the worker mid-review leaves Retry blocked until cleanup is confirmed.
  The second profile may review on CodeRabbit's free allowance; its findings confirm
  Fluffle's mechanics only.

### 5. Release

- [x] **5.1 Owner approval recorded** for the exact SHA and version.
- [x] **5.2 Tag `v0.0.1` and dispatch Publish** with the tag.
- [x] **5.3 Post-install check.** `uv tool run --isolated --from fluffle==0.0.1 fluffle --version`
  works, `fluffle coderabbit-version` builds the bundled image, and PyPI shows the expected
  files and attestations.

## Milestone 0.1: reliability and everyday use

In order.

1. [x] **Batch fairness.** A job for a free profile must not wait behind a full profile.
   AC: with two workers and limit 1, jobs A1, A2, B1 start B1 while A1 runs; results stay in
   input order; cancellation test with eligible and blocked jobs.
2. [x] **Retention.** `fluffle prune [--older-than]` for reports, evidence, logs, launch logs,
   saved inputs, packs, `docker-targets/`, and create-fence containers, with defined history
   behavior once input is gone. AC: a test per artifact type; the dashboard shows "input
   expired"; Retry and Add are disabled for expired input. Verify an opted-in encrypted
   [archive](docs/ARCHIVE.md) before pruning saved inputs.
3. [x] **Pack integrity.** Completed under item 2.3a.
4. [x] **`fluffle logs` falls back to the retained log** when no report exists.
   AC: a cancelled run with only a log prints it.
5. [x] **Path lookup is the same everywhere.** `review`, `batch`, `request start`, `add`, and
   `upstream` resolve a root-relative path the same way. AC: one test per command.
6. [x] **Settings from the CLI.** `fluffle map REPO PROFILE`, `unmap`, `profile add`,
   `profile set-limit`, and `root set`, using the existing lock, backup, and rollback.
   `fluffle add --profile other` on a mapped repo offers to remap instead of failing.
7. [x] **Readable request output.** Tables for `request show` and `request list`, `--json` for
   the current output, help text for `--base` and `--profile`, and `request start --detach`.
8. [x] **Container resource limits.** Configurable `--memory`, `--cpus`, and `--pids-limit`
   with safe defaults. AC: the flags appear in the review command; docs explain sizing for
   Colima.
9. [x] **API key off the command line.** Accept the key from a file, stdin, or environment and
   deliver it to the container as a private file on a tmpfs or read-only mount that the
   entrypoint reads, not as a container environment variable (Docker keeps those in
   `docker inspect`).
   AC: a canary-key test finds the key nowhere in captured argv, `docker inspect` output, or the
   state folder. `login` and `upstream` refuse `--api-key`, whose value would reach `docker` argv.
   `review` and `batch` jobs refuse a typed `--api-key` too, and Linux hosts get a warning that
   CodeRabbit sees the key on its command line inside the container.
10. [x] **Git config from the reviewed checkout.** Decide and document the trust model: repo-local
    Git settings (for example `core.fsmonitor`) can run commands when Git runs on that
    checkout. Harden Fluffle's own host Git calls and the runner's Git environment.
    AC: a test checkout with a hostile `core.fsmonitor` runs nothing during review or capture.
    The model covers every populated submodule's config and signature programs; host and runner
    tests use hostile nested and embedded submodules and a signed HEAD.
11. [x] **Dashboard scale.** Paginate history and evidence instead of rereading everything every
    4 seconds. The server filters, sorts and pages finished standalone runs, 25 per page, and reads
    evidence and reports for that page and the open saved request, plus the newest run's evidence.
    Every refresh still reads the run index and the saved request records. AC: a refresh with a
    5,000-run fixture answers within one second.
    Docs: DASHBOARD, FEATURES, ARCHITECTURE.
12. [x] **Linux setup.** After installing Docker with apt or dnf, start the daemon and explain the
    `docker` group; do not suggest `podman machine start` on Linux.
13. [x] **One onboarding path.** README quick start, `fluffle setup`'s final hint, and the
    dashboard's first-run screen point to the same next step.
14. [x] **Non-GitHub remotes.** Only GitHub owners are matched to an account (documented in Features).
    For GitLab, Bitbucket and other hosts, `add` and the dashboard say where `origin` points and how
    to choose the profile.
15. [x] **Host load and stale-lock handling.** On macOS, CodeRabbit can die repeatedly after a
    stale lock, and concurrent reviews can exceed the machine's available resources. Diagnose
    the lock owner and admit reviews against configurable host resource thresholds. AC: when a
    configured threshold is unmet, a review waits with a message naming the limiting resource;
    it resumes when the threshold is met; an unrecognized lock is never removed automatically.
    Tests cover wait, resume, and stale-lock diagnosis without invoking CodeRabbit or Docker.

## Review automation and resource controls

Owner priority, in parallel with release hardening. Apply the same saved policy to every
local repository and incoming PR reviewed through Fluffle. Keep remote access opt-in.
See [configuration and limitations](docs/SCANNERS.md) and the
[research checklist](docs/REVIEWER-RESEARCH.md#review-every-15-days).
Clean and defective synthetic controls exercised all nine static adapters in Docker.
The [PR-Agent pilot](docs/PR-AGENT.md#pilot-status) covers simulated failures
and live synthetic comparisons. The optional local PR-Agent and Aider adapters
restrict findings to added lines. Tests simulate instructions in a patch and
reject locations outside it. Model quality still depends on the chosen model.
RoboRev, Kodus and Vercel OpenReview remain deferred for the reasons in the
research checklist.

- [x] **Review policy.** Configure once outside reviewed checkouts. Select checks by
  repository contents, run applicable checks automatically across CLI, batch, grouped
  and dashboard reviews, and report skipped, failed, partial and completed checks separately.
  Avoid duplicate work for identical saved inputs and show a compact summary.
- [x] **Isolated security and quality checks.** Integrate OpenGrep, Trivy, OSV-Scanner,
  zizmor, Semgrep CE, Bandit, Gitleaks, Ruff and ShellCheck. Evaluate reviewdog for
  changed-line filtering. Use pinned tools and trusted rules, read-only inputs, no
  repository scripts, no network or credentials for offline scans, bounded resources,
  and explicit database freshness. Verify each tool with clean and defective fixtures.
- [x] **Offline checks on macOS with Colima.** Use the Docker selected for reviews and keep the
  scan copy where that Docker can read it. AC: tests cover the socket choice, cleanup after a
  crash and leftover copies; eight scanners pass the synthetic controls on a Mac with Colima.
- [x] **Additional reviewers.** Integrate PR-Agent and assess RoboRev, Kodus, Vercel
  OpenReview and Aider under the same policy. Gate hosted access, model costs and
  fallback choices on explicit configuration. Keep credentials outside evidence and
  isolate each runner. Test failure, prompt injection, scope and permission boundaries.
- [x] **Adaptive scheduling.** Recheck CPU pressure and available RAM before starting
  another reviewer, even with high configured parallelism. Bound simultaneous work
  across processes, explain waits and resume when capacity returns. Test load changes.
- [x] **Measured usage.** At onboarding show resource settings and available measurements.
  After each review report elapsed time, CPU, memory, tokens and actual cost when known.
  Distinguish unknown measurements from zero. Preserve per-tool evidence without flooding users.
- [x] **Schedule reviewer research every 15 days.** Each review checks advisories, license, data
  handling, maintenance, resource use and quality on scrubbed fixtures. Recommend additions
  and upgrades with evidence before enabling them.
- [x] **Pre-run estimates.** Once enough comparable measurements exist, show likely
  duration, resource use and cost before dispatch, with sample size and uncertainty.

## Milestone 0.2: a second provider

Scrubbed reviewer pilots may run in parallel with 0.0.1 hardening. They do not change
the release scope. See [free options and limits](docs/REVIEWER-RESEARCH.md#which-reviewers-can-run-for-free).

1. [x] **PR-Agent pilot** ([plan](docs/PR-AGENT.md)). With an approved model endpoint and a
   scrubbed patch, verify a completed result, malformed or missing output, model and
   credential failures, clipped coverage, outbound destinations, and reported usage.
   Compare known-defect and clean cases against CodeRabbit on the same saved change.
   AC: a written pilot report with pass or fail per criterion.
   [Pilot results](docs/PR-AGENT.md#synthetic-comparison-december-2026) distinguish
   simulated failures from live model reviews and the same-change comparison.
2. [x] **Provider in requests.** Add an explicit provider and profile to attempts. One request
   can hold a CodeRabbit and a PR-Agent attempt; evidence shows the context each received,
   whether it completed, coverage, and reuse. CodeRabbit-only requests keep working.
3. [x] **Read hosted PR reviews.** `fluffle hosted` retrieves the reviews that apps posted on a GitHub
   pull request, each tied to its commit. AC: tests cover a review of the newest commit, of an older
   commit and of an unknown one, thread replies, several pages, and a pull request the account cannot
   read; nothing is started or posted.
   Docs: README, FEATURES.
4. [x] **Hosted PR reviewers: Greptile.** Read a real review from an authorized repository with
   `fluffle hosted`, save app reviews with a matching committed request, and support Greptile's
   documented comment trigger by explicit opt-in. [Usage and limits](docs/FEATURES.md#reviews-posted-by-apps).
   For each additional provider, first obtain owner authorization for the app and repository, prove
   the results and add a trigger only where documented.

## Later

- Evaluate Graphite and [other hosted reviewers](docs/REVIEWER-RESEARCH.md) per provider.
- [x] Opt-in [completion notifications](docs/DASHBOARD.md#completion-notifications) in the live dashboard.
- [x] [Per-repository defaults](README.md#repository-defaults) for scope, base branch, and request profiles.
- [x] Complete the [remote Docker worker pilot](docs/REMOTE-EXECUTION.md#live-result) with live two-profile
  acceptance and [evaluate k3s Jobs](docs/REMOTE-EXECUTION.md#k3s-jobs-evaluation).
- Before offering a k3s backend, prove durable artifacts and admission across Pod replacement.
- [x] Live reviews of local edits in a linked worktree preserve initialized submodules' relative Git paths inside the runner.
- Keep cubic as a commercial fallback; evaluate other providers after two-provider
  comparisons work.
