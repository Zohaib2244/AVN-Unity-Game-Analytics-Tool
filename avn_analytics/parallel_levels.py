"""Levels scans spread over several processes (AVN_SCAN_PROCESSES).

Working out each player's part of the Levels page (journeys.player_levels) is plain Python and
was the whole cost of a big game's Levels: one core busy, the others idle. Each player's part
depends only on that player's own rows, so the players are split into contiguous slices, the
slices are worked out in a pool of processes, and the caller adds the parts up in player order
exactly as before. The answers are the same; only the wall time changes.

Each slice opens its own read connection. Reads are bounded by the same facts watermark when
the caller has one (prepared answers), so every slice sees the same events. With one process
(the default) nothing here is used.
"""

import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from . import readbudget

SLICE_PLAYERS = 250  # players per task: small enough to stop soon, big enough to be worth it
MIN_PLAYERS = 1000  # below this the pool costs more than it saves

_pool = None
_pool_size = 0
_pool_lock = threading.Lock()

# Per worker process: the labeler for the last dictionary seen (building one is not free).
_labeler = (None, None)


def processes(settings):
    return max(1, int(getattr(settings, "scan_processes", 1) or 1))


def _executor(size):
    global _pool, _pool_size
    with _pool_lock:
        if _pool is None or _pool_size != size:
            if _pool is not None:
                _pool.shutdown(wait=False, cancel_futures=True)
            _pool = ProcessPoolExecutor(
                max_workers=size, mp_context=multiprocessing.get_context("forkserver")
            )
            _pool_size = size
        return _pool


def _reader(definitions, defer_details):
    from . import journeys, stories

    global _labeler
    digest = json.dumps(definitions, sort_keys=True, default=str)
    if _labeler[0] != digest:
        _labeler = (digest, stories.Labeler(definitions))
    return journeys._Reader(_labeler[1], defer_details=defer_details)


def _slice(task):
    """One slice of players: [(player, rows read, part or None)] in player order."""
    from . import journeys, level_views
    from .storage import Storage

    (settings, path, players, parts, definitions, mode, max_rows, max_bytes) = task
    start, end, filters, scope, until = parts
    reader = _reader(definitions, defer_details=mode == "live")
    storage = Storage(settings)
    found = []
    with storage.connect(path) as connection:
        connection.execute("BEGIN")
        for player, events in journeys.player_rows(
            connection,
            players,
            start,
            end,
            filters,
            until,
            max_rows=max_rows,
            max_bytes=max_bytes,
        ):
            counted = journeys.counted_rows(player, events, scope)
            if mode == "live":
                part = journeys.player_levels(*counted, scope, start, reader) if counted else None
            else:
                if len(events) > journeys.MAX_FUNNEL_EVENTS:
                    raise ValueError("Levels history exceeds the existing event limit")
                value = (
                    journeys.player_levels(*counted, scope, start, reader)
                    if counted
                    else {"progress": {}, "groups": {}, "observed": [], "features": {}}
                )
                part = level_views.contribution(value)
            found.append((player, len(events), part))
    return found


def _slices(players, size):
    return [players[offset : offset + size] for offset in range(0, len(players), size)]


def player_parts(
    storage,
    path,
    players,
    parts,
    definitions,
    *,
    mode="live",
    check=None,
    slice_players=None,
    max_rows=None,
    max_bytes=None,
):
    """Yield (player, rows read, part) for these players in player order, computed in the pool.

    mode "live": part is player_levels' value (None when the player doesn't count).
    mode "prepared": part is level_views.contribution of it (a worker's stored contribution).
    check is called while waiting; whatever it raises stops the scan (queued slices are dropped).
    """
    pool = _executor(processes(storage.settings))
    tasks = [
        (storage.settings, str(path), chunk, parts, definitions, mode, max_rows, max_bytes)
        for chunk in _slices(list(players), slice_players or SLICE_PLAYERS)
    ]
    # Keep at most a few slices per process in flight, so a stopped scan leaves little behind
    # and finished slices waiting to be added up stay few.
    ahead = 3 * processes(storage.settings)
    futures = [pool.submit(_slice, task) for task in tasks[:ahead]]
    submitted = len(futures)
    try:
        for index in range(len(tasks)):
            future = futures[index]
            while True:
                (check or readbudget.check)()
                try:
                    found = future.result(timeout=0.25)
                    break
                except FutureTimeout:
                    continue
            if submitted < len(tasks):
                futures.append(pool.submit(_slice, tasks[submitted]))
                submitted += 1
            futures[index] = None
            yield from found
    finally:
        for future in futures:
            if future is not None:
                future.cancel()


def wanted(storage, count):
    """Whether a scan of this many players should use the pool."""
    return processes(storage.settings) > 1 and count >= MIN_PLAYERS


def warm(storage):
    """Start the pool's processes ahead of the first big scan (they take a moment to start)."""
    if processes(storage.settings) <= 1:
        return
    pool = _executor(processes(storage.settings))
    began = time.monotonic()
    futures = [pool.submit(os.getpid) for _ in range(processes(storage.settings))]
    for future in futures:
        future.result(timeout=max(1.0, 60 - (time.monotonic() - began)))
