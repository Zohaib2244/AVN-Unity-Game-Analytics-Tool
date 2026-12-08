"""Receive/client-day health and database status from ClickHouse."""

from datetime import UTC, datetime

from ... import db_health, materialize
from ...models import timestamp
from .. import event_parts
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
    """Report live engine totals and allocate shared part bytes by each game's row count."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    parts = event_parts.totals(storage.records)
    counts = dict(
        clickhouse.read(
            "SELECT toString(game_id), count() FROM events GROUP BY game_id"
        ).result_rows
    )
    # Merges are shared too. Report each game's estimated share of the table's merge work.
    merging = clickhouse.read(
        """SELECT sum(total_size_bytes_compressed) FROM system.merges
           WHERE database = currentDatabase() AND table = 'events'"""
    ).first_row[0]
    (disk,) = rows(
        clickhouse,
        """SELECT sum(free_space) AS free, sum(total_space) AS total
        FROM system.disks WHERE type != 'ObjectStorage'""",
        {},
    )
    games = []
    for game in storage.list_games():
        count = counts.get(game["id"], 0)
        size = event_parts.share(parts["bytes_on_disk"], count, parts["rows"])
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
                    "events": count,
                    "events_per_day": None,
                    "oldest_server_ts": None,
                    "newest_server_ts": None,
                    "summary_lag": {},
                    "last_full_checkpoint_at": None,
                },
                "history": [],
                "growth_bytes_per_day": None,
                "table_sizes": {
                    "events": size,
                    "merging": event_parts.share(merging, count, parts["rows"]),
                },
                "last_full_checkpoint_at": None,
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
        "games": games,
        "warnings": warnings,
    }
