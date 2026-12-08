"""Deleting the events an app version sent, for builds nobody needs any more.

The owner picks versions on Game settings → Data and types the bundle ID. The deletion runs in a
background thread as one ClickHouse mutation on `events` (and the version's `ingest_tally`
rows), waited for so a finished deletion never keeps serving the old version. Collection keeps
writing meanwhile.
"""

import logging
import threading

from fastapi import HTTPException

logger = logging.getLogger(__name__)

_running = {}  # game id -> the versions being deleted, while a deletion runs
_lock = threading.Lock()


def versions_answer(game_id, rows):
    """The version list: its rows (app_version, events, players, first_seen, last_seen) and the
    versions being deleted now."""
    with _lock:
        deleting = sorted(_running.get(game_id, ()))
    return {"versions": rows, "deleting": deleting}


def start(storage, game_id, chosen, confirm, done=None, *, clickhouse, finished=None):
    """Check the request and delete in a background thread; returns at once."""
    game = storage.get_game(game_id)
    if confirm != game["bundle_id"]:
        raise HTTPException(400, "Type the game's bundle ID to confirm deletion")
    chosen = sorted({version for version in chosen if version})
    if not chosen:
        raise HTTPException(400, "Choose at least one version")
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
            try:
                # Even a failed deletion may have changed one of the two tables.
                if finished:
                    finished()
            finally:
                with _lock:
                    _running.pop(game_id, None)

    threading.Thread(target=run, name=f"delete-versions-{game_id}", daemon=True).start()
    return {"status": "deleting", "versions": chosen}


def delete(storage, game_id, chosen, *, clickhouse):
    """Remove these versions' events and their tally rows; returns how many events went."""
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
    return count
