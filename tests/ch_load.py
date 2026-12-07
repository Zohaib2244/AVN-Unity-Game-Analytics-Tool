"""Test-only: copy a SQLite test game into ClickHouse, so old and new can be asked the same thing.

`load_game` reads the game's stored events (storage.full_event, the envelope as SQLite keeps it)
and turns each into an `events` row of ch/schema/010_events.sql the way the ingest app does
(`event_row` mirrors `ch.events.row_for` of the ingest branch; swap it for that once merged). The
read-time interpretation records go along: the dictionary, the environment fixes and the
environment each session declared.

Nothing here is used by the app.
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import clickhouse_connect

from avn_analytics import ch
from avn_analytics.config import Settings
from avn_analytics.storage import full_event

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
COLUMNS = (
    "game_id",
    "event_id",
    "name",
    "client_time",
    "server_time",
    "user_id",
    "device_id",
    "session_id",
    "app_version",
    "build",
    "platform",
    "environment",
    "country",
    "delivery",
    "standard",
    "standard_version",
    "params",
    "raw",
    "client_ts_raw",
)


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _time(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


def _text(value):
    """Envelope text as sent: old rows may hold a number where text is expected now."""
    if value is None or isinstance(value, str):
        return value
    return _json(value)


def event_row(event, game_id):
    """An envelope as an `events` row (the ingest app's mapping)."""
    client = _time(event["client_ts"])
    server = _time(event["server_ts"])
    original = None
    if client is None or not 1900 <= client.year <= 2299:
        client, original = server, event["client_ts"]
    return (
        game_id,
        event["event_id"],
        event["name"],
        client,
        server,
        _text(event.get("user_id")),
        _text(event.get("device_id")),
        _text(event.get("session_id")) or "",
        _text(event.get("app_version")) or "",
        _text(event.get("build")) or "",
        _text(event.get("platform")) or "",
        _text(event.get("environment")),
        _text(event.get("country")),
        _text(event.get("delivery")),
        _text(event.get("standard")),
        event.get("standard_version"),
        {
            key: value if isinstance(value, str) else _json(value)
            for key, value in (event.get("params") or {}).items()
        },
        _json(event),
        original,
    )


def load_game(clickhouse, storage, game_id, *, version=1):
    """Copy one SQLite game's events and interpretation records into ClickHouse."""
    writer = clickhouse.writer
    with storage.connect(storage.game_path(game_id)) as connection:
        rows = [
            event_row({"server_ts": row["server_ts"], **full_event(row)}, game_id)
            for row in connection.execute(
                "SELECT event_id, name, client_ts, server_ts, payload FROM events ORDER BY rowid"
            )
        ]
        dictionary = connection.execute("SELECT name, definition FROM dictionary").fetchall()
        fixes = connection.execute("SELECT * FROM environment_fixes").fetchall()
        sessions = connection.execute("SELECT session_id, environment FROM sessions").fetchall()
    for offset in range(0, len(rows), 50_000):
        writer.insert("events", rows[offset : offset + 50_000], column_names=COLUMNS)
    if dictionary:
        writer.insert(
            "dictionary",
            [(game_id, name, definition, "{}", version, 0) for name, definition in dictionary],
            column_names=("game_id", "name", "definition", "drafts", "row_version", "is_deleted"),
        )
    if fixes:
        writer.insert(
            "environment_fixes",
            [
                (
                    game_id,
                    fix["id"],
                    fix["from_environment"],
                    fix["to_environment"],
                    fix["app_version"],
                    fix["build"],
                    fix["note"],
                    _time(fix["created_at"]),
                    version,
                    0,
                )
                for fix in fixes
            ],
            column_names=(
                "game_id",
                "id",
                "from_environment",
                "to_environment",
                "app_version",
                "build",
                "note",
                "created_at",
                "row_version",
                "is_deleted",
            ),
        )
    if sessions:
        writer.insert(
            "session_environments",
            [(game_id, session_id, environment, version) for session_id, environment in sessions],
            column_names=("game_id", "session_id", "environment", "row_version"),
        )
    return len(rows)


def micros(moment):
    return (moment - _EPOCH) // timedelta(microseconds=1)


@contextmanager
def module_clickhouse(server, tmp_path):
    """A ClickHouse connection with its own database, for a whole test module (the conftest
    fixture makes one per test)."""
    from conftest import _APP_PASSWORD, _QUERY_MEMORY, _READ_PASSWORD

    url, port = server
    settings = Settings(
        data_dir=tmp_path,
        clickhouse_url=url,
        clickhouse_password=_APP_PASSWORD,
        clickhouse_read_password=_READ_PASSWORD,
        clickhouse_database=f"test_{uuid4().hex}",
        query_seconds=60,
        query_memory=_QUERY_MEMORY // 2,
    )
    try:
        with ch.connect(settings) as connection:
            yield connection
    finally:
        with clickhouse_connect.get_client(
            host="127.0.0.1",
            port=port,
            dedicated_pool=True,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
        ) as writer:
            writer.command(f"DROP DATABASE IF EXISTS {settings.clickhouse_database} SYNC")
