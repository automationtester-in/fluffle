# AGENTS.md

Instructions for coding agents (Claude, Codex, Cursor, and others) working in this repository.
Read this file before you change anything. `CLAUDE.md` points here; it adds nothing that
contradicts this file.

## What this project is

`fluffle` runs CodeRabbit CLI reviews of local git repositories.
Each review runs in a disposable Docker container. Each CodeRabbit account is a *profile*, and each
profile has an hourly target tracked in a ledger. A local dashboard shows live logs, reports,
and lets a person start, stop and re-run reviews. Onboarding reads the GitHub account from `gh`.

Only change the product name, package, or command when the owner explicitly asks. See `ROADMAP.md`.

## Where things are

| Path | What it holds |
|---|---|
| `src/fluffle/cli.py` | Command parsing, every `fluffle` command, the front page. |
| `src/fluffle/review.py` | One review: profile selection, quota check, container run, run index. |
| `src/fluffle/batch.py` | Parsing a jobs file and running jobs under per-profile limits. |
| `src/fluffle/docker.py` | Every Docker call. Nothing else runs `docker`. |
| `src/fluffle/state.py` | Files on disk: ledger, run index, live state, locks. |
| `src/fluffle/config.py` | `profiles.conf` parsing and validation. |
| `src/fluffle/onboard.py` | GitHub identity from `gh`, remote parsing, the `profiles.conf` write. |
| `src/fluffle/dashboard.py` | The dashboard server and the page (HTML, CSS and JavaScript in one template). |
| `src/fluffle/image/` | The runner image: `Dockerfile` and `entrypoint.sh`. Shipped inside the package. |
| `tests/` | Unit tests. `tests/support.py` builds a temporary workspace. |
| `scripts/check.py` | The quality and secret gate. Hooks and CI both call it. |
| `scripts/check_pii.py` | Personal-data and forbidden-file scanner. |
| `scripts/install-hooks.sh`, `scripts/test-hooks.sh` | Turn on the git hooks; prove the secret check refuses a commit. |
| `docs/ARCHITECTURE.md` | How the pieces fit. Read before a structural change. |
| `ROADMAP.md` | What is planned and what is open. |

Settings and state for a real user live **outside** the repository: `profiles.conf` (default
`~/.fluffle/profiles.conf`) and the private state folder (default `~/.fluffle/state`). Never commit either.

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
   marked `# pragma: no cover` must be Windows-only, with the reason in the comment.
6. **Keep the gate green.** Run `check.py --mode full` before you say a change is done. Do not skip a
   check and call it passing. Report any check that did not run.
7. **Commit freely; push only when asked.** Commit finished, gate-green work on a branch without
   asking. Never push unless asked. Never rewrite published history. Local, unpushed history may be
   squashed when asked.
8. **Stay inside the repository.** Temporary files go in a system temp directory that the code
   cleans up. Worktrees go under `~/code/worktrees/`, never under `/tmp`.
9. **Dashboard security.** Action endpoints require the `X-Fluffle` header and the loopback host
   check. Do not relax either. Report text is inserted with `textContent`, never as HTML.
10. **Documentation moves with code.** A change to a command, a setting, or the install steps also
    updates `README.md`, `CHANGELOG.md`, and the relevant doc. The skill for the runner is
    `~/.agents/skills/fluffle/SKILL.md`, outside this repository; mention it when you change a command.

## Conventions

- Python 3.11+. Use `rich` for terminal output, `argcomplete` for completions, and `tzdata` on Windows. Add no other runtime dependency
  without a written reason.
- `ruff format` and `ruff check` clean. Line length 120.
- Errors that a person can fix raise `ConfigError` with a sentence that says what to do next.
- New `fluffle` commands: declare options in `build_parser` so help and completion use the same definitions. Register commands
  that need profile state in `COMMANDS` and include common commands in `cmd_home`.
  Add tests in `tests/test_cli_commands.py`.
- Tests drive `main()` for command behaviour, and use the fixtures in `tests/support.py`.
  Patch `docker.*` and `onboard.*`; never start a real container or call `gh` in a test.
- Patching `os.kill` or `os.name` affects the whole process. Patch the module-level function the
  code calls instead (for example `cli.pid_alive`).
- Commit messages: a short summary line, a blank line, then a body with a bullet per change.

## Reporting

When you finish, say what you ran and what it showed. Name any check you could not run, and why.
Do not describe a change as tested unless a test ran it.
