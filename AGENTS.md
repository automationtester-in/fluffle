# AGENTS.md

Instructions for coding agents (Claude, Codex, Cursor, and others) working in this repository.
Read this file before you change anything. `CLAUDE.md` points here; it adds nothing that
contradicts this file.

## What this project is

`fluffle` runs CodeRabbit CLI reviews of local git repositories.
Each review runs in a disposable Docker container. Each CodeRabbit account is a *profile*, and each
profile has a local hourly target tracked in a ledger (advisory unless `--wait` is set). A *grouped
request* saves one change (Git objects plus an optional patch) and sends it to several profiles under
one request ID, with one run ID per attempt. A local dashboard shows live logs, reports, and evidence,
and lets a person set up profiles, start, stop, retry, and re-run reviews. `fluffle setup` prepares
Git, Docker, and the runner image; `fluffle upstream` forwards allowlisted CodeRabbit commands.
Onboarding reads the GitHub account from `gh`. An optional private review policy
(`reviewers.toml`) adds advisory offline checks (Ruff, Bandit, ShellCheck, zizmor, Gitleaks,
OpenGrep, Semgrep CE, Trivy, OSV-Scanner) and experimental local PR-Agent and Aider reviewers,
each in its own isolated container. CodeRabbit stays the primary reviewer and sets the exit code.
`fluffle prune` and `fluffle archive` manage retention and private exports, and a remote Docker
worker pilot runs saved requests over SSH.

What exists today: [docs/FEATURES.md](docs/FEATURES.md). What to build next, in order:
[ROADMAP.md](ROADMAP.md).

Only change the product name, package, or command when the owner explicitly asks.

## Where things are

| Path | What it holds |
|---|---|
| `src/fluffle/cli.py` | Command parsing, every `fluffle` command, the front page. |
| `src/fluffle/review.py` | One review: profile selection, quota check, container run, run index. |
| `src/fluffle/batch.py` | Parsing a jobs file and running jobs under per-profile limits. |
| `src/fluffle/grouped.py` | Grouped requests: start, add, retry, stop, and recovery. Shared by CLI and dashboard. |
| `src/fluffle/request_store.py` | Saved inputs: Git pack capture and restore, patches, request and attempt records. |
| `src/fluffle/setup.py` | `fluffle setup`: Git and Docker checks, install and start commands, image build. |
| `src/fluffle/gitenv.py` | Environment for Git commands in checkouts Fluffle does not own. |
| `src/fluffle/docker.py` | Every runtime Docker call. No other module in `src/fluffle` runs `docker` (`setup.py` runs install and start commands; CI calls Docker directly). |
| `src/fluffle/state.py` | Files on disk: ledger, run index, live state, locks. |
| `src/fluffle/config.py` | `config.toml` parsing, validation and rendering; conversion from the old `profiles.conf`. |
| `src/fluffle/onboard.py` | GitHub identity from `gh`, remote parsing, settings writes and backups. |
| `src/fluffle/hosted.py` | `fluffle hosted` reads app reviews. Only `fluffle greptile --post` posts a review request on GitHub and may use credits. |
| `src/fluffle/policy.py` | The private review policy (`reviewers.toml`): which optional checks run, shared snapshots and diffs, result reuse, measurements. |
| `src/fluffle/scanners.py` | Fixed command lines and output parsers for each optional scanner. |
| `src/fluffle/admission.py` | Cross-process admission: waits for CPU and free memory before starting heavy work. |
| `src/fluffle/archive.py` | `fluffle archive`: checksummed (optionally `age`-encrypted) export, verify, show, restore. |
| `src/fluffle/retention.py` | `fluffle prune`: removes old artifacts, keeps history, marks expired saved inputs. |
| `src/fluffle/worker.py`, `worker_client.py`, `worker_ssh.py` | Remote Docker worker pilot: worker-side state, client submission, restricted SSH transport. |
| `src/fluffle/dashboard.py` | The dashboard server and the page (HTML, CSS and JavaScript in one template). |
| `src/fluffle/image/` | The runner image: `Dockerfile` and `entrypoint.sh`. Shipped inside the package. |
| `tools/` | Optional reviewer images (offline, pattern, dependency checks; local PR-Agent and Aider) and `smoke_checks.py`. |
| `tests/` | Unit tests. `tests/support.py` builds a temporary workspace. |
| `tests/test-runner-auth.sh` | Runner image behavior tests. Need Docker; run in the CI image job. |
| `.github/workflows/` | CI, Security, and the manual Publish workflow. |
| `scripts/check.py` | The quality and secret gate. Hooks and CI both call it. |
| `scripts/check_pii.py` | Personal-data and forbidden-file scanner. |
| `scripts/check_links.py` | Link and anchor check for `*.md` and `docs/*.md` (relative links and absolute links to this repository's `main`); the gate runs it. |
| `scripts/install-hooks.sh`, `scripts/test-hooks.sh` | Turn on the git hooks; prove the secret check refuses a commit. |
| `docs/ARCHITECTURE.md` | How the pieces fit. Read before a structural change. |
| `docs/FEATURES.md` | Every shipped command and feature, exit codes, and known issues. |
| `docs/USER-JOURNEYS.md` | What a user does and sees, shipped and planned. |
| `docs/DASHBOARD.md`, `docs/CODERABBIT.md` | Dashboard behavior; CodeRabbit command routing and evidence. |
| `docs/RELEASING.md` | Building, checking, and publishing a release. |
| `docs/SCANNERS.md`, `docs/ARCHIVE.md` | Review policy and optional reviewers; private archives. |
| `docs/PR-AGENT.md`, `docs/REVIEWER-RESEARCH.md`, `docs/REMOTE-EXECUTION.md` | Research and pilots for future work. |
| `ROADMAP.md` | The ordered plan. Work items in order; each has acceptance checks. |

Settings and state for a real user live **outside** the repository: `config.toml` (default
`~/.fluffle/config.toml`, with earlier versions in `~/.fluffle/backups/`) and the private state folder
(default `~/.fluffle/state`). Never commit either.

## Commands you will use

```bash
uv sync --locked
uv run --locked python -m unittest discover -s tests -t .
uv run --locked python scripts/check.py --mode staged
uv run --locked python scripts/check.py --mode full
sh scripts/install-hooks.sh
sh scripts/test-hooks.sh
```

The lockfile pins Python tooling and dependencies. Install gitleaks and ShellCheck separately.
See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and [the release guide](docs/RELEASING.md) for builds.

## Rules

1. **Never run `coderabbit review` on the host.** Every CodeRabbit review goes through the runner.
2. **Respect provider limits.** An explicit review can go to CodeRabbit above Fluffle's local hourly
   target. Report the provider's result on the selected profile. Never switch profiles automatically.
   Waiting for the local target is opt-in through `--wait`.
3. **No personal data in the repository.** Use placeholders in tests and docs: `alice-example`,
   `bob-example`, `example.com`, `/Users/you`. Mock GitHub and Docker. Never write a real
   account name, email, home path, token or IP into a tracked file or a commit message. The approved
   maintainer contact fields in package metadata and SECURITY.md are the sole exception. The PII scan
   checks the tree; you check your own diff too.
4. **No secrets, ever.** Tokens in tests are assembled at run time, so no secret-shaped string is
   stored. `gitleaks` is the check. Do not add gitleaks allowlist entries without a written reason.
5. **Coverage stays at 100 %** (branch coverage). New code needs tests in the same change. A line
   marked `# pragma: no cover` must be Windows-only, with the reason in the comment. Any other
   exclusion needs an explicit owner decision.
6. **Keep the gate green.** Run `check.py --mode full` before you say a change is done. Do not skip a
   check and call it passing. Report any check that did not run.
7. **Commit freely; push only when asked.** Commit finished, gate-green work on a branch without
   asking. Never push unless asked. Never rewrite published history. Local, unpushed history may be
   squashed when asked.
8. **Stay inside the repository.** Temporary files go in a system temp directory that the code
   cleans up. Use the owner's designated worktree and scratch folders. Never put a worktree under `/tmp`.
9. **Dashboard security.** Action endpoints require the `X-Fluffle` header and the loopback host
   check. Do not relax either. Report text is inserted with `textContent`, never as HTML.
10. **Documentation moves with code.** A change to a command, a setting, or the install steps also
    updates `README.md`, `CHANGELOG.md`, `docs/FEATURES.md`, and the relevant doc. Fixing a known
    issue removes it from `docs/FEATURES.md#known-issues`. Maintainers keep a separate runner skill
    outside this repository; contributors can ignore it.
11. **Follow the roadmap in order.** Take the first open item in `ROADMAP.md` unless the owner says
    otherwise. Meet every acceptance check, mark the item `[x]` in the same change, and do not add
    commit IDs or private evidence to the roadmap. Never tag or publish without the owner's approval.

## Conventions

- Python 3.11+. Use `rich` for terminal output, `argcomplete` for completions, and `tzdata` on Windows. Add no other runtime dependency
  without a written reason.
- `ruff format` and `ruff check` clean. Line length 120.
- Errors that a person can fix raise `ConfigError` with a sentence that says what to do next.
- New `fluffle` commands: declare options in `build_parser` so help and completion use the same definitions. Register commands
  that need profile state in `COMMANDS` and list common commands in `cmd_home`.
  Add tests in `tests/test_cli_commands.py`.
- Tests drive `main()` for command behaviour, and use the fixtures in `tests/support.py`.
  Patch `docker.*` and `onboard.*`; never start a real container or call `gh` in a test.
- Patching `os.kill` or `os.name` affects the whole process. Patch the module-level function the
  code calls instead (for example `cli.pid_alive`).
- Commit messages: a short summary line, a blank line, then a body with a bullet per change.

## Reporting

When you finish, say what you ran and what it showed. Name any check you could not run, and why.
Do not describe a change as tested unless a test ran it.
