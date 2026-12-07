"""Small daily database measurements and a registry-only live status read."""

import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import analytics, materialize, retention, summaries
from .ch.records import registry_lock
from .models import timestamp

HISTORY_DAYS = 7
FACT_RATE_IDS = 10_000
READ_SECONDS = 0.5
# The day's sample keeps its sizes and tallies, but summary lag changes by the minute (a new
# release builds its summaries in its first hours), so it is measured again this often.
LAG_SECONDS = 600
BUSY_SECONDS = 0.05
MIB = 1024**2

SCHEMA = """
CREATE TABLE IF NOT EXISTS db_health (
    game_id TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    date TEXT NOT NULL,
    measured_at TEXT NOT NULL,
    file_bytes INTEGER NOT NULL,
    wal_bytes INTEGER NOT NULL,
    free_pages INTEGER NOT NULL,
    free_bytes INTEGER NOT NULL,
    events INTEGER NOT NULL,
    facts INTEGER NOT NULL,
    events_received INTEGER,
    events_per_day REAL,
    oldest_server_ts TEXT,
    newest_server_ts TEXT,
    summary_lag TEXT NOT NULL,
    facts_per_minute REAL,
    last_full_checkpoint_at TEXT,
    PRIMARY KEY (game_id, date)
) WITHOUT ROWID;
"""

CHECKPOINT_SCHEMA = """
CREATE TABLE IF NOT EXISTS db_health_checkpoint (
    game_id TEXT PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    at TEXT NOT NULL
) WITHOUT ROWID;
"""


def install(connection):
    connection.execute(SCHEMA)
    connection.execute(CHECKPOINT_SCHEMA)


def record_checkpoint(storage, game_id, at=None):
    """Remember a confirmed full checkpoint without writing to the game's WAL again."""
    if storage.settings.records_store == "clickhouse":
        return False
    try:
        with storage.connect(storage.root / "registry.sqlite3", timeout=BUSY_SECONDS) as connection:
            return bool(
                connection.execute(
                    """INSERT INTO db_health_checkpoint
                       SELECT id, ? FROM games WHERE id=?
                       ON CONFLICT(game_id) DO UPDATE SET at=excluded.at WHERE excluded.at>at""",
                    (timestamp(at), game_id),
                ).rowcount
            )
    except sqlite3.OperationalError as error:
        if not _busy(error) and str(error) != "no such table: db_health_checkpoint":
            raise
        return False


def _busy(error):
    # Mask extended codes such as SQLITE_BUSY_SNAPSHOT and SQLITE_LOCKED_SHAREDCACHE.
    return error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return None


def _sizes(path):
    return _size(path), _size(path.with_name(path.name + "-wal")) or 0


def _fact_rate(connection):
    newest = connection.execute(
        f"SELECT id, server_ts FROM {analytics.TABLE} ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if newest is None:
        return 0, None
    fact_id, last = newest
    # Two rowid seeks estimate the recent arrival rate. A batch can share one server timestamp.
    before = connection.execute(
        f"SELECT id, server_ts FROM {analytics.TABLE} WHERE id>=? ORDER BY id LIMIT 1",
        (fact_id - FACT_RATE_IDS,),
    ).fetchone()
    try:
        minutes = (datetime.fromisoformat(last) - datetime.fromisoformat(before[1])).total_seconds()
    except (TypeError, ValueError):  # a legacy game may have irregular timestamp text
        return fact_id, None
    return fact_id, (fact_id - before[0]) * 60 / minutes if minutes > 0 else None


def _arrivals(connection, day, oldest):
    days = min(HISTORY_DAYS, (day - datetime.fromisoformat(oldest).date()).days) if oldest else 0
    received, earlier = connection.execute(
        """SELECT coalesce(sum(accepted) FILTER (WHERE day=?), 0),
                  coalesce(sum(accepted) FILTER (WHERE day<?), 0)
           FROM ingest_tally WHERE day BETWEEN ? AND ?""",
        (
            day.isoformat(),
            day.isoformat(),
            (day - timedelta(days=max(0, days))).isoformat(),
            day.isoformat(),
        ),
    ).fetchone()
    return received, earlier / days if days > 0 else None


def _measure(connection, day):
    free = connection.execute("PRAGMA freelist_count").fetchone()[0]
    page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    events = connection.execute("SELECT coalesce(max(rowid), 0) FROM events").fetchone()[0]
    oldest = connection.execute(
        "SELECT server_ts FROM events ORDER BY server_ts LIMIT 1"
    ).fetchone()
    newest = connection.execute(
        "SELECT server_ts FROM events ORDER BY server_ts DESC LIMIT 1"
    ).fetchone()
    oldest = oldest[0] if oldest else None
    newest = newest[0] if newest else None
    facts, rate = _fact_rate(connection)
    lag = _lag(connection)
    try:
        # The accepted tally still covers days whose raw events have been archived.
        if analytics.archived_fact_id(connection):
            archived_oldest = connection.execute(
                "SELECT min(min_server) FROM retention_parts WHERE deleted>0"
            ).fetchone()[0]
            if archived_oldest:
                oldest_for_tally = min(oldest or archived_oldest, archived_oldest)
            else:
                oldest_for_tally = oldest
        else:
            oldest_for_tally = oldest
        received, per_day = _arrivals(connection, day, oldest_for_tally)
    except sqlite3.OperationalError as error:
        # The number of tally groups depends on what clients send. Keep the index-only
        # measurements if the tally alone spent this turn's budget.
        if error.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise
        received, per_day = None, None
    except ValueError:
        received, per_day = None, None
    return (
        free,
        free * page_size,
        events,
        facts,
        received,
        per_day,
        oldest,
        newest,
        json.dumps(lag),
        rate,
    )


def _lag(connection):
    return {
        module.SUMMARY.name: module.SUMMARY.behind(connection) for module in summaries.registered()
    }


def _refresh_lag(storage, game_id, day, now, row):
    """Measure today's summary lag again once it is LAG_SECONDS old (two index seeks each)."""
    lag = json.loads(row["summary_lag"])
    checked = datetime.fromisoformat(lag.pop("_at", None) or row["measured_at"])
    if (now - checked).total_seconds() < LAG_SECONDS:
        return False
    path = storage.game_path(game_id)
    if _size(path) is None:
        return False
    until = time.monotonic() + READ_SECONDS
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)
    ) as connection:
        connection.set_progress_handler(lambda: time.monotonic() >= until, 1000)
        connection.execute("BEGIN")
        lag = _lag(connection)
        _facts, rate = _fact_rate(connection)
    lag["_at"] = timestamp(now)
    with storage.connect(storage.root / "registry.sqlite3", timeout=BUSY_SECONDS) as connection:
        return bool(
            connection.execute(
                """UPDATE db_health SET summary_lag=?, facts_per_minute=?
                   WHERE game_id=? AND date=?""",
                (json.dumps(lag), rate, game_id, day.isoformat()),
            ).rowcount
        )


def step(storage, game_id, now):
    """Record the first sample of the UTC day (later turns refresh its summary lag), yielding
    the turn on lock contention."""
    now = now.astimezone(UTC)
    day = now.date()
    if storage.records:
        return _step_records(storage, game_id, now)
    registry = storage.root / "registry.sqlite3"
    try:
        with storage.connect(registry, timeout=BUSY_SECONDS) as connection:
            row = connection.execute(
                "SELECT measured_at, summary_lag FROM db_health WHERE game_id=? AND date=?",
                (game_id, day.isoformat()),
            ).fetchone()
        if row is not None:
            return _refresh_lag(storage, game_id, day, now, row)
        path = storage.game_path(game_id)
        file_bytes, wal_bytes = _sizes(path)
        if file_bytes is None:
            return False
        until = time.monotonic() + READ_SECONDS
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)
        ) as connection:
            connection.set_progress_handler(lambda: time.monotonic() >= until, 1000)
            connection.execute("BEGIN")
            measured = _measure(connection, day)
        with storage.connect(registry, timeout=BUSY_SECONDS) as connection:
            return bool(
                connection.execute(
                    """INSERT INTO db_health
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               (SELECT at FROM db_health_checkpoint WHERE game_id=?))
                   ON CONFLICT(game_id, date) DO NOTHING""",
                    (
                        game_id,
                        day.isoformat(),
                        timestamp(now),
                        file_bytes,
                        wal_bytes,
                        *measured,
                        game_id,
                    ),
                ).rowcount
            )
    except sqlite3.OperationalError as error:
        if not _busy(error) and error.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise
        return False
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            raise
        # The game was deleted after it was measured.
        return False


def _step_records(storage, game_id, now):
    records = storage.records
    day = now.date()
    with registry_lock:
        if records.one("db_health", game_id=game_id, date=day.isoformat()):
            return False
        if storage.settings.events_store == "clickhouse":
            parts = records.query(
                """SELECT sum(bytes_on_disk) AS bytes_on_disk, sum(data_compressed_bytes)
                          AS data_compressed_bytes, sum(data_uncompressed_bytes)
                          AS data_uncompressed_bytes, sum(rows) AS rows, count() AS active_parts
                   FROM system.parts WHERE database = currentDatabase() AND table = 'events'
                     AND active AND position(partition, %s) > 0""",
                [game_id],
            )[0]
            times = records.query(
                """SELECT minOrNull(server_time) AS oldest_server_time,
                          maxOrNull(server_time) AS newest_server_time
                   FROM events WHERE game_id = %s""",
                [game_id],
            )[0]
            oldest = times["oldest_server_time"]
            days = (
                min(HISTORY_DAYS, (day - datetime.fromisoformat(oldest).date()).days)
                if oldest
                else 0
            )
            counts = records.query(
                """SELECT sumIf(accepted, day = %s) AS events_received,
                          sumIf(accepted, day < %s) AS earlier
                   FROM ingest_tally WHERE game_id = %s AND day BETWEEN %s AND %s""",
                [day, day, game_id, day - timedelta(days=max(days, 0)), day],
            )[0]
            arrivals = {
                "events_received": counts["events_received"],
                "events_per_day": counts["earlier"] / days if days > 0 else None,
            }
        else:
            path = storage.game_path(game_id)
            file_bytes, wal_bytes = _sizes(path)
            if file_bytes is None:
                return False
            with closing(
                sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS
                )
            ) as connection:
                until = time.monotonic() + READ_SECONDS
                connection.set_progress_handler(lambda: time.monotonic() >= until, 1000)
                connection.execute("BEGIN")
                _, _, rows, _, received, per_day, oldest, newest, _, _ = _measure(connection, day)
            parts = {
                "bytes_on_disk": file_bytes + wal_bytes,
                "data_compressed_bytes": 0,
                "data_uncompressed_bytes": 0,
                "rows": rows,
                "active_parts": 0,
            }
            times = {"oldest_server_time": oldest, "newest_server_time": newest}
            arrivals = {"events_received": received, "events_per_day": per_day}
        records.write(
            "db_health",
            [
                {
                    "game_id": game_id,
                    "date": day.isoformat(),
                    "measured_at": timestamp(now),
                    **parts,
                    **times,
                    **arrivals,
                }
            ],
        )
        return True


def _growth(history):
    if len(history) < 2:
        return None
    first, last = history[0], history[-1]
    # One observation per UTC day. A first sample just before midnight should still
    # count as a day, rather than projecting a few minutes of change across 24 hours.
    days = (date.fromisoformat(last["date"]) - date.fromisoformat(first["date"])).days
    return (last.get("used_bytes", last["bytes"]) - first.get("used_bytes", first["bytes"])) / days


def _memory():
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                values[key] = int(value.split()[0]) * 1024
        return {"total_bytes": values["MemTotal"], "available_bytes": values["MemAvailable"]}
    except (OSError, KeyError, ValueError):
        return None


def _load():
    try:
        return os.getloadavg()
    except (AttributeError, OSError):
        return None


def _worker(control, status, now):
    state = materialize.worker_state(control, status, now)
    active = state in ("running", "catching_up", "starting", "stopping")
    job = status["job"] if active else None
    started = status["job_started_at"] if job else None
    return {
        "state": state,
        "job": job,
        "game_id": status["game_id"] if job else None,
        "job_age_seconds": max(0, (now - datetime.fromisoformat(started)).total_seconds())
        if started
        else None,
    }


def describe(storage, now=None):
    """Read the latest measurements and warning thresholds without opening game databases."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    day = now.date()
    cutoff = (day - timedelta(days=HISTORY_DAYS)).isoformat()
    settings = storage.settings
    registered = storage.list_games()
    disk = shutil.disk_usage(storage.root)
    enabled_summaries = {
        module.SUMMARY.name for module in summaries.registered() if module.SUMMARY.enabled(settings)
    }
    warnings = []
    if disk.free * 100 < disk.total * settings.warn_disk_percent:
        warnings.append({"kind": "disk", "free_percent": 100 * disk.free / disk.total})
    games = []
    archive_problem = None if storage.records else retention.directory_problem(storage)
    if storage.records:
        control, status = materialize.status_rows(storage)
        archive_problem = None
        games = _record_games(storage, registered, cutoff, day)
    else:
        with storage.connect(storage.root / "registry.sqlite3") as connection:
            control = materialize.read_control(connection)
            status = connection.execute(
                "SELECT * FROM analytics_worker_status WHERE id=1"
            ).fetchone()
            checkpoints = dict(connection.execute("SELECT game_id, at FROM db_health_checkpoint"))
            archive_status = {
                row["game_id"]: row for row in connection.execute("SELECT * FROM retention_status")
            }
            overrides = dict(connection.execute("SELECT game_id, days FROM retention_settings"))
            problems = {}
            for row in connection.execute("SELECT * FROM retention_problems ORDER BY kind"):
                problems.setdefault(row["game_id"], {})[row["kind"]] = row["reason"]
            for game in registered:
                game_id = game["id"]
                rows = connection.execute(
                    "SELECT * FROM db_health WHERE game_id=? AND date<=? "
                    "ORDER BY date DESC LIMIT ?",
                    (game_id, day.isoformat(), HISTORY_DAYS + 1),
                ).fetchall()
                file_bytes, wal_bytes = _sizes(storage.game_path(game_id))
                kept_days = retention.days(settings, overrides.get(game_id))
                archived = archive_status.get(game_id)
                snapshot = dict(rows[0]) if rows else None
                history = [
                    {
                        "date": row["date"],
                        "measured_at": row["measured_at"],
                        "bytes": row["file_bytes"] + row["wal_bytes"],
                        **(
                            {
                                "used_bytes": max(
                                    0, row["file_bytes"] + row["wal_bytes"] - row["free_bytes"]
                                )
                            }
                            if archived and archived["rows_deleted"]
                            else {}
                        ),
                    }
                    for row in reversed(rows)
                    if row["date"] >= cutoff
                ]
                if file_bytes is not None and wal_bytes > settings.warn_wal_mb * MIB:
                    warnings.append({"kind": "wal", "game_id": game_id, "bytes": wal_bytes})
                if snapshot is not None:
                    rate = snapshot["facts_per_minute"]
                    measured = json.loads(snapshot["summary_lag"])
                    snapshot["lag_measured_at"] = (
                        measured.pop("_at", None) or snapshot["measured_at"]
                    )
                    lag = {
                        name: {
                            "facts": facts,
                            "minutes": facts / rate if rate else None,
                            "enabled": name in enabled_summaries,
                        }
                        for name, facts in measured.items()
                    }
                    snapshot["summary_lag"] = lag
                    for name, item in lag.items():
                        minutes = item["minutes"]
                        if (
                            item["enabled"]
                            # Below this backlog the worker leaves a summary to the readers' live
                            # tail on purpose (small games), so it is not a warning.
                            and item["facts"] > summaries.CATCH_UP_ROWS
                            and minutes is not None
                            and minutes > settings.warn_lag_minutes
                        ):
                            warnings.append(
                                {
                                    "kind": "lag",
                                    "game_id": game_id,
                                    "summary": name,
                                    "minutes": minutes,
                                }
                            )
                games.append(
                    {
                        "id": game_id,
                        "name": game["name"],
                        "platform": game["platform"],
                        "file_bytes": file_bytes,
                        "wal_bytes": wal_bytes if file_bytes is not None else None,
                        "snapshot": snapshot,
                        "history": history,
                        "growth_bytes_per_day": _growth(history)
                        if file_bytes is not None
                        else None,
                        "table_sizes": None,
                        "last_full_checkpoint_at": checkpoints.get(game_id),
                        "retention": {
                            "days": kept_days,
                            "last_month": archived["last_month"] if archived else None,
                            "rows_deleted": archived["rows_deleted"] if archived else 0,
                            **({"problems": problems[game_id]} if game_id in problems else {}),
                            **(
                                {"history_from": archived["history_from"]}
                                if archived and archived["history_from"]
                                else {}
                            ),
                            "reason": (
                                archive_problem or (archived["reason"] if archived else None)
                            )
                            if kept_days
                            else None,
                        },
                    }
                )
    games.sort(
        key=lambda game: (
            -(game["file_bytes"] or 0) - (game["wal_bytes"] or 0),
            game["name"].casefold(),
            game["id"],
        )
    )
    growth = sum(game["growth_bytes_per_day"] or 0 for game in games)
    return {
        "now": timestamp(now),
        "disk": {
            "free_bytes": disk.free,
            "total_bytes": disk.total,
            "days_until_full": disk.free / growth if growth > 0 else None,
        },
        "memory": _memory(),
        "load": _load(),
        "worker": _worker(control, status, now),
        "archive_directory_missing": archive_problem is not None,
        "archive_directory_reason": archive_problem,
        "games": games,
        "warnings": warnings,
    }


def _record_games(storage, registered, cutoff, day):
    records = storage.records
    rows = records.query(
        """SELECT * EXCEPT (row_version, is_deleted) FROM db_health FINAL
           WHERE date <= %s ORDER BY date DESC LIMIT %s BY game_id""",
        [day, HISTORY_DAYS + 1],
    )
    by_game = {}
    for row in rows:
        by_game.setdefault(row["game_id"], []).append(row)
    games = []
    for game in registered:
        samples = by_game.get(game["id"], [])
        latest = samples[0] if samples else None
        history = [
            {"date": row["date"], "measured_at": row["measured_at"], "bytes": row["bytes_on_disk"]}
            for row in reversed(samples)
            if row["date"] >= cutoff
        ]
        snapshot = None
        if latest:
            snapshot = {
                **latest,
                "file_bytes": latest["bytes_on_disk"],
                "wal_bytes": 0,
                "free_bytes": 0,
                "events": latest["rows"],
                "oldest_server_ts": latest["oldest_server_time"],
                "newest_server_ts": latest["newest_server_time"],
                "summary_lag": {},
                "last_full_checkpoint_at": None,
            }
        games.append(
            {
                "id": game["id"],
                "name": game["name"],
                "platform": game["platform"],
                "file_bytes": latest["bytes_on_disk"] if latest else None,
                "wal_bytes": 0 if latest else None,
                "snapshot": snapshot,
                "history": history,
                "growth_bytes_per_day": _growth(history),
                "table_sizes": {"events": latest["bytes_on_disk"]} if latest else None,
                "last_full_checkpoint_at": None,
                "retention": {"days": 0, "last_month": None, "rows_deleted": 0, "reason": None},
            }
        )
    return games
