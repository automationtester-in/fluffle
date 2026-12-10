# CLAUDE.md

Read `AGENTS.md` first. It is the source of truth for this repository: layout, commands, rules and
conventions. Everything below is only what is specific to Claude Code.

- Before you say a change is done, run `uv run --locked python scripts/check.py --mode full` and report the result.
- Before you finish a task, read `ROADMAP.md` and update the item you touched.
- When a task involves a CodeRabbit review, use the `fluffle` skill
  (`~/.agents/skills/fluffle/SKILL.md`). Do not run `coderabbit` directly.
- Commit finished, gate-green work on a branch without asking; push only when asked. Use the
  repository commit conventions in `AGENTS.md`.
- Follow the personal-data rules and public contact exception in `AGENTS.md`.
