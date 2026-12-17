#!/usr/bin/env bash
# Deploy a tagged release of AVN Analytics locally or on the configured SSH host.
#
#   scripts/deploy.sh             deploy the newest v* tag
#   scripts/deploy.sh v0.2.0      deploy a specific tag
#   scripts/deploy.sh --status    show what is deployed and what is available
#   scripts/deploy.sh --rollback  go back to the previous release
#   scripts/deploy.sh --release [patch|minor|major|vX.Y.Z]
#                                release main and deploy, with one confirmation
#
# Layout (see ~/docs, "avns_apps"):
#   $AVNS_APPS_ROOT/avn-analytics/src      read-only git checkout, only ever checked out at tags
#   $AVNS_APPS_ROOT/avn-analytics/config   .env and compose.override.yaml (never in git)
# This script is run from the dev clone but acts on the deploy checkout above.
set -euo pipefail
# Nothing here may wait on a pager: a host without `less` fails `git log` with "unable to execute
# pager" and the deploy stops before it changes anything. This script runs on the host too.
export GIT_PAGER=cat PAGER=cat

# --yes skips the confirmation (for scripted use); the T3 action stays interactive.
YES=0; args=()
for a in "$@"; do if [ "$a" = --yes ]; then YES=1; else args+=("$a"); fi; done
set -- ${args[@]+"${args[@]}"}

# Push alerts (scripts/notify.sh; off unless configured). The copy sent over SSH
# has no notify.sh next to it and runs with AVN_NOTIFY=0: alerts go from here.
if [ "${AVN_NOTIFY:-1}" != 0 ] && [ -f "$(dirname "$0")/notify.sh" ]; then
  . "$(dirname "$0")/notify.sh"
else
  notify() { :; }
  notify_configured() { return 1; }
fi

# The release gate and tag creation run in the dev checkout. Send only the deploy
# program and its arguments to the host, leaving its Compose config and data there.
AVN_DEPLOY_SSH=${AVN_DEPLOY_SSH-$(git -C "$(dirname "$0")" config --local --get avn.deploySSH || true)}
if [ -n "$AVN_DEPLOY_SSH" ]; then
  remote_deploy() {
    local command
    local -a tty=()
    if [ -t 0 ]; then tty=(-t); fi
    command=$(python3 - "$0" "${AVN_DEPLOY_REMOTE_ROOT:-/opt/docker/avns_apps}" "$@" <<'PYREMOTE'
import shlex
import sys
from pathlib import Path

script, root, *args = sys.argv[1:]
print(shlex.join(["env", "AVN_DEPLOY_SSH=", "AVN_NOTIFY=0", f"AVNS_APPS_ROOT={root}",
                  "bash", "-c", Path(script).read_text(), "deploy.sh", *args]))
PYREMOTE
    ) || return
    ssh "${tty[@]}" -o StrictHostKeyChecking=yes -- "$AVN_DEPLOY_SSH" "$command"
  }
  echo "Deployment host: $AVN_DEPLOY_SSH"
  if [ "${1:-}" = --release ]; then
    remote_deploy --preflight
    shift
    release_args=(--deploy)
    if [ "$YES" = 1 ]; then release_args+=(--yes); fi
    exec "$(dirname "$0")/release.sh" "${release_args[@]}" "$@"
  fi
  action=${1:-}
  if [ "$YES" = 1 ]; then set -- --yes "$@"; fi
  rc=0; remote_deploy "$@" || rc=$?
  case "$action" in --status|--preflight|-h|--help) exit "$rc" ;; esac
  # Exit codes from the host: 0 done, 3 failed and rolled back, 4 rollback failed.
  if notify_configured && { [ "$rc" = 0 ] || [ "$rc" = 3 ]; }; then
    now=$(remote_deploy --status 2> /dev/null < /dev/null | tr -d '\r' | awk '$1 == "deployed" {print $3}')
  fi
  case "$rc" in
    0) if [ "$action" = --rollback ]; then
         notify "AVN Analytics rolled back" "Rolled back on $AVN_DEPLOY_SSH; now running ${now:-?}." default rewind
       else
         notify "AVN Analytics ${now:-} deployed" "${now:-The new release} is live on $AVN_DEPLOY_SSH and healthy." default rocket
       fi ;;
    3) notify "AVN Analytics deploy failed" "The new release was unhealthy on $AVN_DEPLOY_SSH and was rolled back to ${now:-the previous one}. See deploy.log there." high warning ;;
    4) notify "AVN Analytics is DOWN" "A deploy failed on $AVN_DEPLOY_SSH and the rollback did not become healthy either. Check it now: docker compose -p avn-analytics logs" urgent rotating_light ;;
  esac
  exit "$rc"
fi

APP=avn-analytics
IMAGE=avn-analytics:local
ROLLBACK_IMAGE=avn-analytics:rollback
ROOT=${AVNS_APPS_ROOT:-/opt/docker/avns_apps}/$APP
SRC=$ROOT/src
CFG=$ROOT/config
LOG=$ROOT/deploy.log
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-150}

die() { echo "deploy: $*" >&2; exit 1; }
log() { printf '%s  %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }
dc() {
  docker compose -p "$APP" --project-directory "$SRC" \
    -f "$SRC/compose.yaml" -f "$CFG/compose.override.yaml" --env-file "$CFG/.env" "$@"
}
git_src() { git -C "$SRC" "$@"; }
confirm() { # confirm "question"
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "needs a terminal to confirm"
  read -r -p "$1 [y/N] " answer
  [ "$answer" = y ] || [ "$answer" = Y ] || die "cancelled, nothing changed"
}

preflight() {
  [ -d "$SRC/.git" ] || die "no checkout at $SRC (see the avns_apps setup notes)"
  [ -f "$CFG/.env" ] || die "missing $CFG/.env"
  [ -f "$CFG/compose.override.yaml" ] || die "missing $CFG/compose.override.yaml"
  [ -z "$(git_src status --porcelain)" ] || die "$SRC has local edits; the deploy checkout is never edited. Commit them in the dev clone."
  git_src fetch --quiet --tags --prune origin
}

deployed_tag() { cat "$ROOT/.deployed" 2>/dev/null || echo "(none)"; }
latest_tag()   { git_src tag -l 'v*' --sort=-v:refname | head -1; }

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) ids id state bad
  echo "waiting for containers to be healthy (up to ${HEALTH_TIMEOUT}s)..."
  while [ "$SECONDS" -lt "$deadline" ]; do
    ids=$(dc ps -q)
    [ -n "$ids" ] || { sleep 3; continue; }
    bad=0
    for id in $ids; do
      state=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id")
      case "$state" in
        healthy|running) ;;
        unhealthy|exited|dead) return 1 ;;
        *) bad=1 ;;
      esac
    done
    [ "$bad" -eq 0 ] && return 0
    sleep 3
  done
  return 1
}

roll_back_to() { # roll_back_to <tag>
  local tag=$1
  echo "rolling back to $tag"
  git_src checkout --quiet --detach "$tag"
  if docker image inspect "$ROLLBACK_IMAGE" > /dev/null 2>&1; then
    docker tag "$ROLLBACK_IMAGE" "$IMAGE"
    dc up -d --no-build --force-recreate --remove-orphans
  else
    dc build && dc up -d --force-recreate --remove-orphans
  fi
  if wait_healthy; then
    echo "$tag" > "$ROOT/.deployed"; log "ROLLED BACK to $tag"; echo "rolled back to $tag, healthy"
  else
    log "ROLLBACK to $tag FAILED"
    notify "AVN Analytics is DOWN" "The rollback to $tag did not become healthy. Check it now: docker compose -p $APP logs" urgent rotating_light
    echo "deploy: rollback to $tag did not become healthy, check: docker compose -p $APP logs" >&2
    exit 4
  fi
}

ship() { # ship <tag>
  local target=$1 current prev_for_rollback
  current=$(deployed_tag)
  git_src rev-parse -q --verify "refs/tags/$target" > /dev/null || die "no tag $target on origin"
  echo "deployed now : $current"
  echo "deploying    : $target"
  if [ "$current" != "(none)" ] && git_src rev-parse -q --verify "refs/tags/$current" > /dev/null; then
    echo; git_src log --oneline -30 "$current..$target"
    echo; git_src diff --stat "$current" "$target" | tail -15
    git_src diff --quiet "$current" "$target" -- compose.yaml Dockerfile || echo "NOTE: compose.yaml or Dockerfile changed in this release"
  fi
  echo
  confirm "Deploy $target to the live server now?"
  prev_for_rollback=$current
  if [ "$current" != "(none)" ]; then
    # A host first deployed by commit can have a human-readable marker.
    prev_for_rollback=$(git_src describe --exact-match --tags HEAD 2>/dev/null || git_src rev-parse HEAD)
  fi
  docker image inspect "$IMAGE" > /dev/null 2>&1 && docker tag "$IMAGE" "$ROLLBACK_IMAGE"
  log "DEPLOY $current -> $target"
  git_src checkout --quiet --detach "$target"
  dc build
  dc up -d --remove-orphans
  if wait_healthy; then
    echo "$prev_for_rollback" > "$ROOT/.previous"; echo "$target" > "$ROOT/.deployed"
    log "OK $target healthy"; echo "deployed $target, healthy"
    notify "AVN Analytics $target deployed" "$target is live and healthy (was $current)." default rocket
  else
    echo "!! $target did not become healthy; last log lines:" >&2
    dc logs --tail 20 >&2 || true
    log "FAILED $target, rolling back"
    if [ "$prev_for_rollback" = "(none)" ]; then
      notify "AVN Analytics deploy failed" "The first deploy ($target) was unhealthy and there is nothing to roll back to." urgent rotating_light
      die "first deploy failed; nothing to roll back to"
    fi
    roll_back_to "$prev_for_rollback"
    notify "AVN Analytics deploy failed" "$target was unhealthy and was rolled back to $prev_for_rollback. See $LOG." high warning
    exit 3
  fi
}

case "${1:-}" in
  --release)
    preflight
    echo "deployed now : $(deployed_tag)"
    release_args=(--deploy)
    [ "$YES" = 1 ] && release_args+=(--yes)
    exec "$(dirname "$0")/release.sh" "${release_args[@]}" "${@:2}"
    ;;
  --preflight)
    preflight
    dc config --quiet
    docker info > /dev/null
    ;;
  --status)
    [ -d "$SRC/.git" ] || die "no checkout at $SRC"
    git_src fetch --quiet --tags --prune origin
    echo "deployed : $(deployed_tag)"
    echo "latest   : $(latest_tag)"
    echo "previous : $(cat "$ROOT/.previous" 2>/dev/null || echo '(none)')"
    latest=$(latest_tag)
    if [ -z "$latest" ]; then
      echo "no release tags"
    elif [ "$(deployed_tag)" = "$latest" ]; then
      echo "up to date"
    elif ! git_src merge-base --is-ancestor HEAD "$latest"; then
      echo "the newest tag does not include the deployed checkout; publish a new release"
    else
      echo "update available"
    fi
    ;;
  --rollback)
    preflight
    prev=$(cat "$ROOT/.previous" 2>/dev/null) || die "no previous release recorded"
    confirm "Roll back from $(deployed_tag) to $prev?"
    roll_back_to "$prev"
    notify "AVN Analytics rolled back" "Now running $prev." default rewind
    ;;
  -h|--help) sed -n '2,12p' "$0" ;;
  *)
    preflight
    target=${1:-$(latest_tag)}
    [ -n "$target" ] || die "no v* tags yet; run scripts/release.sh first"
    if [ "$#" = 0 ] && [ -f "$ROOT/.deployed" ] && ! git_src merge-base --is-ancestor HEAD "$target"; then
      die "$target does not include the deployed checkout; use --release, or name a tag explicitly"
    fi
    ship "$target"
    ;;
esac
