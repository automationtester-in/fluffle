# Reviewer research

The dedicated CLI guides cover the default reviewer and the selected pilot.
[CodeRabbit](CODERABBIT.md) · [PR-Agent](PR-AGENT.md)

## Which reviewers can run for free?

Plan terms checked on 18 December 2026 unless dated separately. These are vendor terms. CodeRabbit is the primary reviewer. A free software license can still leave model and hosting costs.

| Reviewer | What the free option covers | Fit for a second review |
| --- | --- | --- |
| [PR-Agent](https://github.com/The-PR-Agent/pr-agent) | MIT-licensed CLI. Supply a model. A local model can avoid per-request API charges. | First pilot. Accepts a frozen diff without a GitHub App or a pushed branch. |
| [Greptile Pro](https://www.greptile.com/pricing) | As of 29 December 2026, 100 initial credits, then $1 per credit. Review costs vary. | [Read existing GitHub reviews](FEATURES.md#reviews-posted-by-apps) without requesting another review. |
| [Graphite Hobby](https://graphite.com/pricing) | Limited AI reviews for personal account repositories. | Check repository ownership before planning a hosted trial. |
| [Kodus](https://kodus.io/pricing/) | Free hosted or self-hosted plan with your own model key. Model usage can cost money. | Consider if a suitable model endpoint is already available. |
| [Qodo](https://www.qodo.ai/pricing/) | Qualified open-source projects can apply. The general trial lasts 14 days. | Check eligibility before relying on ongoing reviews. PR-Agent is a separate project. |
| [Vercel OpenReview](https://github.com/vercel-labs/openreview) | MIT-licensed software. Budget separately for deployment and inference. | Requires a GitHub App and hosted infrastructure. |
| [CodeRabbit](https://www.coderabbit.ai/pricing) | Limited local CLI reviews and a separate public-repository offering. | Existing provider. An extra profile still uses CodeRabbit. |

[cubic](https://www.cubic.dev/pricing) lists paid plans. For Codex, verify the signed-in
account's allowance and supported headless output before counting it as a free reviewer.
Do not install an app or send a private patch to a service without authorization.

## Greptile

Checked on 29 December 2026. For a repository already enabled in Greptile, use the GitHub App.
Fluffle can read its posted reviews through `gh`, save them with a matching request and optionally
[ask for another review](FEATURES.md#request-a-greptile-review). No Greptile API key is needed.
A live read found an older Greptile review with two inline comments after the PR head changed.
This verifies revision tracking only. It says nothing about review quality or current app access.

[Self-hosting](https://www.greptile.com/docs/self-hosting/deployment-options) is an
[Enterprise option](https://www.greptile.com/pricing). It requires a license and registry credentials
from Greptile. The smallest published Docker Compose example uses a Linux host with four cores,
16 GB RAM and 100 GB storage for five to ten developers. Kubernetes is also supported. Budget for
reasoning, fast and embedding models. For GitHub, configure an app and a reachable webhook.
Check where the models run before assuming source stays on the host. For a local review without
that infrastructure, Fluffle already supports [PR-Agent](PR-AGENT.md) with local inference.

## Integration criteria

| Candidate | Role | What would justify a dedicated integration guide |
| --- | --- | --- |
| cubic | Commercial fallback | A headless profile works in the runner, the terminal events consistently distinguish findings from failures, and its data handling is suitable. [CLI review](https://docs.cubic.dev/ide/cli-review) |
| Greptile | Hosted PR reviews supported | Benchmark the separate CLI on a shared fixture before adding a runner. Its branch review excludes uncommitted edits. [CLI](https://www.greptile.com/docs/code-review/greptile-cli) · [Evaluation guide](https://www.greptile.com/docs/code-review/evaluate-with-cli) |
| Graphite | Hosted PR review candidate | After authorizing the GitHub App for the selected repository, sync it and enable AI reviews in Graphite. Graphite reviews new PRs automatically. Verify that `fluffle hosted REPO PR` can associate its results with the reviewed commit before adding provider support. The setup guide does not document a comment trigger. [AI review setup](https://graphite.com/docs/ai-reviews-setup) |
| Codex | Benchmark candidate | The installed version exposes a stable headless findings format and works under read-only review permissions. [CLI features](https://developers.openai.com/codex/cli/features) |
| Kodus | Candidate for a bounded local CLI experiment; not yet eligible for integration | Its current CLI docs describe local, staged, commit, and branch review, and `--prompt-only` output. The same CLI exposes interactive fixes (`--fix`) and can read repository instructions, so an adapter must disable fixes and treat checkout content as untrusted prompt input. The CLI repository reports no license and is archived; verify the actual package source/license and maintenance before pinning. Hosted Kodus pricing separates team license from BYOK model charges. [CLI README](https://github.com/kodustech/cli/tree/main/apps/cli) · [CLI repository metadata](https://api.github.com/repos/kodustech/cli) · [pricing](https://kodus.io/pricing/) |
| Qodo | Revisit if the local CLI workflow changes | A released headless interface can review local changes without requiring a pushed base. [Reviewer skill](https://docs.qodo.ai/agentic-toolbox/agentic-toolbox-codebase-review-skill.md) |
| Vercel OpenReview | Hosted PR workflow only; exclude from local Fluffle runner | Project is beta and built around Vercel deployment, GitHub App/webhooks, Anthropic API key, and PR permissions including contents, issues, and pull requests read/write. Its sandbox has full repository access and can run tooling, commit, and push fixes. This exceeds Fluffle's read-only review boundary and incurs deployment/inference costs; it is relevant only if Fluffle later intentionally adds a separately authorized hosted PR product. [README/setup and permissions](https://github.com/vercel-labs/openreview#setup) · [features](https://github.com/vercel-labs/openreview#features) |

The research describes fit and documented capabilities. Compare review quality on a shared
set of scrubbed changes before making claims about which tool finds more defects.

## Review every 15 days

Compare new releases and advisories against the [installed tools](SCANNERS.md).
Record provenance, license changes, maintenance, telemetry, privileges, model charges,
coverage, false positives and measured resources. Test clean, defective and malformed
synthetic inputs offline before recommending a pin change. Keep upgrade decisions
separate from database refreshes. Fluffle does not silently update local images.

- [reviewdog](https://github.com/reviewdog/reviewdog) can filter results to changed
  lines. It supplies no additional detector. Keep complete findings until diff
  filtering preserves evidence for omitted lines. Avoid write-capable reporters.
- [RoboRev](https://roborev.io/docs/) is a local daemon and agent workflow, not a simple
  one-shot read-only reviewer: its documented post-commit hook schedules reviews, `fix` and
  `refine` delegate changes to agents, and it supports configurable providers/review panels.
  Local operation avoids a vendor-hosted service, but provider/model charges still apply and
  its normal workflow is attached to a mutable checkout. Do not integrate until a pinned
  invocation is shown to accept only Fluffle's frozen input, run with no daemon socket or
  write tools, and return stable findings without installing hooks. [project README](https://github.com/roborev-dev/roborev#how-it-works)
- [Aider](https://aider.chat/docs/usage.html) is an editing assistant with model/provider
  configuration, git integration and shell-command support. Its `ask` mode offers a useful
  query-only experiment, but the CLI as a whole is not a read-only security boundary. The
  [local GGUF adapter](../tools/local-aider/README.md) uses a frozen patch, a
  read-only mount, isolated inference and validated finding locations. Live model
  quality and prompt injection resistance remain unverified. Local inference
  consumes CPU and RAM. [Modes](https://aider.chat/docs/usage/modes.html) ·
  [Model configuration](https://aider.chat/docs/llms.html)
