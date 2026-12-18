# Local PR-Agent adapter

This opt-in image runs the upstream `pr-agent==0.51.0` CLI against a user-provided GGUF model
served by `llama-cpp-python==0.3.16` in the same container. The base image is pinned by digest;
the two Python distribution versions are exact pins. No model is downloaded or included in the
image. Python dependency resolution happens at build time; rebuild from a reviewed dependency
lock and pinned wheel hashes if fully reproducible dependency resolution is required.

The adapter has one input contract: mount a plain unified diff at `/scan/change.diff`. It does not
mount or inspect a checkout, Git metadata, or credentials. Supply a trusted GGUF model read-only
at `/model/model.gguf`, or set `FLUFFLE_GGUF` to another path inside a read-only model mount.
Review the model's source, license, hash, and compatibility before use. The image does not provide
a default model.

## Build

Run this from the repository root, so the build context contains only this adapter:

```sh
docker build --pull -t fluffle-local-pr-agent:0.51.0 tools/local-pr-agent
```

The build needs network access to retrieve pinned package releases. Runtime does not. Run the
image with no network, a read-only root, a small writable `/tmp`, and only the diff and model
mounted read-only:

```sh
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=1g \
  --mount type=bind,src="$PWD/change.diff",dst=/scan/change.diff,readonly \
  --mount type=bind,src="/path/to/reviewed-model.gguf",dst=/model/model.gguf,readonly \
  --cap-drop ALL --security-opt no-new-privileges \
  --user 65532:65532 \
  fluffle-local-pr-agent:0.51.0
```

Use a fresh output capture for each invocation. Successful stdout is exactly one PR-Agent native
JSON object and must contain `coverage` and `usage`. Any missing diff, invalid GGUF path, failed
server/CLI, malformed JSON, or missing coverage/usage exits nonzero and emits no JSON verdict.
Diagnostics go to stderr. The review uses no checkout context. Network isolation is a property of
the `docker run --network none` invocation, so callers must preserve that setting.

The local HTTP endpoint binds to `127.0.0.1:8080` inside the container. The llama.cpp server is
stopped when the adapter exits. The local OpenAI-compatible key is a non-secret sentinel; no
provider credential is accepted or required. llama.cpp or PR-Agent may not work with every GGUF
architecture or model prompt format. No real model was downloaded or called as part of this pilot.

## Synthetic contract tests

These tests mock PR-Agent and the llama.cpp server and use only a synthetic diff and placeholder
model file:

```sh
python -m unittest discover -s tools/local-pr-agent -p 'test_*.py'
```

## Fluffle policy

For automatic use, build a private derived image in a separate empty directory
containing only the verified model and a Dockerfile with these instructions.

```dockerfile
FROM fluffle-local-pr-agent:0.51.0
COPY --chmod=0444 model.gguf /model/model.gguf
```

Keep this image private. Pin its local ID in [reviewers.toml](../../docs/SCANNERS.md)
after testing a synthetic diff. Allow enough memory for weights and context. Fluffle
does not mount additional host paths or contact hosted model endpoints.
