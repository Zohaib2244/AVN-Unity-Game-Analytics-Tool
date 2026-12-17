#!/usr/bin/env bash
# Cut a release: run the gate, tag main, push main + tag to GitHub, make the
# GitHub release page (scripts/release-page.sh) and send an alert (scripts/notify.sh).
#
#   scripts/release.sh            next patch version (v0.1.0 if there are no tags yet)
#   scripts/release.sh minor      next minor;  `major` likewise
#   scripts/release.sh v1.2.3     an explicit version
#   scripts/release.sh --deploy  release and deploy with one confirmation
#
# Run it on main, or on a feature branch that is ahead of main: main is then fast-forwarded to the
# branch (in whichever checkout has main) just before the tag, so no `git switch main` is needed.
#
# Release only by default. The T3 Deploy action uses scripts/deploy.sh --release.
set -euo pipefail
cd "$(dirname "$0")/.."

die() { echo "release: $*" >&2; exit 1; }

DEPLOY=0; YES=0; args=()
for a in "$@"; do
  case "$a" in
    --deploy) DEPLOY=1 ;;
    --yes) YES=1 ;;
    *) args+=("$a") ;;
  esac
done
set -- ${args[@]+"${args[@]}"}

branch=$(git branch --show-current)
main_tree=""   # the checkout that has main, when it is not this one
[ -z "$(git status --porcelain)" ] || die "working tree is not clean; commit or stash first"
git fetch --quiet --tags origin
if [ "$branch" != main ]; then
  # A feature branch can be released when main is only a fast-forward behind it. Git refuses
  # `git switch main` while another worktree has main checked out, so main is moved forward
  # where it lives, after the gate and the confirmation. Nothing else about main changes.
  [ -n "$branch" ] || die "releases are cut from main or a branch that is ahead of it (HEAD is detached)"
  git rev-parse -q --verify refs/heads/main > /dev/null || die "there is no local main branch"
  git merge-base --is-ancestor main HEAD \
    || die "$branch is not ahead of main; merge main into it first (releases only fast-forward main)"
  main_tree=$(git worktree list --porcelain | awk '/^worktree /{p=substr($0,10)} $0=="branch refs/heads/main"{print p; exit}')
  if [ -n "$main_tree" ]; then
    [ -z "$(git -C "$main_tree" status --porcelain)" ] \
      || die "main is checked out in $main_tree and that checkout is not clean; commit or stash there first"
  fi
fi
[ -z "$(git rev-list HEAD..origin/main)" ] || die "origin/main has commits you don't have; pull first"

last=$(git tag -l 'v*' --sort=-v:refname | head -1)
if [ -n "$last" ] && [ "$(git rev-parse HEAD)" = "$(git rev-list -n1 "$last")" ]; then
  echo "release: HEAD is already $last, nothing new to tag"
  if [ "$DEPLOY" = 1 ]; then
    deploy_args=()
    [ "$YES" = 1 ] && deploy_args+=(--yes)
    exec scripts/deploy.sh "${deploy_args[@]}" "$last"
  fi
  exit 0
fi

scripts/check.sh

last=$(git tag -l 'v*' --sort=-v:refname | head -1)
bump=${1:-patch}
case "$bump" in
  v[0-9]*) next=$bump ;;
  patch|minor|major)
    if [ -z "$last" ]; then next=v0.1.0; else
      IFS=. read -r ma mi pa <<< "${last#v}"
      case "$bump" in
        major) next="v$((ma + 1)).0.0" ;;
        minor) next="v$ma.$((mi + 1)).0" ;;
        patch) next="v$ma.$mi.$((pa + 1))" ;;
      esac
    fi ;;
  *) die "unknown version argument: $bump" ;;
esac
git rev-parse -q --verify "refs/tags/$next" > /dev/null && die "$next already exists"

echo; echo "release $next  (previous: ${last:-none})"
git log --oneline -30 "${last:+$last..}HEAD"
echo
if [ "$YES" != 1 ]; then
  [ -t 0 ] || die "needs a terminal to confirm"
  moves=""; [ "$branch" != main ] && moves="fast-forward main to $branch, "
  question="${moves^}Tag $next and push main + tag to origin?"
  [ "$DEPLOY" = 1 ] && question="${moves^}Tag $next, push main + tag, and deploy $next to the live server?"
  read -r -p "$question [y/N] " answer
  [ "$answer" = y ] || [ "$answer" = Y ] || die "cancelled, nothing changed"
fi

if [ "$branch" != main ]; then
  # Fast-forward main to this branch, in the checkout that has main (or just the ref if none does).
  if [ -n "$main_tree" ]; then
    git -C "$main_tree" merge --ff-only --quiet "$(git rev-parse HEAD)" || die "main could not be fast-forwarded; nothing was tagged"
  else
    git update-ref refs/heads/main HEAD
  fi
  echo "main is now at $(git rev-parse --short HEAD) (fast-forwarded from $branch)"
fi

git tag -a "$next" -m "AVN Analytics $next"
git push origin main "$next"
echo "released $next"

# Release page with the commit list, and a push alert (both optional, never fatal).
if [ -f scripts/release-page.sh ]; then
  . scripts/release-page.sh
  release_page "$next" "$last" "AVN Analytics"
fi
if [ "$DEPLOY" != 1 ] && [ -f scripts/notify.sh ]; then  # a deploy sends its own alert
  . scripts/notify.sh
  notify "AVN Analytics $next released" "$(git rev-list --count "${last:+$last..}$next") commits since ${last:-the start}. Not deployed yet: scripts/deploy.sh" low package
fi
if [ "$DEPLOY" = 1 ]; then
  exec scripts/deploy.sh --yes "$next"
fi
