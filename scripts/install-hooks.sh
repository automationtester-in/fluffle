#!/bin/sh
# Turn on the repository's git hooks (.githooks/) for this clone, and say what is missing.
#   pre-commit: staged-change gate (gitleaks on staged changes, PII scan, ruff, unit tests)
#   pre-push:   full gate (every scanner, full-history secret scan, unit tests, lint)
set -eu
cd "$(git rev-parse --show-toplevel)"
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit .githooks/pre-push

missing=0
for tool in uv gitleaks shellcheck; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "missing: $tool. Commits are blocked until it is installed (see CONTRIBUTING.md)."
    missing=1
  fi
done
echo "Git hooks enabled from .githooks/."
if [ "$missing" -eq 0 ]; then
  echo "All hook tools are installed."
fi
