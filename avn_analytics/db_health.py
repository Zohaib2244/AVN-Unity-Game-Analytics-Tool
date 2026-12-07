"""Database health: one sample per game per UTC day, and the host's memory and load.

The worker records each game's sample (`step`): the bytes and rows its event partitions hold in
ClickHouse (system.parts), its oldest and newest receive times and how many events arrived today
and per day over the last week (ingest_tally). The Status page reads them with the live disk,
memory and merge state (ch/pages/health.py). Requests never scan events for this.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import materialize
from .ch.records import registry_lock
from .models import timestamp

HISTORY_DAYS = 7


def step(storage, game_id, now):
    """Record the game's sample for the UTC day once; False when today's is already there."""
    return _step_records(storage, game_id, now.astimezone(UTC))


def _step_records(storage, game_id, now):
    records = storage.records
    day = now.date()
    with registry_lock:
        if records.one("db_health", game_id=game_id, date=day.isoformat()):
            return False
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
            min(HISTORY_DAYS, (day - datetime.fromisoformat(oldest).date()).days) if oldest else 0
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
