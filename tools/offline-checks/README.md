# Offline checks image

Build from this dedicated directory so the build context cannot include repository files:

```sh
docker build --pull --tag fluffle-checks:local tools/offline-checks
```

The image has no entrypoint. Run it with no network, a read-only repository mount, and a writable
temporary directory for any reports. It runs as UID/GID `65532`, with `HOME=/tmp`.

```sh
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --mount type=bind,src="$PWD",dst=/work,readonly \
  fluffle-checks:local ruff check --output-format json .
```

Pinned tools and useful JSON-capable invocations:

| Tool | Version | Command |
| --- | --- | --- |
| Ruff | 0.14.10 | `ruff check --output-format json .` |
| Bandit | 1.9.2 | `bandit -r src scripts -f json -o /tmp/bandit.json` |
| ShellCheck | Debian 0.9.0-1 | `shellcheck --format=json scripts/*.sh` |
| Gitleaks | 8.30.1 | `gitleaks dir --redact --report-format json --report-path /tmp/gitleaks.json .` |
| zizmor | 1.33.1 | `zizmor --format=json .github/workflows` |

Fluffle uses the [offline policy](../../docs/SCANNERS.md) to run checks on a
sanitized file snapshot, capture structured output and discard snippets. Gitleaks
examines current files only. Rebuild and smoke test before changing any image ID.
