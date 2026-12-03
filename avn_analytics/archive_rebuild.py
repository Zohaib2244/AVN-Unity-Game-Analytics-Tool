"""Stage verified archived facts in small turns for summary rebuilds."""

import json
import sqlite3

from . import analytics, event_archive, summaries

BATCH = 512
TABLE = "archive_rebuild_facts"
PARTS = "archive_rebuild_parts"


def active(connection):
    return analytics._exists(connection, TABLE)


def overlay(connection):
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE name='archive_replay_source'"
        ).fetchone()
        is not None
    )


def _start(connection):
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} AS SELECT * FROM analytics_facts LIMIT 0"
    )
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
    connection.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {TABLE}_id ON {TABLE}(id)")
    if "client_us" in columns:
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS {TABLE}_player ON {TABLE}(player,client_us,event_id)"
        )
    connection.execute(f"CREATE INDEX IF NOT EXISTS {TABLE}_session ON {TABLE}(session_id)")
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {PARTS}(checksum TEXT PRIMARY KEY, loaded INTEGER)"
    )


def _clean(connection):
    if not active(connection):
        return False
    if connection.execute(
        f"DELETE FROM {TABLE} WHERE rowid IN (SELECT rowid FROM {TABLE} LIMIT ?)", (BATCH * 8,)
    ).rowcount:
        return True
    connection.execute(f"DROP TABLE {TABLE}")
    connection.execute(f"DROP TABLE {PARTS}")
    return True


def _select_part(connection):
    return connection.execute(
        f"""SELECT p.checksum, p.month, p.deleted, p.row_count, coalesce(done.loaded, 0) AS loaded
            FROM retention_parts AS p LEFT JOIN {PARTS} AS done USING (checksum)
            WHERE p.deleted > coalesce(done.loaded, 0)
            ORDER BY p.month, p.checksum LIMIT 1"""
    ).fetchone()


def _load(storage, game_id, part, interrupt):
    with event_archive.call(
        storage, "replay", game_id=game_id, part=dict(part), limit=BATCH, interrupt=interrupt
    ) as records:
        return [json.loads(line) for line in records]


def _store(connection, part, rows):
    event_archive.create_stage(connection)
    connection.executemany("INSERT INTO temp.archive_events VALUES (?, ?, ?, ?, ?, ?)", rows)
    columns = event_archive.FACT_COLUMNS
    connection.execute(f"INSERT INTO {TABLE} ({columns}) {event_archive.archived_fact_select()}")
    connection.execute(
        f"INSERT INTO {PARTS} VALUES (?, ?)"
        " ON CONFLICT(checksum) DO UPDATE SET loaded=excluded.loaded",
        (part["checksum"], part["loaded"] + len(rows)),
    )


def step(storage, game_id, interrupt):
    """One archive slice, one summary slice, or one cleanup slice per worker turn."""
    from . import retention

    try:
        return _step(storage, game_id, interrupt)
    except sqlite3.OperationalError as error:
        # Another writer holds the game database: give up the turn, as retention.step does.
        if "interrupted" in str(error) or not retention.busy(error):
            raise
        return False


def _step(storage, game_id, interrupt):
    from . import retention

    path = storage.game_path(game_id)
    with storage.connect(path, timeout=0.1) as connection:
        if not analytics.archived_fact_id(connection) or not analytics.facts_ready(connection):
            return False
        targets = [
            module.SUMMARY
            for module in summaries.registered()
            if module.SUMMARY.current(connection) is None
        ]
        if not targets:
            return _clean(connection)
        _start(connection)
        part = _select_part(connection)
    if interrupt():
        return False
    if part is not None:
        try:
            rows = _load(storage, game_id, part, interrupt)
            if not rows:
                raise event_archive.ArchiveError("Archive rebuild part had no expected rows")
            with storage.connect(path, timeout=0.1) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.set_progress_handler(interrupt, 1000)
                _store(connection, part, rows)
        except (event_archive.ArchiveError, OSError) as error:
            retention.record_problem(storage, game_id, "summary_rebuild", str(error))
            return False
        retention.record_problem(storage, game_id, "summary_rebuild", None)
        return True
    with storage.connect(path, timeout=0.1) as connection:
        connection.isolation_level = None
        connection.execute(f"CREATE TEMP VIEW archive_replay_source AS SELECT * FROM main.{TABLE}")
        connection.execute(
            f"""CREATE TEMP VIEW analytics_facts AS
                SELECT {event_archive.FACT_COLUMNS} FROM main.analytics_facts
                UNION ALL SELECT {event_archive.FACT_COLUMNS} FROM archive_replay_source"""
        )
        connection.set_progress_handler(interrupt, 1000)
        for summary in targets:
            try:
                summary.refresh(connection, max_rows=min(summary.chunk_rows, 1024), stop=interrupt)
            except sqlite3.OperationalError as error:
                if retention.busy(error):
                    raise
                retention.record_problem(storage, game_id, summary.name, str(error))
                continue
            retention.record_problem(storage, game_id, summary.name, None)
            retention.record_problem(storage, game_id, "summary_rebuild", None)
            return True
    return False
