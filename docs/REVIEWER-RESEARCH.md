# Reviewer research

The dedicated CLI guides cover the default reviewer and the selected pilot.
[CodeRabbit](CODERABBIT.md) · [PR-Agent](PR-AGENT.md)

## Which reviewers can run for free?

Plan terms checked on 18 December 2026. These are vendor terms. CodeRabbit is the primary reviewer. A free software license can still leave model and hosting costs.

| Reviewer | What the free option covers | Fit for a second review |
| --- | --- | --- |
| [PR-Agent](https://github.com/The-PR-Agent/pr-agent) | MIT-licensed CLI. Supply a model. A local model can avoid per-request API charges. | First pilot. Accepts a frozen diff without a GitHub App or a pushed branch. |
| [Greptile Starter](https://www.greptile.com/pricing) | One active developer and 50 credits per month. A credit is a billing unit, so this does not guarantee 50 reviews. | Try for committed changes if repository access is approved. |
| [Graphite Hobby](https://graphite.com/pricing) | Limited AI reviews for personal account repositories. | Check repository ownership before planning a hosted trial. |
| [Kodus](https://kodus.io/pricing/) | Free hosted or self-hosted plan with your own model key. Model usage can cost money. | Consider if a suitable model endpoint is already available. |
| [Qodo](https://www.qodo.ai/pricing/) | Qualified open-source projects can apply. The general trial lasts 14 days. | Check eligibility before relying on ongoing reviews. PR-Agent is a separate project. |
| [Vercel OpenReview](https://github.com/vercel-labs/openreview) | MIT-licensed software. Budget separately for deployment and inference. | Requires a GitHub App and hosted infrastructure. |
| [CodeRabbit](https://www.coderabbit.ai/pricing) | Limited local CLI reviews and a separate public-repository offering. | Existing provider. An extra profile still uses CodeRabbit. |

[cubic](https://www.cubic.dev/pricing) lists paid plans. For Codex, verify the signed-in
account's allowance and supported headless output before counting it as a free reviewer.
Do not install an app or send a private patch to a service without authorization.

## Integration criteria

| Candidate | Role | What would justify a dedicated integration guide |
| --- | --- | --- |
| cubic | Commercial fallback | A headless profile works in the runner, the terminal events consistently distinguish findings from failures, and its data handling is suitable. [CLI review](https://docs.cubic.dev/ide/cli-review) |
| Greptile | Committed-change benchmark | An authorized connected repo is available, and the benchmark demonstrates a useful workflow for Fluffle users. The CLI excludes uncommitted edits. [CLI](https://www.greptile.com/docs/code-review/greptile-cli) · [Evaluation guide](https://www.greptile.com/docs/code-review/evaluate-with-cli) |
| Graphite | Hosted PR review candidate | A GitHub App installation and repository enablement are available. Verify a supported way to collect results by PR revision and check whether Fluffle can explicitly trigger reviews. [AI review setup](https://graphite.com/docs/ai-reviews-setup) |
| Codex | Benchmark candidate | The installed version exposes a stable headless findings format and works under read-only review permissions. [CLI features](https://developers.openai.com/codex/cli/features) |
| Kodus | Watch | The CLI package license and the terms of a self-hosted deployment are verified. [CLI in the monorepo](https://github.com/kodustech/kodus-ai/tree/main/apps/cli) |
| Qodo | Revisit if the local CLI workflow changes | A released headless interface can review local changes without requiring a pushed base. [Reviewer skill](https://docs.qodo.ai/agentic-toolbox/agentic-toolbox-codebase-review-skill.md) |
| Vercel OpenReview | Revisit for hosted PR reviews | Fluffle has a concrete need for a GitHub App and webhook workflow. [Project](https://github.com/vercel-labs/openreview) |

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
- [RoboRev](https://www.roborev.io/) coordinates coding agents. Require a bounded
  read-only adapter without daemon credentials or repository tool execution first.
- [Aider](https://aider.chat/) supports editing and commands. Evaluate query-only
  mode on a frozen patch with a verified local endpoint and no workspace writes.
- Kodus requires deployment and model decisions. Vercel OpenReview requires app
  installation and a webhook service. Neither has repository access through Fluffle.
  Assess permissions, revocation, retention and costs before any hosted pilot.
