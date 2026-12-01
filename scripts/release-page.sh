# Sourced by release.sh: `release_page <tag> <previous tag or ""> <app name>`.
#
# Makes a GitHub release page for a tag that was just pushed, with the commit
# subjects since the previous tag as its notes. Skipped (never fails the
# release) when origin is not on GitHub, gh is missing or not logged in, or
# AVN_RELEASE_PAGE=0. The tag already exists, so re-running is safe: an
# existing page is left alone.

release_page() {
  local tag=$1 prev=${2:-} name=$3 notes
  [ "${AVN_RELEASE_PAGE:-1}" = 0 ] && return 0
  case "$(git remote get-url origin 2> /dev/null)" in *github.com[:/]*) ;; *) return 0 ;; esac
  command -v gh > /dev/null || { echo "(no release page: gh is not installed)"; return 0; }
  gh auth status > /dev/null 2>&1 || { echo "(no release page: gh is not logged in)"; return 0; }
  gh release view "$tag" > /dev/null 2>&1 && { echo "release page for $tag already exists"; return 0; }
  notes=$(git log --no-merges --format='- %s' "${prev:+$prev..}$tag")
  [ -n "$prev" ] && notes+=$'\n\n'"Changes since $prev."
  if gh release create "$tag" --verify-tag --title "$name $tag" --notes "$notes" > /dev/null; then
    echo "release page: $(gh release view "$tag" --json url -q .url 2> /dev/null)"
  else
    echo "(release page for $tag was not created; the tag is pushed, re-run: gh release create $tag)" >&2
  fi
  return 0
}
