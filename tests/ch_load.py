"""Test-only: copy a SQLite test game into ClickHouse, so old and new can be asked the same thing.

`load_game` reads the game's stored events (storage.full_event, the envelope as SQLite keeps it)
and turns each into an `events` row of ch/schema/010_events.sql with the ingest app's own mapping
(`ch.events.row_for`). The read-time interpretation records go along: the dictionary, the
environment fixes, the environment each session declared and the ingest tally.

Nothing here is used by the app.
"""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import clickhouse_connect

from avn_analytics import ch
from avn_analytics.ch.events import EventRow, client_times, row_for
from avn_analytics.config import Settings
from avn_analytics.storage import full_event

COLUMNS = EventRow._fields


def _time(value):
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)


def event_row(event, game_id):
    """An envelope as an `events` row: exactly the ingest app's mapping (ch.events.row_for)."""
    return row_for(event, game_id)


def load_game(clickhouse, storage, game_id, *, version=1):
    """Copy one SQLite game's events and interpretation records into ClickHouse."""
    writer = clickhouse.writer
    with storage.connect(storage.game_path(game_id)) as connection:
        envelopes = [
            {"server_ts": row["server_ts"], **full_event(row)}
            for row in connection.execute(
                "SELECT event_id, name, client_ts, server_ts, payload FROM events ORDER BY rowid"
            )
        ]
        tally = connection.execute("SELECT * FROM ingest_tally").fetchall()
        dictionary = connection.execute("SELECT name, definition FROM dictionary").fetchall()
        fixes = connection.execute("SELECT * FROM environment_fixes").fetchall()
        sessions = connection.execute("SELECT session_id, environment FROM sessions").fetchall()
    # As the ingest app does: client times that are not ISO text are parsed by ClickHouse.
    times = client_times(clickhouse, envelopes)
    rows = [row_for(event, game_id, times[event["client_ts"]]) for event in envelopes]
    for offset in range(0, len(rows), 50_000):
        writer.insert("events", rows[offset : offset + 50_000], column_names=COLUMNS)
    if tally:
        writer.insert(
            "ingest_tally",
            [
                (
                    game_id,
                    date.fromisoformat(row["day"]),
                    row["platform"],
                    row["app_version"],
                    row["delivery"],
                    row["accepted"],
                    row["duplicates"],
                    row["rejected"],
                )
                for row in tally
            ],
            column_names=(
                "game_id",
                "day",
                "platform",
                "app_version",
                "delivery",
                "accepted",
                "duplicates",
                "rejected",
            ),
        )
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


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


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
