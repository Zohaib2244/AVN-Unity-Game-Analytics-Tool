# Sourced by release.sh / deploy.sh: `notify <title> <message> [priority] [tags]`.
#
# Sends a push alert to an ntfy topic. Off unless configured, and it never
# fails the caller (a broken alert must not break a release or a rollback).
#
# Settings, from the environment or this clone's git config (never committed):
#   NTFY_URL        or  git config avn.ntfyUrl        full topic URL, e.g. https://ntfy.example/releases
#   NTFY_TOKEN      or  NTFY_TOKEN_FILE / git config avn.ntfyTokenFile   access token (optional)
#   AVN_NOTIFY=0    turns it off for one run
# priority: min, low, default, high, urgent. tags: ntfy emoji tags, comma-separated.

_notify_git() { git -C "$(dirname "${BASH_SOURCE[0]}")" config --get "$1" 2>/dev/null || true; }

# True when alerts would be sent (lets callers skip work they only do for an alert).
notify_configured() {
  [ "${AVN_NOTIFY:-1}" != 0 ] && [ -n "${NTFY_URL:-$(_notify_git avn.ntfyUrl)}" ]
}

notify() {
  notify_configured || return 0
  local url=${NTFY_URL:-$(_notify_git avn.ntfyUrl)}
  command -v curl > /dev/null || return 0
  local token=${NTFY_TOKEN:-} file=${NTFY_TOKEN_FILE:-$(_notify_git avn.ntfyTokenFile)}
  file=${file/#\~/$HOME}
  if [ -z "$token" ] && [ -n "$file" ] && [ -r "$file" ]; then token=$(tr -d '[:space:]' < "$file"); fi
  # The token goes in through stdin (curl -K -) so it never shows up in `ps`.
  {
    [ -n "$token" ] && printf 'header = "Authorization: Bearer %s"\n' "$token"
    printf 'header = "Title: %s"\n' "${1//\"/}"
    printf 'header = "Priority: %s"\n' "${3:-default}"
    [ -n "${4:-}" ] && printf 'header = "Tags: %s"\n' "$4"
    :
  } | curl -fsS -m 5 -o /dev/null -K - --data-binary "$2" "$url" 2> /dev/null \
    || echo "(alert not sent: ntfy did not accept it)" >&2
  return 0
}
