"""What is arriving at one game right now, for the sidebar's ingest meter.

How fast, how recently, how many players, the last 24 hours hour by hour, which versions are sending
and how big the database is. Everything is counted from when the server received each event
(server_ts), in ClickHouse; nothing is stored."""

from datetime import UTC, datetime, timedelta

from .ch import event_parts
from .models import timestamp

RECENT_MINUTES = 5  # "now" is the last few minutes, so a quiet minute doesn't read as a stop
VERSIONS_WINDOW_MINUTES = 60
VERSIONS_SHOWN = 3
HOURS = 24


def _hour_key(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H")


def ingest_meter(storage, game_id, now=None, *, clickhouse):
    """The meter as of `now`, counted by ClickHouse (ch/pages/live.py)."""
    from .ch.pages import live

    storage.get_game(game_id)
    now = now or datetime.now(UTC)
    recent_from = timestamp(now - timedelta(minutes=RECENT_MINUTES))
    versions_from = timestamp(now - timedelta(minutes=VERSIONS_WINDOW_MINUTES))
    first_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=HOURS - 1)
    last, recent_events, players, counted, versions, event_rows = live.counts(
        clickhouse, game_id, recent_from, versions_from, timestamp(first_hour), VERSIONS_SHOWN
    )
    parts = event_parts.totals(storage.records)
    hourly = []
    for step in range(HOURS):
        key = _hour_key(first_hour + timedelta(hours=step))
        hourly.append({"hour": key, "events": counted.get(key, 0)})
    return {
        "now": timestamp(now),
        "last_event_at": last,
        "recent_minutes": RECENT_MINUTES,
        "recent_events": recent_events,
        "per_minute": round(recent_events / RECENT_MINUTES, 1),
        "players_now": players,
        "events_24h": sum(item["events"] for item in hourly),
        "hourly": hourly,
        "versions": versions,
        "stored_bytes": event_parts.share(parts["bytes_on_disk"], event_rows, parts["rows"]),
    }
