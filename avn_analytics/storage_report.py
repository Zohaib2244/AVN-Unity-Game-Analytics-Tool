"""Where each game's disk space goes, and (only when asked) giving back the free pages.

    python -m avn_analytics.storage_report            # read-only: every game
    python -m avn_analytics.storage_report --game ID  # read-only: one game
    python -m avn_analytics.storage_report --game ID --compact --yes
    python -m avn_analytics.storage_report --game ID --slim --compact --yes

The report opens every database read-only and changes nothing: per game, its events, the size
of the database and its write-ahead log, how much of the file is free pages (space SQLite keeps
for reuse after rows are deleted, for instance by retired derived rows or deleted versions), the
bytes per event, and, when this SQLite can tell (the dbstat table), what each table and index
takes.

--compact rewrites one game's database without its free pages (SQLite's VACUUM) so the file
shrinks by that much. It keeps every row: raw events, facts and everything else are copied
as they are. While it runs the game cannot store new events (the SDKs keep them and send them
again later). It took 6.6 s for a 450 MB synthetic game on an SSD; a USB hard disk is several
times slower. It also needs free disk space about the size of the database. It is the owner's
call when to run it; nothing runs it automatically.

--slim rewrites older events' JSON without the event ID, name and the two times, which the
events table keeps as columns (events stored since November 2026 are written that way). A key
is removed only where its value is exactly the column's, so nothing is lost; exports and the
website put them back (storage.full_event). It runs a few thousand events per transaction,
so collection carries on. The space shows as free pages: add --compact to give it back.
"""

import argparse
import json
import sqlite3
import sys
from functools import partial
from pathlib import Path


def _read_only(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _parts(connection):
    """name -> bytes for every table and index, or None if this SQLite has no dbstat."""
    try:
        rows = connection.execute(
            "SELECT name, sum(pgsize) FROM dbstat GROUP BY name ORDER BY 2 DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return {name: size for name, size in rows}


def report(path):
    """One game database's space, read-only."""
    path = Path(path)
    wal = path.with_name(path.name + "-wal")
    connection = _read_only(path)
    try:
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        free = connection.execute("PRAGMA freelist_count").fetchone()[0]
        events = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        parts = _parts(connection)
    finally:
        connection.close()
    file_bytes = path.stat().st_size
    result = {
        "events": events,
        "file_bytes": file_bytes,
        "wal_bytes": wal.stat().st_size if wal.exists() else 0,
        "free_bytes": free * page_size,
        "free_share": round(free / pages, 4) if pages else 0,
        "bytes_per_event": round(pages * page_size / events) if events else None,
    }
    if parts is not None:
        raw = ("events", "sqlite_autoindex_events_1", "events_client_ts", "events_server_ts")
        result["raw_events_bytes"] = sum(parts.get(name, 0) for name in raw)
        derived = ("analytics_facts", "sqlite_autoindex_analytics_facts")
        result["facts_bytes"] = sum(
            size for name, size in parts.items() if name.startswith(derived)
        )
        result["largest"] = dict(list(parts.items())[:12])
    return result


def clickhouse_report(clickhouse, game_id):
    """One game's physical event parts and exact event count; no SQLite files or summaries."""
    from .ch.filters import Binder

    b = Binder()
    game = b.game(game_id)
    (events,) = clickhouse.read(
        f"SELECT count() FROM events WHERE game_id = {game}", b.values, final=True
    ).result_rows[0]
    disk, compressed, uncompressed, parts = clickhouse.read(
        """SELECT sum(bytes_on_disk), sum(data_compressed_bytes),
                  sum(data_uncompressed_bytes), count()
           FROM system.parts WHERE database = currentDatabase() AND table = 'events'
             AND active AND position(partition, {game:String}) > 0""",
        {"game": str(game_id)},
    ).result_rows[0]
    return {
        "events": events,
        "bytes_on_disk": disk,
        "compressed_bytes": compressed,
        "uncompressed_bytes": uncompressed,
        "active_parts": parts,
        "bytes_per_event": round(disk / events) if events else None,
    }


SLIM_ROWS = 5000  # events rewritten per short transaction
# The envelope fields the events table keeps as columns (storage.ENVELOPE_COLUMNS). A key is
# removed only where its value is exactly the column's, so nothing the row says is lost.
SLIM = (
    "UPDATE events SET payload=json_remove(payload, '$.event_id', '$.name', '$.client_ts',"
    " '$.server_ts') WHERE rowid>? AND rowid<=? AND json_valid(payload)"
    " AND json_extract(payload, '$.event_id') IS event_id"
    " AND json_extract(payload, '$.name') IS name"
    " AND json_extract(payload, '$.client_ts') IS client_ts"
    " AND json_extract(payload, '$.server_ts') IS server_ts"
)


def _connect(path):
    connection = sqlite3.connect(path, timeout=30, isolation_level=None)
    connection.execute("PRAGMA journal_size_limit=67108864")
    return connection


def _truncate(connection, on_checkpoint):
    busy, pages, checkpointed = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if on_checkpoint and busy == 0 and pages >= 0 and pages == checkpointed:
        on_checkpoint()


def slim(path, rows=SLIM_ROWS, *, on_checkpoint=None):
    """Stop older events repeating their ID, name and times inside the JSON (they are columns).

    A few thousand events per short transaction, so collection carries on between them; running
    it again carries on (rows already slim no longer match). Returns how many were rewritten."""
    connection = _connect(path)
    rewritten = 0
    try:
        end = connection.execute("SELECT coalesce(max(rowid), 0) FROM events").fetchone()[0]
        for low in range(0, end, rows):
            connection.execute("BEGIN IMMEDIATE")
            try:
                rewritten += connection.execute(SLIM, (low, low + rows)).rowcount
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        _truncate(connection, on_checkpoint)
    finally:
        connection.close()
    return rewritten


def compact(path, *, on_checkpoint=None):
    """VACUUM one database (keeps every row); returns the file size before and after."""
    path = Path(path)
    before = path.stat().st_size
    connection = _connect(path)
    try:
        _truncate(connection, on_checkpoint)
        connection.execute("VACUUM")
        _truncate(connection, on_checkpoint)
    finally:
        connection.close()
    return {"before_bytes": before, "after_bytes": path.stat().st_size}


def enable_incremental_vacuum(path):
    """Configure pointer maps once, with the game's services stopped and WAL drained."""
    connection = _connect(path)
    try:
        if connection.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
            return {"changed": False}
        busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise RuntimeError("Stop the game services before enabling incremental vacuum")
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RuntimeError("Could not leave WAL mode; stop the game services first")
        try:
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("VACUUM")
            if connection.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                raise RuntimeError("SQLite did not enable incremental vacuum")
        finally:
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite did not restore WAL mode after VACUUM")
    finally:
        connection.close()
    return {"changed": True}


def main(arguments=None):
    from . import ch, db_health, retention
    from .config import Settings
    from .storage import Storage

    parser = argparse.ArgumentParser(prog="python -m avn_analytics.storage_report")
    parser.add_argument("--game", help="one game's id (default: every game)")
    parser.add_argument(
        "--slim", action="store_true", help="older events: stop repeating ID, name and times"
    )
    vacuum = parser.add_mutually_exclusive_group()
    vacuum.add_argument("--compact", action="store_true", help="give back free pages (VACUUM)")
    vacuum.add_argument(
        "--enable-incremental-vacuum",
        action="store_true",
        help="with services stopped, lock and rewrite the whole database once (VACUUM)",
    )
    parser.add_argument(
        "--discard-retention-plan",
        action="store_true",
        help="drop a pending retention plan only if it has deleted no events",
    )
    parser.add_argument(
        "--seal-damaged-retention-plan",
        action="store_true",
        help="a pending plan whose part was damaged after deletions: record those events as"
        " lost and plan the rest again",
    )
    parser.add_argument("--yes", action="store_true", help="confirm a database maintenance action")
    options = parser.parse_args(arguments)
    settings = Settings.from_env()
    if settings.clickhouse_url and (
        settings.reads == "clickhouse" or settings.events_store == "clickhouse"
    ):
        if any(
            (
                options.slim,
                options.compact,
                options.enable_incremental_vacuum,
                options.discard_retention_plan,
                options.seal_damaged_retention_plan,
            )
        ):
            print("SQLite maintenance does not apply to ClickHouse events", file=sys.stderr)
            return 2
        with ch.connect(settings, apply_migrations=False) as clickhouse:
            storage = Storage(settings, clickhouse=clickhouse)
            games = [game for game in storage.list_games() if options.game in (None, game["id"])]
            for game in games:
                print(
                    json.dumps(
                        {
                            "game": game["id"],
                            "name": game["name"],
                            "platform": game["platform"],
                            **clickhouse_report(clickhouse, game["id"]),
                        }
                    )
                )
        return 0 if games else 1
    root = settings.data_dir
    registry = root / "registry.sqlite3"
    if settings.records_store == "clickhouse":
        with ch.connect(settings, apply_migrations=False) as clickhouse:
            games = [
                (row["id"], row["name"], row["platform"])
                for row in Storage(settings, clickhouse=clickhouse).list_games()
            ]
    else:
        if not registry.is_file():
            print("Registry not found; this reads an existing installation only", file=sys.stderr)
            return 1
        connection = _read_only(registry)
        try:
            games = connection.execute(
                "SELECT id, name, platform FROM games ORDER BY name"
            ).fetchall()
        finally:
            connection.close()
    games = [game for game in games if options.game in (None, game[0])]
    if (
        options.compact
        or options.slim
        or options.enable_incremental_vacuum
        or options.discard_retention_plan
        or options.seal_damaged_retention_plan
    ):
        if not options.game or not options.yes:
            print("Database maintenance needs one --game and --yes", file=sys.stderr)
            return 2
    storage = Storage(settings) if options.slim or options.compact else None
    for game_id, name, platform in games:
        path = root / "games" / f"{game_id}.sqlite3"
        if not path.is_file():
            continue
        line = {"game": game_id, "name": name, "platform": platform, **report(path)}
        if storage is not None:
            on_checkpoint = partial(db_health.record_checkpoint, storage, game_id)
            if options.slim:
                line["slimmed_events"] = slim(path, on_checkpoint=on_checkpoint)
            if options.compact:
                line["compacted"] = compact(path, on_checkpoint=on_checkpoint)
        if options.enable_incremental_vacuum:
            line["incremental_vacuum"] = enable_incremental_vacuum(path)
        if options.discard_retention_plan:
            line["discarded_retention_plan"] = retention.discard_pending(Storage(settings), game_id)
        if options.seal_damaged_retention_plan:
            line["sealed_damaged_retention_plan"] = retention.seal_damaged_pending(
                Storage(settings), game_id
            )
        print(json.dumps(line))
    return 0 if games else 1


if __name__ == "__main__":
    sys.exit(main())
