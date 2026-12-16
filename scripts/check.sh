#!/usr/bin/env bash
# The single "is this change good?" gate: lint, format check, tests.
# Exit code 0 means ready for review.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/_env.sh
# The release tests run the deploy script: the owner's deploy settings must not reach them.
unset AVN_DEPLOY_SSH AVN_DEPLOY_REMOTE_ROOT AVNS_APPS_ROOT

[ -x .venv/bin/python ] || { echo "check: no .venv, run scripts/setup.sh first" >&2; exit 2; }

if command -v npm >/dev/null; then
  echo "== web: typecheck, tests, build"; (cd web && npm run --silent check)
else
  echo "check: npm not found; the admin website (web/) needs Node 20+" >&2; exit 2
fi
echo "== ruff check";  .venv/bin/ruff check .
echo "== ruff format"; .venv/bin/ruff format --check .
# Test files run side by side, each worker with its own ClickHouse (about 2.5 GB of memory each).
# AVN_TEST_JOBS sets how many; the default leaves one core free and never goes over 3.
cores=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)
jobs=${AVN_TEST_JOBS:-$(( cores > 4 ? 3 : cores > 1 ? cores - 1 : 1 ))}
parallel=()
if [ "$jobs" -gt 1 ]; then
  if .venv/bin/python -c "import xdist" 2>/dev/null; then
    parallel=(-n "$jobs" --dist loadfile)
  else
    echo "check: pytest-xdist is not installed, running tests one by one (scripts/setup.sh installs it)" >&2
  fi
fi
echo "== pytest";      .venv/bin/python -m pytest -q ${parallel[@]+"${parallel[@]}"}
if command -v gitleaks >/dev/null; then
  echo "== gitleaks"; gitleaks detect --no-banner --redact
else
  echo "== gitleaks: not installed, skipping secret scan"
fi
echo "check: all passed"
