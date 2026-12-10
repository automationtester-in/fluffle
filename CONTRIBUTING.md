# Contributing to Fluffle

Install Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), gitleaks, and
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

The full gate checks branch coverage, formatting, lint, forbidden files, secrets, and the
container entrypoint. It requires 100% branch coverage. When changing hooks, also run
`sh scripts/test-hooks.sh`. It exercises the hooks in a temporary repository.

Use synthetic paths, account names, and repositories in code, tests, and issue reports.
Keep credentials, reports, personal information, and screenshots with live data out of Git.
Add a private, ignored `.pii-denylist` if you want to scan for local identifiers.

Tests use temporary directories and mock Docker, GitHub, and network services. If a change
affects platform behavior, state which systems you tested. Follow
[AGENTS.md](AGENTS.md) for repository conventions and update the relevant docs.

## Runner image changes

Keep the Dockerfile and entrypoint under `src/fluffle/image/`. Explain changes to mounts,
environment variables, and container capabilities in the pull request. A CodeRabbit CLI
upgrade should include the result of the runner image build and a version check.

## Security reports and releases

Follow [SECURITY.md](SECURITY.md) for private vulnerability reports and
[the release guide](docs/RELEASING.md) for distribution checks.
