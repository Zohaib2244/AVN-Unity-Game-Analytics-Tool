"""Receive/client-day health and database status from ClickHouse."""

from datetime import UTC, datetime

from ... import db_health, materialize
from ...models import timestamp
from ..filters import Binder, Scope
from . import exact, rows


def health(clickhouse, storage, game_id, start, end, basis="server_ts", filters=None):
    storage.get_game(game_id)
    if basis not in ("server_ts", "client_ts"):
        raise ValueError("Invalid timestamp basis")
    b = Binder()
    scope = Scope(b, game_id, None, None, filters)
    time = "events.server_time" if basis == "server_ts" else "events.client_time"
    days = [
        {"day": row["day"].isoformat(), "events": row["events"]}
        for row in rows(
            exact(clickhouse),
            f"""SELECT toDate({time}) AS day, count() AS events
            FROM {scope.from_sql} WHERE {scope.where}
            AND {time} >= {b.time(start)} AND {time} < {b.time(end)}
            GROUP BY day ORDER BY day""",
            b.values,
        )
    ]
    return {
        "game_id": game_id,
        "basis": basis,
        "total": sum(r["events"] for r in days),
        "days": days,
    }


def describe(clickhouse, storage, now=None):
    """Existing health contract, measuring the event store through its system tables.

    ClickHouse has no WAL, free SQLite pages or summary backlog. Part bytes include compressed
    events and indexes. Merge memory is live engine work, read here without scanning events.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    b = Binder()
    database = b.text(clickhouse._settings.clickhouse_database)
    parts = {
        r["game"]: r
        for r in rows(
            clickhouse,
            f"""SELECT
        extract(partition, '[0-9a-f-]{{36}}') AS game,
        sum(bytes_on_disk) AS bytes, sum(rows) AS events
        FROM system.parts WHERE database = {database} AND table = 'events' AND active
        GROUP BY game""",
            b.values,
        )
    }
    # merges is intentionally read separately: no multiplication of part bytes by merge count.
    merging = {
        r["game"]: r["bytes"]
        for r in rows(
            clickhouse,
            f"""SELECT
        extract(partition, '[0-9a-f-]{{36}}') AS game, sum(total_size_bytes_compressed) AS bytes
        FROM system.merges WHERE database = {database} AND table = 'events' GROUP BY game""",
            b.values,
        )
    }
    (disk,) = rows(
        clickhouse,
        """SELECT sum(free_space) AS free, sum(total_space) AS total
        FROM system.disks WHERE type != 'ObjectStorage'""",
        {},
    )
    games = []
    for game in storage.list_games():
        part = parts.get(game["id"], {})
        size = part.get("bytes", 0)
        games.append(
            {
                "id": game["id"],
                "name": game["name"],
                "platform": game["platform"],
                "file_bytes": size,
                "wal_bytes": 0,
                "snapshot": {
                    "date": now.date().isoformat(),
                    "measured_at": timestamp(now),
                    "free_bytes": 0,
                    "events": part.get("events", 0),
                    "events_per_day": None,
                    "oldest_server_ts": None,
                    "newest_server_ts": None,
                    "summary_lag": {},
                    "last_full_checkpoint_at": None,
                },
                "history": [],
                "growth_bytes_per_day": None,
                "table_sizes": {"events": size, "merging": merging.get(game["id"], 0)},
                "last_full_checkpoint_at": None,
                "retention": {"days": 0, "last_month": None, "rows_deleted": 0, "reason": None},
            }
        )
    games.sort(key=lambda g: (-g["file_bytes"], g["name"].casefold(), g["id"]))
    control, status = materialize.status_rows(storage)
    warnings = []
    if disk["total"] and disk["free"] * 100 < disk["total"] * storage.settings.warn_disk_percent:
        warnings.append({"kind": "disk", "free_percent": 100 * disk["free"] / disk["total"]})
    return {
        "now": timestamp(now),
        "disk": {"free_bytes": disk["free"], "total_bytes": disk["total"], "days_until_full": None},
        "memory": db_health._memory(),
        "load": db_health._load(),
        "worker": db_health._worker(control, status, now),
        "archive_directory_missing": False,
        "archive_directory_reason": None,
        "games": games,
        "warnings": warnings,
    }
