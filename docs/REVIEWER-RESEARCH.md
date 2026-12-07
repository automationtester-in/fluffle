# Reviewer research

The dedicated CLI guides cover the default reviewer and the selected pilot.
[CodeRabbit](CODERABBIT.md) · [PR-Agent](PR-AGENT.md)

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
