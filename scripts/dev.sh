#!/usr/bin/env bash
# Run the admin website locally for previewing changes, against a throwaway
# data directory inside the checkout (data/ is gitignored) and a throwaway
# ClickHouse server (the pinned binary setup.sh caches, data in data/clickhouse).
# Never point this at real data.
#
# Serves the last `npm run build` from web/ (run `cd web && npm run build`, or
# scripts/check.sh). For live reload while editing the website, also run
# `cd web && npm run dev` and open http://127.0.0.1:5190 (it proxies /v1 here).
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/_env.sh

export AVN_DATA_DIR="${AVN_DATA_DIR:-$PWD/data}"
export AVN_ADMIN_TOKEN="${AVN_ADMIN_TOKEN:-local-dev-token-not-a-secret-0123456789}"
export AVN_NUTBOT="${AVN_NUTBOT:-false}"
mkdir -p "$AVN_DATA_DIR"
[ -f avn_analytics/static/index.html ] || { echo "dev: no website build; run 'cd web && npm run build' first" >&2; exit 2; }
[ -x "$AVN_CLICKHOUSE_BIN" ] || { echo "dev: no ClickHouse binary at $AVN_CLICKHOUSE_BIN; run scripts/setup.sh" >&2; exit 2; }

# A local ClickHouse for this preview only, on 127.0.0.1 with fixed throwaway passwords.
CH_DIR="$AVN_DATA_DIR/clickhouse"
CH_PORT="${CH_PORT:-8223}"
export AVN_CLICKHOUSE_URL="http://127.0.0.1:$CH_PORT"
export AVN_CLICKHOUSE_PASSWORD="local-dev-writer-not-a-secret"
export AVN_CLICKHOUSE_READ_PASSWORD="local-dev-reader-not-a-secret"
export AVN_QUERY_SECONDS="${AVN_QUERY_SECONDS:-120}" AVN_QUERY_MEMORY="${AVN_QUERY_MEMORY:-1073741824}"
mkdir -p "$CH_DIR/users.d"
cp deploy/clickhouse/users.d/*.xml "$CH_DIR/users.d/"
cat > "$CH_DIR/users.xml" <<'XML'
<clickhouse>
    <profiles><default/></profiles>
    <users><default><password/></default></users>
    <quotas><default/></quotas>
</clickhouse>
XML
cat > "$CH_DIR/config.xml" <<XML
<clickhouse>
    <logger><level>warning</level><console>true</console></logger>
    <listen_host>127.0.0.1</listen_host>
    <http_port>$CH_PORT</http_port>
    <path>$CH_DIR/data/</path>
    <tmp_path>$CH_DIR/data/tmp/</tmp_path>
    <user_files_path>$CH_DIR/data/user_files/</user_files_path>
    <users_config>users.xml</users_config>
</clickhouse>
XML
(cd "$CH_DIR" && CLICKHOUSE_WATCHDOG_ENABLE=0 exec "$AVN_CLICKHOUSE_BIN" server --config-file config.xml) \
  > "$CH_DIR/server.log" 2>&1 &
CH_PID=$!
trap 'kill "$CH_PID" 2>/dev/null || true; wait "$CH_PID" 2>/dev/null || true' EXIT
for _ in $(seq 1 100); do
  curl -fsS "$AVN_CLICKHOUSE_URL/ping" >/dev/null 2>&1 && break
  kill -0 "$CH_PID" 2>/dev/null || { tail -n 40 "$CH_DIR/server.log" >&2; exit 1; }
  sleep 0.2
done

.venv/bin/uvicorn avn_analytics.api:create_admin_app --factory \
  --host 127.0.0.1 --port "${PORT:-8201}"
