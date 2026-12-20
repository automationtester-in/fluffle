# Local Aider review

This experimental, opt-in image uses Aider 0.86.2's Python ask mode with
llama-cpp-python 0.3.16. Supply a trusted, compatible instruction-tuned GGUF
after reviewing its origin, license, hash and memory requirements. The build
downloads software only. The base digest and both direct dependencies are
pinned. System packages and transitive dependencies resolve at build time.

## Try a synthetic patch

Build from the repository root. For a manual run, prepare a UTF-8 Git diff
in `change.diff` and substitute a verified local model path. Both files must
be readable by UID 65532. Use a small synthetic change first.

```sh
docker build -t fluffle-local-aider:0.86.2 tools/local-aider
docker run --rm --network none --read-only --user 65532:65532 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 128 \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --mount type=bind,src="$PWD/change.diff",dst=/scan/change.diff,readonly \
  --mount type=bind,src="/path/to/reviewed-model.gguf",dst=/model/model.gguf,readonly \
  fluffle-local-aider:0.86.2
```

For [Fluffle policy](../../docs/SCANNERS.md), create a private derived image
from an empty build directory containing the verified `model.gguf` and this Dockerfile.

```dockerfile
FROM fluffle-local-aider:0.86.2
COPY --chmod=0444 model.gguf /model/model.gguf
```

Build locally, pin the derived image ID in the policy and allow enough RAM
and time for CPU inference. Keep the model and image private. Fluffle supplies
only the diff mount. Preserve network isolation and never pass credentials.
The OpenAI-compatible client uses a fixed non-secret placeholder to reach
llama.cpp on container loopback.

## Scope and failures

`/opt/fluffle/review` passes the complete diff (up to 2 MiB) as one user
message to Aider's AskCoder. It calls Model.send_completion directly so the
adapter can check the finish reason without invoking Aider's command parser,
edit loop, Git, shell suggestions, URL fetching or tests. No checkout is needed.
The server enforces an 8192-token context with a requested reply limit of
1024 tokens. Large patches can exceed context well below the byte limit.

Success prints one JSON object such as
`{"findings":[{"path":"src/example.py","line":12}]}` or `{"findings":[]}`.
The adapter allows up to 100 locations. Missing inputs, server or client errors,
clipped replies, tool calls and malformed output fail without a verdict.
Model output can be inaccurate or influenced by instructions in the patch.
Inspect the reported lines yourself. No model quality claims are made.

Run the mocked tests without Docker or a model from the repository root.

```sh
python -m unittest discover -s tools/local-aider
```
