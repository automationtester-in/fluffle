# Offline pattern scanner pilot

Build from this directory so the context contains only the pinned scanner image and these
original rules:

```sh
docker build --tag fluffle-pattern-checks:local .
```

The image has no entrypoint and runs as UID/GID `65532`. Scanner runs should be offline, read-only,
and limited to explicitly mounted source trees. Use the bundled rules directly:

```sh
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
  --mount type=bind,src="$PWD",dst=/work,readonly \
  fluffle-pattern-checks:local opengrep scan --config /opt/fluffle/rules/opengrep /work
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
  --mount type=bind,src="$PWD",dst=/work,readonly \
  fluffle-pattern-checks:local semgrep scan --config /opt/fluffle/rules/semgrep /work
```

The pilot rule flags Python `subprocess` calls with `shell=True`. It is a narrow demonstration rule,
not a complete security policy; review findings and false positives before acting on them. No
registry packs or network lookups are needed at scan time.

Pins: OpenGrep 2.2.0 (release binary SHA-256 verified in the Docker build), Semgrep CE 1.190.0
(pinned PyPI package), and Python 3.13.2 slim Bookworm (base image digest pinned). The build selects a verified OpenGrep binary for amd64 or arm64.
