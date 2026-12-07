"""Shared reads and synchronous writes for the app's ClickHouse records."""

import time
from datetime import date, datetime
from threading import Lock, RLock
from uuid import UUID

from ..models import timestamp

# Registry invariants span games, keys and accounts (e.g. moving a game drops its grants).
registry_lock = RLock()
_game_locks = tuple(RLock() for _ in range(64))
_clock_lock = Lock()
_last_stamp = 0

TOMBSTONES = frozenset(
    {
        "games",
        "api_keys",
        "workspaces",
        "workspace_nutbot",
        "workspace_members",
        "team_users",
        "game_access",
        "workspace_standard",
        "dictionary",
        "environment_fixes",
        "highlight_rules",
        "funnels",
        "nutbot_chats",
        "nutbot_reports",
        "mcp_keys",
        "db_health",
        "campaign_costs",
        "campaign_cost_versions",
        "game_cost_settings",
    }
)
VERSIONED = TOMBSTONES | {
    "dictionary_imports",
    "player_group_library",
    "standard_setup",
    "usage_daily",
    "analytics_worker_control",
    "analytics_worker_status",
    "campaign_cost_fetches",
}


def game_lock(game_id):
    return _game_locks[hash(game_id) % len(_game_locks)]


def stamp():
    """Monotonic microseconds, also used for public integer record IDs."""
    global _last_stamp
    with _clock_lock:
        _last_stamp = max(time.time_ns() // 1000, _last_stamp + 1)
        return _last_stamp


def unpack(value):
    if isinstance(value, datetime):
        return timestamp(value)
    if isinstance(value, (UUID, date)):
        return str(value)
    return value


def _pack(column, value):
    if isinstance(value, str):
        if column == "at" or column.endswith("_at"):
            return datetime.fromisoformat(value)
        if column in ("day", "date"):
            return date.fromisoformat(value)
    return value


class Records:
    def __init__(self, clickhouse):
        self.clickhouse = clickhouse

    def query(self, sql, parameters=None):
        result = self.clickhouse.read(sql, parameters)
        return [
            dict(zip(result.column_names, map(unpack, row), strict=True))
            for row in result.result_rows
        ]

    def rows(self, table, **where):
        """Match exact keys or columns. Table and column identifiers are internal constants."""
        fields = "*"
        source = table
        if table in VERSIONED:
            excluded = "row_version, is_deleted" if table in TOMBSTONES else "row_version"
            fields = f"* EXCEPT ({excluded})"
            source += " FINAL"
        predicates, values = [], []
        for column, value in where.items():
            if value is None:
                predicates.append(f"{column} IS NULL")
            else:
                predicates.append(f"{column} = %s")
                values.append(value)
        clause = " WHERE " + " AND ".join(predicates) if predicates else ""
        return self.query(f"SELECT {fields} FROM {source}{clause}", values)

    def one(self, table, **where):
        return next(iter(self.rows(table, **where)), None)

    def write(self, table, rows, *, deleted=False):
        """Insert a batch with one version. Tombstones contain the entire logical key."""
        rows = list(rows)
        if not rows:
            return
        columns = list(rows[0])
        data = [tuple(_pack(column, row[column]) for column in columns) for row in rows]
        if table in VERSIONED:
            columns.append("row_version")
            version = stamp()
            data = [(*row, version) for row in data]
        if table in TOMBSTONES:
            columns.append("is_deleted")
            data = [(*row, int(deleted)) for row in data]
        self.clickhouse.writer.insert(
            table, data, column_names=columns, settings={"async_insert": 0}
        )

    def replace_keys(self, table, rows, previous, keys):
        """Apply new grants and remove unwanted grants in one table insert."""
        keep = {tuple(row[key] for key in keys) for row in rows}
        removed = [row for row in previous if tuple(row[key] for key in keys) not in keep]
        if not rows and not removed:
            return
        version = stamp()
        self.clickhouse.writer.insert(
            table,
            [
                (*(row[key] for key in keys), version, deleted)
                for group, deleted in ((rows, 0), (removed, 1))
                for row in group
            ],
            column_names=[*keys, "row_version", "is_deleted"],
            settings={"async_insert": 0},
        )

    def delete(self, table, predicate, parameters):
        self.clickhouse.writer.command(
            f"DELETE FROM {table} WHERE {predicate}",
            parameters=parameters,
            settings={"lightweight_deletes_sync": 2},
        )
