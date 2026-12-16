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
for key in "${api_keys[@]}"; do
  login=$(GH_TOKEN="$key" gh api --hostname github.com user --jq .login)
  [[ -n $login ]] || { echo "Could not identify reviewer." >&2; exit 1; }
  logins+=("$login")
done

# GitHub returns reviews oldest first. Prefer our first marked review, then
# a configured account's pre-marker verdict for PRs already under audit.
history=$(GH_TOKEN="${api_keys[0]}" gh api --hostname github.com --paginate \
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
    export GH_TOKEN="${api_keys[i]}"
    break
  fi
done
if [[ -z ${GH_TOKEN:-} ]]; then
  echo "The original external-audit reviewer is unavailable. Restore that account's PAT." >&2
  exit 1
fi
