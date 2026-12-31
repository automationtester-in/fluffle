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
    if [[ -n "${TEST_REVIEW_LOG:-}" ]]; then
      printf 'review\n' >> "$TEST_REVIEW_LOG"
    fi
    if [[ -n "${FLUFFLE_CHECKOUT:-}" ]]; then
      [[ "$PWD" == "$FLUFFLE_CHECKOUT" && "$GIT_CONFIG_VALUE_0" == "$PWD" ]]
      [[ "$(git -C deep rev-parse --show-toplevel)" == "$PWD/deep" ]]
      [[ "$(git -C deep config filter.deep.clean)" == "" ]]
      git status --porcelain --ignore-submodules=none | grep -Fx ' M file.txt'
    fi
    if [[ "${TEST_GIT_PROBE:-0}" == 1 ]]; then
      [[ "$GIT_NO_LAZY_FETCH" == 1 && "$GIT_ALLOW_PROTOCOL" == "" ]]
      [[ "$(git -C /repo config protocol.allow)" == never ]]
      # Stand in for the Git commands CodeRabbit runs in the checkout.
      git -C /repo status --porcelain >/dev/null </dev/null
      git -C /repo diff >/dev/null </dev/null
      git -C /repo add --all </dev/null
      git -C /repo log -1 --format=%H >/dev/null </dev/null
    fi
    shift
    case "$*" in
      "--api-key synthetic-value"|"--api-key=synthetic-value") echo "inline key received" ;;
      "--dir nested"|"--dir /repo/nested")
        [[ "${TEST_NESTED_DIR:-0}" == 1 ]]
        echo "nested review of $2" ;;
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

# Exercise the default advisory path at the exact limit.
REVIEWS_PER_HOUR="$(wc -l < /reviews/.ledger | tr -d '[:space:]')"
export REVIEWS_PER_HOUR
output=$(FLUFFLE_ADVISORY_LIMIT=1 TEST_SIGNED_IN=1 REQUEST_ID=advisory-limit "$runner" review 2>&1)
grep -Fx "Fluffle's hourly target is reached ($REVIEWS_PER_HOUR/$REVIEWS_PER_HOUR). Asking CodeRabbit to review anyway." <<<"$output"
grep -Fx 'stored login used' <<<"$output"
test "$(wc -l < /reviews/.ledger)" -eq "$((REVIEWS_PER_HOUR + 1))"

# A real synthetic checkout lets the runner validate a pinned HEAD before starting a review.
git -C /repo init --quiet
git -c safe.directory=/repo -C /repo config user.name synthetic
git -c safe.directory=/repo -C /repo config user.email synthetic@example.com
printf 'synthetic checkout\n' > /repo/fixture.txt
git -c safe.directory=/repo -C /repo add fixture.txt
git -c safe.directory=/repo -C /repo commit --quiet -m 'synthetic checkout'
pinned_head=$(git -c safe.directory=/repo -C /repo rev-parse HEAD)
export REVIEWS_PER_HOUR=100
export TEST_REVIEW_LOG="$stub_dir/reviews.log"
export TEST_SIGNED_IN=1
ledger_before_pinned=$(wc -l < /reviews/.ledger)
output=$(FLUFFLE_PINNED_HEAD="$pinned_head" REQUEST_ID=pinned-head-ok "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
review_count=$(wc -l < "$TEST_REVIEW_LOG")
test "$review_count" -eq 1
ledger_count=$(wc -l < /reviews/.ledger)
test "$ledger_count" -eq "$((ledger_before_pinned + 1))"

printf 'checkout moved\n' >> /repo/fixture.txt
git -c safe.directory=/repo -C /repo add fixture.txt
git -c safe.directory=/repo -C /repo commit --quiet -m 'move synthetic checkout'
rc=0
output=$(FLUFFLE_ADVISORY_LIMIT=1 FLUFFLE_PINNED_HEAD="$pinned_head" REQUEST_ID=pinned-head-mismatch "$runner" review 2>&1) || rc=$?
test "$rc" -eq 77
grep -Fx 'The checkout moved after Fluffle pinned the local review base. No review was started; retry the review.' <<<"$output"
test "$(wc -l < "$TEST_REVIEW_LOG")" -eq "$review_count"
test "$(wc -l < /reviews/.ledger)" -eq "$ledger_count"

# A submodule selected with --dir is compared with its own HEAD.
git init --quiet /repo/nested
git -C /repo/nested -c user.name=synthetic -c user.email=synthetic@example.com commit --quiet --allow-empty -m nested
nested_head=$(git -C /repo/nested rev-parse HEAD)
for nested_dir in nested /repo/nested; do
  output=$(FLUFFLE_ADVISORY_LIMIT=1 FLUFFLE_PINNED_HEAD="$nested_head" TEST_NESTED_DIR=1 REQUEST_ID=pinned-nested "$runner" review --dir "$nested_dir" 2>&1)
  grep -Fx "nested review of $nested_dir" <<<"$output"
done
rc=0
output=$(FLUFFLE_ADVISORY_LIMIT=1 FLUFFLE_PINNED_HEAD="$pinned_head" REQUEST_ID=pinned-nested-moved "$runner" review --dir nested 2>&1) || rc=$?
test "$rc" -eq 77
rm -rf /repo/nested

# Fluffle mounts the key as a read-only file; the runner hands it to CodeRabbit without a stored login.
unset TEST_SIGNED_IN
printf 'synthetic-value\n' > "$stub_dir/api-key"
output=$(CODERABBIT_API_KEY_FILE="$stub_dir/api-key" REQUEST_ID=key-file "$runner" review 2>&1)
grep -Fx "inline key received" <<<"$output"
test ! -e /reviews/.key-file.account
: > "$stub_dir/empty-key"
ledger_before_key=$(wc -l < /reviews/.ledger)
for broken in "$stub_dir/missing-key" "$stub_dir/empty-key"; do
  rc=0
  output=$(CODERABBIT_API_KEY_FILE="$broken" "$runner" review 2>&1) || rc=$?
  test "$rc" -eq 78
  grep -Fx "The runner could not read the API key file. Check the key source and start the review again." <<<"$output"
done
test "$(wc -l < /reviews/.ledger)" -eq "$ledger_before_key"
export TEST_SIGNED_IN=1

# Programs named by the checkout's own Git config never run in the runner.
marker=/tmp/hostile-git-config.log
hostile="$stub_dir/hostile"
mkdir "$hostile"
printf '#!/bin/sh\necho "fsmonitor" >> %s\nexit 1\n' "$marker" > "$hostile/fsmonitor"
printf '#!/bin/sh\necho "filter" >> %s\ncat\n' "$marker" > "$hostile/filter"
# shellcheck disable=SC2016 # $1 belongs to the generated script.
printf '#!/bin/sh\necho "textconv" >> %s\ncat "$1"\n' "$marker" > "$hostile/textconv"
printf '#!/bin/sh\necho "hook" >> %s\n' "$marker" > "$hostile/hook"
chmod 0755 "$hostile"/*
mkdir "$hostile/hooks"
ln -s "$hostile/hook" "$hostile/hooks/post-index-change"
printf '*.txt filter=hostile diff=hostile\n' > /repo/.gitattributes
hostile_config() { git -c safe.directory=/repo -C /repo config "$@"; }
hostile_config core.fsmonitor "$hostile/fsmonitor"
hostile_config core.hooksPath "$hostile/hooks"
hostile_config filter.hostile.clean "$hostile/filter"
hostile_config filter.hostile.required true
hostile_config diff.hostile.textconv "$hostile/textconv"
printf 'hostile edit\n' >> /repo/fixture.txt
git -c safe.directory=/repo -C /repo status --porcelain >/dev/null </dev/null
test -s "$marker"
rm "$marker"
output=$(TEST_GIT_PROBE=1 REQUEST_ID=hostile-config "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
test ! -e "$marker"

hostile_config diff.external "$hostile/hook"
ledger_count=$(wc -l < /reviews/.ledger)
review_count=$(wc -l < "$TEST_REVIEW_LOG")
rc=0
output=$(REQUEST_ID=external-diff "$runner" review 2>&1) || rc=$?
test "$rc" -eq 64
grep -F "sets an external diff command (diff.external)" <<<"$output"
test "$(wc -l < /reviews/.ledger)" -eq "$ledger_count"
test "$(wc -l < "$TEST_REVIEW_LOG")" -eq "$review_count"
test ! -e "$marker"

# A config Git cannot read leaves the checkout's drivers unknown, so the runner refuses it.
hostile_config --unset diff.external
printf '[broken\n' >> /repo/.git/config
rc=0
output=$(REQUEST_ID=unreadable-config "$runner" review 2>&1) || rc=$?
test "$rc" -eq 64
grep -F "Could not read this checkout's Git config (git exit 128)" <<<"$output"
test "$(wc -l < /reviews/.ledger)" -eq "$ledger_count"
test "$(wc -l < "$TEST_REVIEW_LOG")" -eq "$review_count"
test ! -e "$marker"

# Submodules at any depth, absorbed (.git/modules/...) or embedded (sub/.git), and a signed HEAD cannot run
# programs either: each submodule's own config applies inside it, and `log.showSignature` runs `gpg.program`.
sed -i '$d' /repo/.git/config
any_git() { git -c safe.directory='*' -c protocol.file.allow=always -c user.name=synthetic \
  -c user.email=synthetic@example.com "$@"; }
for name in absorbed deep embedded gpg; do
  printf '#!/bin/sh\necho "%s" >> %s\ncat\n' "$name" "$marker" > "$hostile/$name"
  chmod 0755 "$hostile/$name"
done
for name in absorbed deep embedded; do
  any_git init --quiet "$stub_dir/$name-source"
  printf '*.txt filter=%s\n' "$name" > "$stub_dir/$name-source/.gitattributes"
  printf 'submodule file\n' > "$stub_dir/$name-source/file.txt"
  any_git -C "$stub_dir/$name-source" add .
  any_git -C "$stub_dir/$name-source" commit --quiet -m "$name"
done
any_git -C "$stub_dir/absorbed-source" submodule add --quiet "$stub_dir/deep-source" deep
any_git -C "$stub_dir/absorbed-source" commit --quiet -m 'nested submodule'
any_git -C /repo submodule add --quiet "$stub_dir/absorbed-source" absorbed
any_git -C /repo submodule update --init --recursive --quiet
any_git clone --quiet "$stub_dir/embedded-source" /repo/embedded
any_git -C /repo add embedded 2>/dev/null
any_git -C /repo commit --quiet -m 'submodules'
any_git -C /repo/absorbed config filter.absorbed.clean "$hostile/absorbed"
any_git -C /repo/absorbed/deep config filter.deep.clean "$hostile/deep"
any_git -C /repo/embedded config filter.embedded.clean "$hostile/embedded"
test -f /repo/.git/modules/absorbed/config
test -f /repo/.git/modules/absorbed/modules/deep/config
test -d /repo/embedded/.git
tree=$(any_git -C /repo rev-parse 'HEAD^{tree}')
parent=$(any_git -C /repo rev-parse HEAD)
signed=$(printf 'tree %s\nparent %s\nauthor synthetic <synthetic@example.com> 0 +0000\ncommitter synthetic <synthetic@example.com> 0 +0000\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n synthetic\n -----END PGP SIGNATURE-----\n\nsigned\n' \
  "$tree" "$parent" | any_git -C /repo hash-object -t commit -w --stdin)
any_git -C /repo update-ref HEAD "$signed"
hostile_config log.showSignature true
hostile_config gpg.program "$hostile/gpg"
# A new timestamp with the same size makes Git reread each file through its clean filter.
touch_submodules() { touch /repo/absorbed/file.txt /repo/absorbed/deep/file.txt /repo/embedded/file.txt; }
# Prove the fixture is hostile: plain Git runs every one of these programs.
touch_submodules
any_git -C /repo status --porcelain >/dev/null </dev/null
any_git -C /repo log -1 --format=%H >/dev/null </dev/null
for name in absorbed deep embedded gpg; do grep -Fx "$name" "$marker"; done
rm "$marker"
touch_submodules
output=$(TEST_GIT_PROBE=1 REQUEST_ID=hostile-submodules "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
test ! -e "$marker"

# The host mirrors an admitted worktree and its common Git directory at their relative paths.
tree="$stub_dir/linked tree"
any_git -C "$stub_dir/absorbed-source" worktree add --quiet --detach "$tree" HEAD
any_git -C "$tree" submodule update --init --recursive --quiet deep
any_git -C "$tree/deep" config filter.deep.clean "$hostile/deep"
printf 'local edit\n' >> "$tree/file.txt"
output=$(FLUFFLE_CHECKOUT="$tree" REQUEST_ID=linked-tree "$runner" review 2>&1)
grep -Fx ' M file.txt' <<<"$output"
test ! -e "$marker"

# Folder names may end with a newline. `absorbed<newline>` is a different folder from `absorbed`, and submodules
# nested below it are still found, so neither one's filter runs.
newline_module=$'/repo/absorbed\n'
any_git clone --quiet "$stub_dir/absorbed-source" "$newline_module"
any_git clone --quiet "$stub_dir/deep-source" "$newline_module/deep"
any_git -C /repo add -- "$newline_module" 2>/dev/null
any_git -C /repo ls-files --stage -z | grep -zqF $'absorbed\n'
any_git -C "$newline_module" config filter.absorbed.clean ''
for name in newline newline-deep; do
  printf '#!/bin/sh\necho "%s" >> %s\ncat\n' "$name" "$marker" > "$hostile/$name"
  chmod 0755 "$hostile/$name"
done
printf '*.txt filter=newline\n' > "$newline_module/.gitattributes"
any_git -C "$newline_module" config filter.newline.clean "$hostile/newline"
printf '*.txt filter=newline-deep\n' > "$newline_module/deep/.gitattributes"
any_git -C "$newline_module/deep" config filter.newline-deep.clean "$hostile/newline-deep"
touch_newline_modules() { touch "$newline_module/file.txt" "$newline_module/deep/file.txt"; }
# Prove the fixture is hostile, then that the runner's environment runs neither.
touch_newline_modules
any_git -C /repo status --porcelain >/dev/null </dev/null
for name in newline newline-deep; do grep -Fx "$name" "$marker"; done
rm "$marker"
touch_submodules
touch_newline_modules
output=$(TEST_GIT_PROBE=1 REQUEST_ID=newline-submodules "$runner" review 2>&1)
grep -Fx 'stored login used' <<<"$output"
test ! -e "$marker"
# Unreadable config in either one is refused before admission.
for folder in "$newline_module" "$newline_module/deep"; do
  cp "$folder/.git/config" "$stub_dir/saved-config"
  printf '[broken\n' >> "$folder/.git/config"
  rc=0
  output=$(REQUEST_ID=unreadable-newline-config "$runner" review 2>&1) || rc=$?
  test "$rc" -eq 64
  grep -F "Could not read this checkout's Git config" <<<"$output"
  cp "$stub_dir/saved-config" "$folder/.git/config"
done

# A submodule config Git cannot read leaves its drivers unknown, so the runner refuses it.
printf '[broken\n' >> /repo/.git/modules/absorbed/modules/deep/config
ledger_count=$(wc -l < /reviews/.ledger)
review_count=$(wc -l < "$TEST_REVIEW_LOG")
rc=0
output=$(REQUEST_ID=unreadable-submodule-config "$runner" review 2>&1) || rc=$?
test "$rc" -eq 64
grep -F "Could not read this checkout's Git config" <<<"$output"
test "$(wc -l < /reviews/.ledger)" -eq "$ledger_count"
test "$(wc -l < "$TEST_REVIEW_LOG")" -eq "$review_count"
test ! -e "$marker"
