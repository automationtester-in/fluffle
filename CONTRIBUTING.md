# Contributing to Fluffle

Install Git 2.31 or newer, [uv](https://docs.astral.sh/uv/getting-started/installation/), gitleaks, and
ShellCheck. Use gitleaks 8.30.1 to match CI. From the repository root:

```bash
uv sync --locked
uv run --locked fluffle --help
uv run --locked python -m unittest discover -s tests -t .
sh scripts/install-hooks.sh
```

The lockfile covers Python tooling and application dependencies. Use `uv add` for deliberate
dependency changes and include the updated `uv.lock` in the same pull request.

## Before opening a pull request

```bash
uv run --locked ruff format .
uv run --locked ruff check .
uv run --locked python scripts/check.py --mode full
```

The full gate runs the tests with 100% branch coverage, Ruff format and lint, the PII and
forbidden-file scan, gitleaks on the working tree and Git history, ShellCheck on the container
entrypoint, and Bandit. Both gate modes check relative links, image paths, and anchors in root
`*.md` and `docs/*.md`, including absolute links to this repository's `main` branch. README.md is
also the PyPI description, so it links to repository files with absolute GitHub URLs. The pre-commit hook uses staged mode. It scans staged files for PII and
secrets and runs tests, Ruff, and the Markdown check on the working tree. The entrypoint's behavior tests
(`tests/test-runner-auth.sh`) need Docker and run in the CI image job, not in the local gate. The
Git-history PII scan is a separate command: `uv run --locked python scripts/check_pii.py --history`.
Some dashboard tests run JavaScript with Node and skip when Node is missing; install Node to run
them. The test summary in the gate output shows the number of skipped tests; report skips as
checks that did not run (AGENTS.md rule 6). When changing hooks, also run
`sh scripts/test-hooks.sh`. It exercises the hooks in a temporary repository.

Use synthetic paths, account names, and repositories in code, tests, and issue reports.
Keep credentials, reports, personal information, and screenshots with live data out of Git.
Add a private, ignored `.pii-denylist` if you want to scan for local identifiers, or point
`FLUFFLE_PII_DENYLIST` at a list kept elsewhere. `FLUFFLE_PII_ALLOWED_EMAILS` (comma-separated)
lists addresses the owner approved for publication; keep them out of tracked files.

Tests use temporary directories and mock Docker, GitHub, and network services. If a change
affects platform behavior, state which systems you tested. Follow
[AGENTS.md](AGENTS.md) for repository conventions and update the relevant docs.

## Runner image changes

Keep the Dockerfile and entrypoint under `src/fluffle/image/`. Explain changes to mounts,
environment variables, and container capabilities in the pull request. A CodeRabbit CLI
upgrade should include the result of the runner image build and a version check.

## Roadmap

Work comes from [ROADMAP.md](ROADMAP.md), in order. A pull request that completes an item marks it
`[x]` and meets its acceptance checks. Do not add commit IDs or private evidence to the roadmap.

## Security reports and releases

Follow [SECURITY.md](SECURITY.md) for private vulnerability reports and
[the release guide](docs/RELEASING.md) for distribution checks.
