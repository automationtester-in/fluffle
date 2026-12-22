#!/bin/sh
# Prove that the pre-commit hook blocks a committed secret, and lets a clean commit through.
# Works in a throwaway repository, so this clone is never touched.
#
# The fake token is assembled at run time, so no secret-shaped string is stored in the repository.
set -eu
REPO_ROOT=$(git rev-parse --show-toplevel)
# Git hooks can export repository and index paths that would survive the cd below.
for name in $(git rev-parse --local-env-vars); do
  unset "$name"
done
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# The staged gate checks the Markdown in this working tree, so include its link targets, and runs the unit
# tests, which read the CI workflow.
mkdir -p "$WORK/r"
cp -R "$REPO_ROOT/.githooks" "$REPO_ROOT/.github" "$REPO_ROOT/scripts" "$REPO_ROOT/src" "$REPO_ROOT/tests" \
  "$REPO_ROOT/.gitleaks.toml" "$REPO_ROOT/pyproject.toml" "$REPO_ROOT/uv.lock" \
  "$REPO_ROOT"/*.md "$REPO_ROOT/config.example.toml" "$REPO_ROOT/docs" "$REPO_ROOT/tools" "$REPO_ROOT/LICENSE" "$WORK/r/"
cp "$REPO_ROOT/.gitignore" "$WORK/r/" 2>/dev/null || true
cd "$WORK/r"
git init -q .
git config core.hooksPath .githooks
git config commit.gpgsign false
git config user.name "hook test"
git config user.email "hook-test@example.invalid"

# 1. A clean file must be accepted.
echo "hello" > notes.txt
git add notes.txt
if ! git commit -q -m "clean change" >"$WORK/clean-commit.log" 2>&1; then
  cat "$WORK/clean-commit.log"
  echo "FAIL: a clean commit was refused"
  exit 1
fi
echo "ok: clean commit accepted"

# 2. A file that contains a GitHub-token-shaped string must be refused.
# Random-looking, because gitleaks ignores repetitive placeholder strings.
FAKE="ghp_$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 36)"
printf 'token = "%s"\n' "$FAKE" > leak.txt
git add leak.txt
if git commit -q -m "should be blocked" >/dev/null 2>&1; then
  echo "FAIL: a commit containing a secret was accepted"
  exit 1
fi
echo "ok: commit with a secret refused"

# 3. Nothing from step 2 may have reached the history.
if [ "$(git rev-list --count HEAD)" -ne 1 ]; then
  echo "FAIL: the blocked commit is in the history"
  exit 1
fi

# 4. Git stages differently for 'commit -a' and 'commit <path>' (a temporary index). The hook must
#    still see the secret, so both forms are tested as well.
git reset -q --hard HEAD
git checkout -q -- . 2>/dev/null || true
rm -f leak.txt
echo "clean" > tracked.txt
git add tracked.txt
git commit -q -m "tracked file" >/dev/null 2>&1 || true
if [ "$(git rev-list --count HEAD)" -ne 2 ]; then
  echo "FAIL: setup for the commit -a test did not produce a second commit"
  exit 1
fi
printf 'token = "%s"\n' "$FAKE" > tracked.txt
if git commit -q -a -m "commit -a with a secret" >/dev/null 2>&1; then
  echo "FAIL: 'commit -a' with a secret was accepted"
  exit 1
fi
echo "ok: 'commit -a' with a secret refused"

printf 'token = "%s"\n' "$FAKE" > tracked.txt
if git commit -q -m "commit path with a secret" -- tracked.txt >/dev/null 2>&1; then
  echo "FAIL: 'commit <path>' with a secret was accepted"
  exit 1
fi
echo "ok: 'commit <path>' with a secret refused"
if [ "$(git rev-list --count HEAD)" -ne 2 ]; then
  echo "FAIL: a blocked commit reached the history"
  exit 1
fi
echo "hook test passed"
