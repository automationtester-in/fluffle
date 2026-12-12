#!/usr/bin/env bash
# Run inside a disposable runner image with empty /reviews and /auth-home mounts.
set -euo pipefail

stub_dir=$(mktemp -d)
trap 'rm -rf "$stub_dir"' EXIT
cat > "$stub_dir/coderabbit" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  --version) echo "0.9.7" ;;
  auth)
    [[ "$2" == status && "${TEST_SIGNED_IN:-0}" == 1 ]] || exit 1
    echo 'Account: alice@example.com' ;;
  usage)
    [[ "$2" == --agent && "$HOME" != /auth-home ]]
    test "$(cat "$HOME/profile-fixture")" = synthetic
    echo "profile usage requested" ;;
  api)
    [[ "$#" == 4 && "$2" == request && "$3" == "argument with spaces" && "$4" == "--help" ]]
    [[ "$HOME" != /auth-home && "$GIT_CONFIG_VALUE_0" == /repo ]]
    read -r payload
    [[ "$payload" == "input from stdin" ]]
    echo '{"type":"response","value":3}'
    echo "upstream error stream" >&2
    exit 23 ;;
  review)
    shift
    case "$*" in
      "--api-key synthetic-value"|"--api-key=synthetic-value") echo "inline key received" ;;
      "") [[ "${TEST_SIGNED_IN:-0}" == 1 ]] && echo "stored login used" ;;
      *) exit 64 ;;
    esac
    if [[ "${TEST_RATE_LIMIT:-0}" == 1 ]]; then
      echo '{"type":"error","errorType":"rate_limit"}'
      exit 1
    fi
    exit "${TEST_REVIEW_STATUS:-0}" ;;
  *) exit 64 ;;
esac
STUB
chmod 0700 "$stub_dir/coderabbit"
export PATH="$stub_dir:$PATH"
export REVIEWS_PER_HOUR=3

runner=/usr/local/bin/entrypoint.sh
printf 'synthetic\n' > /auth-home/profile-fixture
"$runner" usage --agent | grep -Fx "profile usage requested"
test ! -e /reviews/.ledger

rc=0
printf '%s\n' 'input from stdin' | "$runner" upstream api request "argument with spaces" --help >"$stub_dir/upstream.out" 2>"$stub_dir/upstream.err" || rc=$?
test "$rc" -eq 23
grep -Fx '{"type":"response","value":3}' "$stub_dir/upstream.out"
grep -Fx 'upstream error stream' "$stub_dir/upstream.err"
test ! -e /reviews/.ledger
rc=0
output=$("$runner" review 2>&1) || rc=$?
test "$rc" -eq 78
test ! -s /reviews/.ledger
if grep -q '^Admitted:' <<<"$output"; then
  echo "The runner reported admission before authentication." >&2
  exit 1
fi

"$runner" review --api-key synthetic-value | grep -Fx "inline key received"
"$runner" review --api-key=synthetic-value | grep -Fx "inline key received"
output=$(TEST_SIGNED_IN=1 REQUEST_ID=account-fixture "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
if grep -q 'alice@example.com' <<<"$output"; then
  echo "Account identity appeared in the streamed output." >&2
  exit 1
fi
grep -Fx 'Account: alice@example.com' /reviews/.account-fixture.account
test "$(wc -l < /reviews/.ledger)" -eq 3

export REVIEWS_PER_HOUR=6
rc=0
output=$(TEST_RATE_LIMIT=1 REQUEST_ID=provider-limit "$runner" review --api-key synthetic-value 2>&1) || rc=$?
test "$rc" -eq 76
test "$(wc -l < /reviews/.ledger)" -eq 3
grep -Fx "CodeRabbit's own review limit is reached. This attempt did not use a Fluffle slot." <<<"$output"

export REVIEWS_PER_HOUR=3
rc=0
"$runner" review --api-key synthetic-value >/dev/null 2>&1 || rc=$?
test "$rc" -eq 75

export REVIEWS_PER_HOUR=6
mkdir /reviews/directory-target.txt
rc=0
output=$(REQUEST_ID=directory-target "$runner" review --api-key synthetic-value 2>&1) || rc=$?
test "$rc" -eq 1
grep -Fx "Could not save the complete review report." <<<"$output"
test -z "$(ls -A /reviews/directory-target.txt)"

# Simulate a writer that consumes input, leaves a partial file and then fails.
cat > "$stub_dir/tee" <<'STUB'
#!/usr/bin/env bash
printf 'partial report\n' > "$1"
cat >/dev/null
exit 1
STUB
chmod 0700 "$stub_dir/tee"
for review_status in 0 42; do
  rc=0
  export REQUEST_ID="write-failure-$review_status"
  export TEST_REVIEW_STATUS="$review_status"
  output=$("$runner" review --api-key synthetic-value 2>&1) || rc=$?
  test "$rc" -eq "$((review_status == 0 ? 1 : review_status))"
  grep -Fx "Could not save the complete review report." <<<"$output"
  test ! -e "/reviews/$REQUEST_ID.txt"
  if compgen -G "/reviews/.$REQUEST_ID.*" >/dev/null; then
    echo "Temporary report was left behind." >&2
    exit 1
  fi
done

rm "$stub_dir/tee"
unset TEST_REVIEW_STATUS
mkdir /reviews/.unwritable-sidecar.account
output=$(FLUFFLE_ADVISORY_LIMIT=1 TEST_SIGNED_IN=1 REQUEST_ID=unwritable-sidecar "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
grep -Fx 'Could not save reviewer identity evidence.' <<<"$output"
test -f /reviews/unwritable-sidecar.txt
