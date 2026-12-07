# Sourced by the other scripts. Tests and scripts/dev.sh run a throwaway ClickHouse server from
# the pinned single binary that setup.sh caches per user, shared by every checkout/worktree.
CLICKHOUSE_VERSION=26.9.19.9
export AVN_CLICKHOUSE_BIN="${AVN_CLICKHOUSE_BIN:-${XDG_CACHE_HOME:-$HOME/.cache}/avn-analytics/clickhouse-$CLICKHOUSE_VERSION/clickhouse}"
