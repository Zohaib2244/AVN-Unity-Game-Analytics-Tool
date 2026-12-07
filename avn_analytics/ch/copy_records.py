"""Offline copy and row-by-row verification of the app's SQLite records."""

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from clickhouse_connect.driver.exceptions import Error as ClickHouseError

from ..config import Settings
from . import connect
from .records import VERSIONED, Records, _pack, unpack

BATCH = 500
# Copy keys before their games, and import history before dictionary text.
REGISTRY = {
    "workspaces": ("id",),
    "workspace_nutbot": ("workspace_id",),
    "team_users": ("email",),
    "game_access": ("email", "game_id"),
    "workspace_members": ("workspace_id", "email"),
    "api_keys": ("game_id", "id"),
    "games": ("id",),
    "audit_log": ("id",),
    "workspace_standard": ("workspace_id",),
    "mcp_keys": ("id",),
    "mcp_key_use": ("key_id",),
    "nutbot_chats": ("email", "game_id", "id"),
    "nutbot_messages": ("chat_id", "id"),
    "nutbot_reports": ("game_id", "id"),
    "usage_log": ("id",),
    "usage_daily": ("day", "game_id", "surface", "what", "source", "outcome"),
    "campaign_costs": ("app_id", "day", "network", "campaign"),
    "campaign_cost_versions": ("app_id", "day", "network", "campaign", "app_version"),
    "campaign_cost_fetches": ("app_id",),
    "game_cost_settings": ("game_id",),
    "db_health": ("game_id", "date"),
    "analytics_worker_control": ("id",),
    "analytics_worker_status": ("id",),
}
GAME_TABLES = {
    "dictionary_imports": ("game_id", "id"),
    "dictionary": ("game_id", "name"),
    "standard_setup": ("game_id", "step"),
    "environment_fixes": ("game_id", "id"),
    "player_group_library": ("game_id", "id"),
    "highlight_rules": ("game_id", "id"),
    "funnels": ("game_id", "id"),
}
DEFAULTS = {
    "games": {
        "notes": "",
        "archived_at": None,
        "workspace_id": None,
        "icon_updated_at": None,
        "retention_min_users": None,
        "levels_min_players": None,
        "funnels_min_players": None,
    },
    "api_keys": {"api_key": None},
    "workspaces": {
        "retention_min_users": 100,
        "levels_min_players": 30,
        "funnels_min_players": 30,
        "bootstrap_pending": False,
    },
    "game_cost_settings": {"first_sdk_version": ""},
    "analytics_worker_status": {"job_started_at": None},
}


class RecordMismatch(RuntimeError):
    pass


def _open(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("BEGIN")
    return closing(connection)


def _rows(connection, table):
    exists = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if exists:
        yield from map(dict, connection.execute(f"SELECT * FROM {table}"))


def _health(row):
    # Carry forward the historical SQLite file and WAL size as the total. Column bytes and
    # part counts have no analogue in those samples.
    columns = ("game_id", "date", "measured_at", "events_received", "events_per_day")
    return {
        **{name: row[name] for name in columns},
        "bytes_on_disk": row["file_bytes"] + row["wal_bytes"],
        "data_compressed_bytes": 0,
        "data_uncompressed_bytes": 0,
        "active_parts": 0,
        "rows": row["events"],
        "oldest_server_time": row["oldest_server_ts"],
        "newest_server_time": row["newest_server_ts"],
    }


def _registry_rows(connection, table):
    if table == "mcp_key_use":
        for row in _rows(connection, "mcp_keys"):
            if row["calls"]:
                yield {
                    "key_id": row["id"],
                    "calls": row["calls"],
                    "last_used_at": row["last_used_at"],
                    "day": (row["last_used_at"] or row["created_at"])[:10],
                }
        return
    for row in _rows(connection, table):
        row = {**DEFAULTS.get(table, {}), **row}
        if table == "api_keys":
            for field in ("window", "requests"):
                row.pop(field, None)
        elif table == "mcp_keys":
            for field in ("workspace_ids", "game_ids"):
                row[field] = json.loads(row[field])
            row.pop("calls")
            row.pop("last_used_at")
        elif table == "usage_daily":
            row.pop("pending_ms", None)
            row["folded_through"] = 0
        elif table == "campaign_cost_versions":
            row["app_version"] = row.pop("version")
        elif table == "db_health":
            row = _health(row)
        yield row


def _game_rows(connection, table, game_id):
    drafts = defaultdict(dict)
    if table == "dictionary":
        for row in _rows(connection, "dictionary_drafts"):
            name, field = row.pop("name"), row.pop("field")
            drafts[name][field] = row
    for row in _rows(connection, table):
        if table == "dictionary":
            row["drafts"] = json.dumps(drafts.pop(row["name"], {}), sort_keys=True)
        yield {"game_id": game_id, **row}
    if drafts:
        raise RecordMismatch("dictionary: SQLite drafts refer to missing definitions")


def _key(row, keys):
    return tuple(row[key] for key in keys)


def _expected(row):
    return {name: unpack(_pack(name, value)) for name, value in row.items()}


def _read_batch(records, table, keys, expected):
    source = table + (" FINAL" if table in VERSIONED else "")
    columns = ", ".join(expected[0])
    key_rows = [_key(row, keys) for row in expected]
    left = keys[0] if len(keys) == 1 else f"tuple({', '.join(keys)})"
    right = tuple(key[0] for key in key_rows) if len(keys) == 1 else tuple(key_rows)
    if table == "mcp_key_use":
        return records.query(
            """SELECT key_id, min(day) AS day, sum(calls) AS calls,
                      max(last_used_at) AS last_used_at FROM mcp_key_use
               WHERE key_id IN %s GROUP BY key_id""",
            [right],
        )
    return records.query(f"SELECT {columns} FROM {source} WHERE {left} IN %s", [right])


def _batches(rows):
    batch = []
    for row in rows:
        batch.append(_expected(row))
        if len(batch) >= BATCH:
            yield batch
            batch = []
    if batch:
        yield batch


def _copy_table(records, table, keys, rows, verify_only, *, game_id=None):
    count = 0
    for batch in _batches(rows):
        actual = _read_batch(records, table, keys, batch)
        if not verify_only:
            present = {_key(row, keys) for row in actual}
            missing = [row for row in batch if _key(row, keys) not in present]
            if missing:
                records.write(table, missing)
                actual = _read_batch(records, table, keys, batch)
        current = {_key(row, keys): row for row in actual}
        if len(actual) != len(batch) or any(current.get(_key(row, keys)) != row for row in batch):
            raise RecordMismatch(f"{table}: a batch differs between SQLite and ClickHouse")
        count += len(batch)
    source = table + (" FINAL" if table in VERSIONED else "")
    metric = "uniqExact(key_id)" if table == "mcp_key_use" else "count()"
    condition = " WHERE game_id = %s" if game_id else ""
    found = records.query(
        f"SELECT {metric} AS n FROM {source}{condition}", [game_id] if game_id else None
    )[0]["n"]
    if found != count:
        raise RecordMismatch(f"{table}: SQLite has {count} records and ClickHouse has {found}")
    return count


def copy_records(data_dir: Path, clickhouse, *, verify_only=False):
    """Read one frozen SQLite dataset. Resume by filling missing keys and verifying every row.

    A pre-existing different row is an error. Neither copy nor verification changes it.
    """
    records = Records(clickhouse)
    totals = {}
    with _open(data_dir / "registry.sqlite3") as registry:
        for table, keys in REGISTRY.items():
            totals[table] = _copy_table(
                records, table, keys, _registry_rows(registry, table), verify_only
            )
        games = [row["id"] for row in _rows(registry, "games")]
    for table in GAME_TABLES:
        totals[table] = 0
    for game_id in games:
        with _open(data_dir / "games" / f"{game_id}.sqlite3") as game:
            for table, keys in GAME_TABLES.items():
                totals[table] += _copy_table(
                    records,
                    table,
                    keys,
                    _game_rows(game, table, game_id),
                    verify_only,
                    game_id=game_id,
                )
    for table in GAME_TABLES:
        suffix = " FINAL" if table in VERSIONED else ""
        found = records.query(f"SELECT count() AS n FROM {table}{suffix}")[0]["n"]
        if found != totals[table]:
            raise RecordMismatch(f"{table}: unexpected ClickHouse records outside the copied games")
    return totals


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="compare without writing")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if not settings.clickhouse_url:
        parser.error("Set AVN_CLICKHOUSE_URL")
    try:
        with connect(settings, apply_migrations=not args.verify_only) as clickhouse:
            totals = copy_records(settings.data_dir, clickhouse, verify_only=args.verify_only)
    except (RecordMismatch, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    except ClickHouseError as error:
        print(f"ClickHouse record copy failed (code {error.code})", file=sys.stderr)
        return 1
    for table, count in totals.items():
        print(f"{table}: {count} verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
