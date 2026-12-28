#!/usr/bin/env bash
# Container entrypoint. Runs inside a disposable Linux container; never on the host.
# Commands: login | status | usage | upstream | review. Quota is enforced here under a flock, using the
# same ledger file the host reads for `fluffle list`.
set -euo pipefail
umask 077

# Repository config is untrusted: settings in the mounted checkout's .git/config (and the files it includes), and in
# every populated submodule's Git dir, can name programs that Git, or CodeRabbit through Git, would run.
# GIT_CONFIG_COUNT entries win over every config file, and Git passes them on to the Git processes it starts inside
# submodules, so pin the settings that start programs and disable the checkout's own filter and diff drivers.
git_config_count=0
add_git_config() {
  export "GIT_CONFIG_KEY_${git_config_count}=$1" "GIT_CONFIG_VALUE_${git_config_count}=$2"
  git_config_count=$((git_config_count + 1))
  export GIT_CONFIG_COUNT="$git_config_count"
}
refuse_unreadable_checkout() {
  echo "Could not read this checkout's Git config (git exit $1), so its filter and diff programs cannot be" \
    "disabled. Fix the repository's Git config, then retry." >&2
  exit 64
}
# Disable the filter and diff drivers that one repository's own config defines. Arguments select the repository.
disable_checkout_drivers() {
  local scope name driver listing entry status=0 index
  local -a entries
  listing=$(mktemp /tmp/git-config-scopes.XXXXXX)
  timeout 60 git "$@" config -z --show-scope --name-only --get-regexp '^(diff|filter)\.' > "$listing" 2>/dev/null ||
    status=$?
  # Exit status 1 means no matching settings. Anything else means the checkout's own drivers are unknown, so fail closed.
  entries=()
  while IFS= read -r -d '' entry; do entries+=("$entry"); done < "$listing"
  rm -f "$listing"
  if (( status != 0 && status != 1 )); then refuse_unreadable_checkout "$status"; fi
  for ((index = 0; index + 1 < ${#entries[@]}; index += 2)); do
    scope="${entries[index]}"
    name="${entries[index + 1]}"
    [[ "$scope" == local || "$scope" == worktree ]] || continue
    driver="${name#*.}"
    driver="${driver%.*}"
    case "$name" in
      diff.external | diff.*.command)
        echo "This checkout's Git config sets an external diff command ($name), which Fluffle does not run." \
          "Remove it from the repository's Git config, or start a saved request with \`fluffle request start\`." >&2
        exit 64 ;;
      diff.*.textconv) add_git_config "diff.${driver}.textconv" cat ;;
      filter.*.clean | filter.*.smudge | filter.*.process | filter.*.required)
        add_git_config "filter.${driver}.clean" ''
        add_git_config "filter.${driver}.smudge" ''
        add_git_config "filter.${driver}.process" ''
        add_git_config "filter.${driver}.required" false ;;
    esac
  done
}
# Print, NUL-separated, the working folders of the submodules Git would enter from one repository: gitlinks in its
# index whose .git resolves to a repository. Git runs there with GIT_DIR=.git. Arguments select the repository.
populated_submodules() {
  local top listing entry folder status=0
  # $(...) strips trailing newlines, which a folder name may end with. The "." keeps them; then drop it and Git's own.
  top=$(timeout 60 git "$@" rev-parse --show-toplevel 2>/dev/null && printf .) || refuse_unreadable_checkout "$?"
  top="${top%$'\n'.}"
  listing=$(mktemp /tmp/git-gitlinks.XXXXXX)
  timeout 60 git "$@" ls-files --stage -z --full-name -- :/ > "$listing" 2>/dev/null || status=$?
  if (( status != 0 )); then rm -f "$listing"; refuse_unreadable_checkout "$status"; fi
  while IFS= read -r -d '' entry; do
    [[ "$entry" == "160000 "* ]] || continue
    folder="$top/${entry#*$'\t'}"
    if git rev-parse --resolve-git-dir "$folder/.git" >/dev/null 2>&1; then printf '%s\0' "$folder"; fi
  done < "$listing"
  rm -f "$listing"
}
harden_git() {
  local folder key found entry known selected next=0
  # Plain indexed arrays only: the unit tests run this script with macOS's bash 3.2.
  local -a pending seen
  add_git_config safe.directory /repo
  add_git_config core.fsmonitor false
  add_git_config core.hooksPath /dev/null
  add_git_config core.pager cat
  add_git_config core.askPass ''
  add_git_config core.sshCommand ssh
  add_git_config credential.helper ''
  add_git_config gc.auto 0
  add_git_config core.multiPackIndex false
  add_git_config maintenance.auto false
  # Nothing here signs or checks signatures, so a signature in `git log` starts no program.
  add_git_config log.showSignature false
  add_git_config gpg.program false
  add_git_config gpg.ssh.program false
  add_git_config gpg.x509.program false
  add_git_config commit.gpgSign false
  add_git_config tag.gpgSign false
  add_git_config submodule.recurse false
  add_git_config protocol.allow never
  export GIT_TERMINAL_PROMPT=0 GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL=''
  # Without a /repo folder there is no checkout config to read.
  [[ -d /repo ]] || return 0
  disable_checkout_drivers -C /repo
  # An empty or non-Git /repo has no index, so no submodule to enter.
  [[ "$(git -C /repo rev-parse --is-inside-work-tree 2>/dev/null)" == true ]] || return 0
  # Each submodule's own config applies inside it, at any depth. Each folder is read once, so a loop stops.
  pending=("/repo")
  # The same holds for a separate checkout that --dir selects: the nearest folder with a .git, as on the host.
  selected=$(cd /repo && realpath "${checkout_dir:-.}" 2>/dev/null) || selected=/repo
  while [[ "$selected" == /repo/* ]]; do
    if [[ -e "$selected/.git" ]]; then
      add_git_config safe.directory "$selected"
      pending+=("$selected")
      break
    fi
    selected="${selected%/*}"
  done
  # The empty first entry keeps "${seen[@]}" defined under set -u on bash 3.2; no real path is empty.
  seen=("")
  while (( next < ${#pending[@]} )); do
    folder="${pending[next]}"
    next=$((next + 1))
    # Every queued folder is absolute (/repo or $top/...), so it cannot be read as an option; BSD and busybox
    # realpath do not all accept --.
    # The "." keeps trailing newlines, so `a` and `a<newline>` stay different folders.
    key=$(realpath "$folder" && printf .)
    # Compare whole paths, so a folder name containing a newline cannot mark another folder as read.
    for known in "${seen[@]}"; do [[ "$known" != "$key" ]] || continue 2; done
    seen+=("$key")
    if [[ "$folder" != /repo ]]; then disable_checkout_drivers -C "$folder" --git-dir=.git; fi
    found=$(mktemp /tmp/git-submodules.XXXXXX)
    if [[ "$folder" == /repo ]]; then populated_submodules -C /repo > "$found"
    else populated_submodules -C "$folder" --git-dir=.git > "$found"; fi
    while IFS= read -r -d '' entry; do pending+=("$entry"); done < "$found"
    rm -f "$found"
  done
}

command_name="${1:-review}"
if [[ "$command_name" == "login" ]]; then
  shift
  exec coderabbit auth login "$@"
elif [[ "$command_name" == "status" ]]; then
  shift
  exec coderabbit auth status "$@"
elif [[ "$command_name" == "usage" || "$command_name" == "upstream" ]]; then
  if [[ "$command_name" == "upstream" ]]; then shift; fi
  harden_git
  if [[ "${FLUFFLE_UPSTREAM_WRITABLE_HOME:-0}" != "1" ]]; then
    state_home=$(mktemp -d /tmp/coderabbit-upstream.XXXXXX)
    cp -a /auth-home/. "$state_home/"
    export HOME="$state_home"
  fi
  exec coderabbit "$@"
elif [[ "$command_name" != "review" ]]; then
  echo "Unknown container command: $command_name" >&2
  exit 64
fi
shift || true

# Help needs no review directory or quota, so answer it before touching /reviews.
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  exec coderabbit review --help
fi

# --dir can select a nested checkout, which has a HEAD and a Git config of its own.
checkout_dir=.
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  case "${args[i]}" in
    --dir) checkout_dir="${args[i+1]:-.}"; break ;;
    --dir=*) checkout_dir="${args[i]#--dir=}"; break ;;
  esac
done

# Before admission, so a refused checkout spends no slot.
harden_git

limit="${REVIEWS_PER_HOUR:-3}"
if ! [[ "$limit" =~ ^[1-9][0-9]*$ ]]; then
  echo "REVIEWS_PER_HOUR must be a positive integer." >&2
  exit 64
fi

ledger=/reviews/.ledger
mkdir -p /reviews
touch "$ledger"
chmod 600 "$ledger"

exec 9>/reviews/.ledger.lock
flock 9
now=$(date +%s)
awk -v cutoff="$((now - 3600))" '$1 > cutoff' "$ledger" > "$ledger.tmp"
mv "$ledger.tmp" "$ledger"
count=$(wc -l < "$ledger" | tr -d '[:space:]')

if (( count >= limit )); then
  oldest=$(awk 'NR == 1 { print $1; exit }' "$ledger")
  wait_s=$((oldest + 3600 - now + 5))
  if [[ "${WAIT_FOR_SLOT:-0}" == "1" ]]; then
    echo "Profile allowance used ($count/$limit). Waiting ${wait_s}s for the next slot."
    flock -u 9
    sleep "$wait_s"
    exec "$0" review "$@"
  fi
  if [[ "${FLUFFLE_ADVISORY_LIMIT:-0}" != "1" ]]; then
    echo "Profile allowance used ($count/$limit). Next slot in about $((wait_s / 60)) minutes. Set WAIT_FOR_SLOT=1 to wait." >&2
    exit 75
  fi
  echo "Fluffle's hourly target is reached ($count/$limit). Asking CodeRabbit to review anyway." >&2
fi

cd /repo
if [[ -n "${FLUFFLE_PINNED_HEAD:-}" ]]; then
  current_head=$(git -C "$checkout_dir" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null || true)
  if [[ "$current_head" != "$FLUFFLE_PINNED_HEAD" ]]; then
    echo "The checkout moved after Fluffle pinned the local review base. No review was started; retry the review." >&2
    exit 77
  fi
fi

# The CLI writes runtime state (logs, stats, review cache) under $HOME. The credential
# mount is read-only, so run from a writable copy in the container's tmpfs /tmp. The copy
# lives only for this container and is never written back.
state_home=/tmp/coderabbit-home
mkdir -p "$state_home"
export HOME="$state_home"

# CodeRabbit validates inline API keys itself. The status command checks only stored logins.
has_inline_key=false
for arg in "$@"; do
  case "$arg" in
    --) break ;;
    --api-key|--api-key=*) has_inline_key=true; break ;;
  esac
done
# Fluffle mounts a review API key as a read-only file, so the key is not in the container's
# environment, `docker inspect`, or the docker command line. Only its path is in the environment.
api_key_args=()
if [[ -n "${CODERABBIT_API_KEY_FILE:-}" ]]; then
  if ! api_key=$(cat -- "$CODERABBIT_API_KEY_FILE" 2>/dev/null) || [[ -z "$api_key" ]]; then
    echo "The runner could not read the API key file. Check the key source and start the review again." >&2
    exit 78
  fi
  api_key_args=(--api-key "$api_key")
  unset api_key
  has_inline_key=true
fi

if [[ "$has_inline_key" == false ]]; then
  cp -a /auth-home/. "$state_home/"
  if ! auth_status=$(coderabbit auth status 2>&1); then
    echo "This profile is not logged in. Run: fluffle login <profile>" >&2
    exit 78
  fi
  # Keep the verified identity in a private sidecar, outside the streamed review output.
  if [[ "${REQUEST_ID:-}" =~ ^[A-Za-z0-9_.-]+$ ]] &&
    account=$(printf '%s\n' "$auth_status" | grep -Eim1 '^[[:space:]]*Account[[:space:]]*:'); then
    if ! printf '%.512s\n' "$account" > "/reviews/.${REQUEST_ID}.account"; then
      echo "Could not save reviewer identity evidence." >&2
    fi
  fi
  unset auth_status
fi

stamp_id="${REQUEST_ID:-review}-$$-$RANDOM"
echo "$now $stamp_id" >> "$ledger"
# The host reads this marker after authentication checks and the ledger append.
echo "Admitted: $((count + 1))/$limit reviews this hour."
flock -u 9
timestamp=$(date +%Y%m%d-%H%M%S%N)
request_id="${REQUEST_ID:-${timestamp}-$$}"
output="/reviews/${request_id}.txt"
# Observe the checkout as close as possible to the CLI invocation.
checkout=$(git -C "$checkout_dir" symbolic-ref --quiet --short HEAD 2>/dev/null ||
  git -C "$checkout_dir" rev-parse --short HEAD 2>/dev/null || printf 'UNKNOWN')
version=$(coderabbit --version 2>/dev/null || true)
head=$(git -C "$checkout_dir" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null || true)
printf 'Review CLI version: %s\n' "$version"
printf 'Review head: %s\n' "$head"
printf 'Review checkout: %s\n' "$checkout"
temporary=$(mktemp "/reviews/.${request_id}.XXXXXX")
trap 'rm -f "$temporary"' EXIT
# Wait on a background pipeline so PID 1 can handle Docker's TERM and run the EXIT trap.
capture_review() {
  local statuses review_status
  set +e
  coderabbit review "$@" 2>&1 | tee "$temporary"
  statuses=("${PIPESTATUS[@]}")
  set -e
  review_status="${statuses[0]}"
  if (( statuses[1] != 0 )) || ! chmod 600 "$temporary" || ! mv -fT -- "$temporary" "$output"; then
    echo "Could not save the complete review report." >&2
    return "$((review_status == 0 ? 1 : review_status))"
  fi
  echo "Saved review to $output (exit $review_status)"
  return "$review_status"
}
trap 'exit 143' TERM
capture_review ${api_key_args[@]+"${api_key_args[@]}"} "$@" &
unset api_key_args
status=0
wait "$!" || status=$?
# CodeRabbit's own plan limit refused the review: it never ran, so give the slot back.
if (( status != 0 )) && [[ -f "$output" ]] && python3 - "$output" <<'PY'
import json
import sys

try:
    refused = False
    review_started = False
    with open(sys.argv[1], encoding="utf-8") as report:
        for line in report:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") in {"finding", "complete"}:
                review_started = True
            if event.get("type") == "error" and event.get("errorType") == "rate_limit" and not review_started:
                refused = True
                break
except OSError:
    refused = False
sys.exit(0 if refused else 1)
PY
then
  exec 9>/reviews/.ledger.lock
  flock 9
  awk -v stamp_id="$stamp_id" '!removed && $2 == stamp_id { removed = 1; next } { print }' "$ledger" > "$ledger.tmp"
  mv "$ledger.tmp" "$ledger"
  flock -u 9
  echo "CodeRabbit's own review limit is reached. This attempt did not use a Fluffle slot." >&2
  exit 76
fi
exit "$status"
