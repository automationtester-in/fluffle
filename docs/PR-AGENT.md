# PR-Agent CLI pilot

PR-Agent is the first candidate for a second Fluffle reviewer. The pilot targets the
MIT-licensed PyPI release `pr-agent==0.51.0`, which requires Python 3.12 or newer.
The pilot runs the upstream CLI in a separate image. Fluffle can run it as an
[experimental local check](#local-policy-adapter) alongside CodeRabbit. Selecting
PR-Agent as an independent provider for a saved request remains planned.
[Release notes](https://github.com/The-PR-Agent/pr-agent/releases/tag/v0.51.0) · [PyPI package](https://pypi.org/project/pr-agent/0.51.0/)

## Review input and execution

- Use plain-diff mode with a frozen unified diff, supplied by `--diff-file` or `--stdin`.
  Record its SHA-256, the original Git scope, and the base and head refs when applicable.
  The first pilot mounts only the patch and output directory. A separate comparison can
  give PR-Agent a read-only tree frozen at head. PR-Agent can read that tree to reconstruct
  context around the patch.
- Use a named model profile and pin the model, fallback settings, and findings cap for
  comparisons. The configured model endpoint receives review input. Plain-diff mode
  requires neither a hosted PR nor GitHub credentials. Track unexpected outbound traffic
  and validate the configured destination during the pilot.
- Capture raw stdout, stderr, JSON, and the exit code. Record the package and image version,
  model, execution time, and usage when reported. Keep credentials out of recorded arguments
  and output intended for sharing.
  [Plain-diff behavior](https://github.com/The-PR-Agent/pr-agent/blob/v0.51.0/docs/docs/usage-guide/plain_diff_mode.md) · [Tagged configuration](https://github.com/The-PR-Agent/pr-agent/blob/v0.51.0/pr_agent/settings/configuration.toml)

## Completion semantics

Request structured output with `--json-output` and use the v0.51.0
`config.propagate_command_errors` setting. The old `propagate_tool_errors` key is silently
ignored in this release. Look for a readable JSON result and inspect its `coverage` field for
omitted or clipped files. A missing or malformed result carries no clean-review verdict.
Preserve a partial result and its coverage details. Verify the actual output and exit status
for successful, empty, skipped, oversized, bad-credential, and model-error runs.
[Tagged CLI](https://github.com/The-PR-Agent/pr-agent/blob/v0.51.0/pr_agent/cli.py) · [Plain-diff output](https://github.com/The-PR-Agent/pr-agent/blob/v0.51.0/docs/docs/usage-guide/plain_diff_mode.md)

## Pilot status

A separate 0.51.0 image returned exit 2 for empty input and for a missing diff
file. A scrubbed patch with networking disabled and no model credentials
returned exit 1 and produced no JSON result. A second offline run used the real 0.51.0 CLI with a simulated OpenAI-compatible
server on container loopback. Docker networking was disabled. Only synthetic diffs were used.

| Model response or input | CLI result | Interpretation |
| --- | --- | --- |
| Valid review with no issues | Exit 0, empty findings and complete coverage | The CLI preserved the simulated clean result. |
| One supplied boundary error | Exit 0, one finding at line 3 of `quota.py` | The CLI preserved the supplied file and line. |
| Malformed text, HTTP 401, or HTTP 500 | Exit 1 and no JSON in each case | Treat each as a failed review. |
| Extra 5,000-line file with an 8,000-token cap | Exit 0, `big.py` in `coverage.files_not_reviewed` | Mark the review partial even when findings are empty. |

The server supplied 100 prompt and 20 completion tokens. The CLI reported 120 total.
These numbers test accounting only. The stub supplied the finding itself.

In separate live tests with synthetic patches, one model missed the standalone
boundary error twice and found it when the oversized file was included. Both
free models in a subsequent trial returned HTTP 429 before producing a report.
Those attempts provide no findings, coverage or usage data. Reliable detection,
prompt injection resistance, billing and comparison with CodeRabbit remain open.

To repeat the boundary case, change `return used < limit` to `return used <= limit`
in a function that must reject equality. Use `return limit > used` as the clean control.
Pin one model, set `config.fallback_models=[]`, `config.num_retries=0` and
`config.propagate_command_errors=true`, and use a fresh output path for each run.
Run `python -m pr_agent.cli --stdin --json-output result.json review` inside the
pilot image. Validate the exit status, findings list and coverage together. An absent,
malformed or stale file cannot establish that a review completed.

## Pilot decision

First use a handful of scrubbed changes with known expected findings and some clean controls.
Give CodeRabbit a frozen checkout of the same Git change and PR-Agent the frozen patch. Record
which context each provider received and whether CodeRabbit used its connected or free mode.
Compare completion, coverage, confirmed findings, false positives, runtime, and reported cost.

Move from pilot to planned support once the runner can identify completion and partial output
consistently, the response schema is usable, the model destination is verified, and the review
records can be compared with CodeRabbit's. Treat this small pilot as an integration check.
A quality ranking would require a broader benchmark.

If the pilot passes, expose PR-Agent through the shared review command with an explicit provider
and profile. A native `fluffle pr-agent` command can expose provider-specific options and output.
In the shared flow, attach each result to the request for the frozen change
and record which patch and context the provider received.
[Dashboard request view](DASHBOARD.md#review-requests)

## Local policy adapter

The [local adapter](../tools/local-pr-agent/README.md) accepts a plain diff and
uses a separately supplied GGUF model on container loopback. It is an experimental
supplement to CodeRabbit. It does not implement a separate grouped provider.
Fluffle checks each reported start line against the added lines of the supplied diff.
It rejects the whole report if any location falls outside the patch or the report
contains more than 100 issues. Tests simulate a patch that asks the reviewer to flag
a different file and verify that the host rejects such a response. Model quality, prompt injection
resistance and real token reporting need live verification with a trusted model.
No hosted fallback runs through this policy.
