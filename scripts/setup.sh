#!/usr/bin/env bash
# Create .venv and install runtime + dev dependencies, and cache the pinned
# ClickHouse binary the tests and scripts/dev.sh run. Safe to re-run.
# Agent tooling runs this once in every fresh worktree.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/_env.sh

[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.lock
.venv/bin/python -m pip install -q -e '.[dev]'

if [ ! -x "$AVN_CLICKHOUSE_BIN" ] && [ "$(uname -s):$(uname -m)" = Linux:x86_64 ]; then
  (
    # GitHub release v26.9.19.9-stable publishes the archive SHA-256.
    # The second digest is for usr/bin/clickhouse extracted from that verified archive.
    archive="clickhouse-common-static-$CLICKHOUSE_VERSION-amd64.tgz"
    archive_sha256=c42409cd4212c4536f9923cc60951df996dd1ee37d065749281070d6f72e939b
    binary_sha256=56b74a8ec825b70276f0e0d3c51d6c1ae7fdbaa318e669f983828ec28e1b5555
    prefix="$(dirname "$AVN_CLICKHOUSE_BIN")"
    mkdir -p "$prefix"
    download="$(mktemp -d "$prefix/download.XXXXXX")"
    trap 'rm -rf "$download"' EXIT
    echo "setup: downloading ClickHouse $CLICKHOUSE_VERSION into $prefix"
    curl -fsSL --retry 2 -o "$download/$archive" "https://packages.clickhouse.com/tgz/stable/$archive"
    echo "$archive_sha256  $download/$archive" | sha256sum -c --quiet -
    tar -xOzf "$download/$archive" "clickhouse-common-static-$CLICKHOUSE_VERSION/usr/bin/clickhouse" \
      > "$download/clickhouse"
    echo "$binary_sha256  $download/clickhouse" | sha256sum -c --quiet -
    chmod 755 "$download/clickhouse"
    mv -f "$download/clickhouse" "$AVN_CLICKHOUSE_BIN"
  )
fi

if command -v npm >/dev/null; then
  echo "setup: installing website dependencies (web/)"
  (cd web && npm ci --no-audit --no-fund --silent)
else
  echo "setup: npm not found; the admin website needs Node 20+ (web/) to build" >&2
fi

echo "setup: ok ($(.venv/bin/python --version), ClickHouse $CLICKHOUSE_VERSION)"
