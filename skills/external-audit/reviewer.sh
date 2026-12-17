#!/usr/bin/env bash
# Sourced by both publication scripts.
: "${script_dir:?}" "${repo:?}" "${number:?}"
unset API_KEY
# Keep credentials and any dotenv output out of terminal logs.
# shellcheck source=/dev/null
if ! source "$script_dir/.env" >/dev/null 2>&1; then
  echo "Could not load .env beside the review scripts." >&2
  exit 1
fi
set +x +v
api_keys=()
remaining=${API_KEY:-}
while :; do
  key=${remaining%%,*}
  key=${key#"${key%%[![:space:]]*}"}
  key=${key%"${key##*[![:space:]]}"}
  if [[ -z $key ]]; then
    echo "API_KEY must contain one PAT or a comma-separated list without empty entries." >&2
    exit 1
  fi
  api_keys+=("$key")
  [[ $remaining == *,* ]] || break
  remaining=${remaining#*,}
done
export GH_HOST=github.com
unset GH_DEBUG
review_marker='<!-- external-audit:reviewer -->'

# Resolve accounts so rotating a PAT or reordering the list preserves identity.
logins=()
valid_keys=()
rejected=false
for key in "${api_keys[@]}"; do
  # Only a 401 identifies a rejected credential. Do not change reviewer
  # selection on a network error, permission failure or rate limit.
  if ! response=$(GH_TOKEN="$key" gh api --hostname github.com user --include --jq .login 2>/dev/null); then
    if [[ $response =~ ^HTTP/[^[:space:]]+[[:space:]]401[[:space:]] ]]; then
      rejected=true
      continue
    fi
    echo "GitHub reviewer lookup failed. Check connectivity, permissions and rate limits." >&2
    exit 1
  fi
  login=${response##*$'\n'}
  [[ -n $login && $login != null && $login != *[[:space:]]* ]] || { echo "Could not identify reviewer." >&2; exit 1; }
  logins+=("$login")
  valid_keys+=("$key")
done
if [[ ${#logins[@]} -eq 0 ]]; then
  echo "GitHub rejected all configured reviewer credentials (HTTP 401)." >&2
  exit 1
fi
if [[ $rejected == true ]]; then
  echo "GitHub rejected a reviewer credential (HTTP 401). Skipping invalid credentials." >&2
fi

# GitHub returns reviews oldest first. Prefer our first marked review, then
# a configured account's pre-marker verdict for PRs already under audit.
history=$(GH_TOKEN="${valid_keys[0]}" gh api --hostname github.com --paginate \
  "repos/$repo/pulls/$number/reviews?per_page=100" \
  --jq ".[] | select(.state == \"APPROVED\" or .state == \"CHANGES_REQUESTED\" or .state == \"DISMISSED\")
    | [.user.login, ((.body // \"\") | endswith(\"$review_marker\"))] | @tsv")
reviewer=''
while IFS=$'\t' read -r login marked; do
  if [[ $marked == true ]]; then
    reviewer=$login
    break
  fi
  if [[ -z $reviewer && -n $login ]]; then
    # An unidentified token could belong to the first legacy reviewer.
    # Pin that login unless a later marker identifies the original account.
    if [[ $rejected == true ]]; then
      reviewer=$login
      continue
    fi
    for candidate in "${logins[@]}"; do
      if [[ $candidate == "$login" ]]; then
        reviewer=$login
        break
      fi
    done
  fi
done <<< "$history"

# Stable first choice even for simultaneous runs on different machines.
if [[ -z $reviewer ]]; then
  checksum=$(printf '%s/%s' "$repo" "$number" | LC_ALL=C tr '[:upper:]' '[:lower:]' | cksum)
  sorted=$(printf '%s\n' "${logins[@]}" | LC_ALL=C sort)
  reviewer=$(sed -n "$(( ${checksum%% *} % ${#logins[@]} + 1 ))p" <<< "$sorted")
fi
unset GH_TOKEN
for i in "${!logins[@]}"; do
  if [[ ${logins[i]} == "$reviewer" ]]; then
    export GH_TOKEN="${valid_keys[i]}"
    break
  fi
done
if [[ -z ${GH_TOKEN:-} ]]; then
  echo "The original external-audit reviewer is unavailable. Restore that account's PAT." >&2
  exit 1
fi
