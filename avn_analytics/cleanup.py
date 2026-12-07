"""Deleting the events an app version sent, for builds nobody needs any more.

The owner picks versions on Game settings → Data and types the bundle ID. Removal walks events in
short rowid windows, each its own transaction, so collection keeps writing between them; every
window removes an event and its facts together, so the facts audit (two counts) stays equal.

Freed pages stay in the file and new events reuse them, so the file stops growing rather than
shrinking.
"""

import logging
import threading

from fastapi import HTTPException

from . import activity, analytics, summaries

logger = logging.getLogger(__name__)

WINDOW = 20_000  # event rowids looked at per transaction
VERSION = "json_extract(payload, '$.app_version')"
_running = {}  # game id -> the versions being deleted, while a deletion runs
_lock = threading.Lock()


def _require_unarchived(connection):
    if connection.execute("SELECT 1 FROM retention_parts LIMIT 1").fetchone():
        from .retention import RESTORE_REQUIRED

        raise HTTPException(409, RESTORE_REQUIRED)


def versions(storage, game_id):
    """Each app version the game has events from, newest first, and what a deletion would take."""
    storage.get_game(game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        ready = analytics.facts_ready(connection)
        with summaries.reading(
            connection,
            lambda: (
                activity.current(connection)
                if ready and activity.SUMMARY.enabled(storage.settings)
                else None
            ),
        ) as through:
            if through:
                table, args = activity.history(through)
                count, first, last = "sum(events)", "first_ts", "last_ts"
            else:
                table, args = ("analytics_facts" if ready else "events"), ()
                count, first, last = "count(*)", "client_ts", "client_ts"
            version, player = "app_version", "player"
            if not ready:
                version = VERSION
                player = (
                    "coalesce(json_extract(payload,'$.user_id'),"
                    "json_extract(payload,'$.device_id'))"
                )
            rows = connection.execute(
                f"""SELECT CAST({version} AS TEXT) AS app_version, {count} AS events,
                           count(DISTINCT {player}) AS players,
                           min({first}) AS first_seen, max({last}) AS last_seen
                    FROM {table} WHERE {version} IS NOT NULL GROUP BY 1""",
                args,
            ).fetchall()
    return versions_answer(game_id, [dict(row) for row in rows])


def versions_answer(game_id, rows):
    """The version list: its rows (app_version, events, players, first_seen, last_seen) and the
    versions being deleted now."""
    with _lock:
        deleting = sorted(_running.get(game_id, ()))
    return {"versions": rows, "deleting": deleting}


def start(storage, game_id, chosen, confirm, done=None, *, clickhouse=None):
    """Check the request and delete in a background thread; returns at once."""
    game = storage.get_game(game_id)
    if confirm != game["bundle_id"]:
        raise HTTPException(400, "Type the game's bundle ID to confirm deletion")
    chosen = sorted({version for version in chosen if version})
    if not chosen:
        raise HTTPException(400, "Choose at least one version")
    if storage.settings.events_store != "clickhouse":
        with storage.connect(storage.game_path(game_id)) as connection:
            _require_unarchived(connection)
    with _lock:
        if game_id in _running:
            raise HTTPException(409, "Already deleting events for this game")
        _running[game_id] = set(chosen)

    def run():
        try:
            removed = delete(storage, game_id, chosen, clickhouse=clickhouse)
            if done:
                done(removed)
        except Exception:
            logger.exception("deleting versions of game %s failed", game_id)
        finally:
            with _lock:
                _running.pop(game_id, None)

    threading.Thread(target=run, name=f"delete-versions-{game_id}", daemon=True).start()
    return {"status": "deleting", "versions": chosen}


def delete(storage, game_id, chosen, *, clickhouse=None):
    """Remove these versions' events and their facts, a window at a time; returns the count."""
    if clickhouse is not None:
        from .ch.filters import Binder

        b = Binder()
        where = f"game_id = {b.game(game_id)} AND app_version IN {b.texts(chosen)}"
        count = clickhouse.read(
            f"SELECT count() FROM events WHERE {where}", b.values, final=True
        ).result_rows[0][0]
        # Wait for the mutation so a completed deletion cannot keep serving the old version.
        clickhouse.writer.command(
            f"ALTER TABLE events DELETE WHERE {where}",
            parameters=b.values,
            settings={"mutations_sync": 2},
        )
        clickhouse.writer.command(
            f"ALTER TABLE ingest_tally DELETE WHERE {where}",
            parameters=b.values,
            settings={"mutations_sync": 2},
        )
        if storage.settings.events_store == "clickhouse":
            storage.reads.clear()
            storage.scans.clear()
            return count
    if storage.settings.events_store == "clickhouse":
        raise RuntimeError("ClickHouse is not configured for event deletion")
    marks = ",".join("?" * len(chosen))
    removed = 0
    with storage.connect(storage.game_path(game_id)) as connection:
        end = connection.execute("SELECT coalesce(max(rowid),0) FROM events").fetchone()[0]
        for low in range(0, end, WINDOW):
            connection.execute("BEGIN IMMEDIATE")
            try:
                _require_unarchived(connection)
                ids = [
                    row[0]
                    for row in connection.execute(
                        f"SELECT event_id FROM events WHERE rowid>? AND rowid<=? "
                        f"AND CAST({VERSION} AS TEXT) IN ({marks})",
                        (low, low + WINDOW, *chosen),
                    )
                ]
                if ids:
                    found = ",".join("?" * len(ids))
                    connection.execute(f"DELETE FROM events WHERE event_id IN ({found})", ids)
                    # Both facts tables while a layout migration builds the next one.
                    analytics.delete_facts(connection, f"event_id IN ({found})", ids)
                    removed += len(ids)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(f"DELETE FROM ingest_tally WHERE app_version IN ({marks})", chosen)
        connection.commit()
    storage.reads.clear()
    storage.scans.clear()
    return removed
