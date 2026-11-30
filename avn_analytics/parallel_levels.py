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
    from .storage import Storage

    (settings, path, players, parts, definitions, mode, limits) = task
    reader = _reader(definitions, defer_details=mode == "live")
    with Storage(settings).connect(path) as connection:
        connection.execute("BEGIN")
        return _players(connection, players, parts, reader, mode, limits)


def _players(connection, players, parts, reader, mode, limits):
    """The parts of these players. A batch over its row or byte allowance is split in halves
    here, in the pool, down to single players, who get the larger solo allowance (as the
    worker's own batches do); each player's part does not depend on the batch it was read in."""
    from . import journeys, level_views

    start, end, filters, scope, until = parts
    max_rows, max_bytes, solo_rows, solo_bytes = limits
    alone = len(players) == 1
    found = []
    try:
        for player, events in journeys.player_rows(
            connection,
            players,
            start,
            end,
            filters,
            until,
            max_rows=solo_rows if alone and solo_rows else max_rows,
            max_bytes=solo_bytes if alone and solo_bytes else max_bytes,
        ):
            counted = journeys.counted_rows(player, events, scope, filters)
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
    except journeys.BatchTooBig:
        if alone:
            raise
        half = len(players) // 2
        return _players(connection, players[:half], parts, reader, mode, limits) + _players(
            connection, players[half:], parts, reader, mode, limits
        )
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
    solo_rows=None,
    solo_bytes=None,
):
    """Yield (player, rows read, part) for these players in player order, computed in the pool.

    mode "live": part is player_levels' value (None when the player doesn't count).
    mode "prepared": part is level_views.contribution of it (a worker's stored contribution).
    check is called while waiting; whatever it raises stops the scan (queued slices are dropped).
    """
    pool = _executor(processes(storage.settings))
    tasks = [
        (
            storage.settings,
            str(path),
            chunk,
            parts,
            definitions,
            mode,
            (max_rows, max_bytes, solo_rows, solo_bytes),
        )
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


# ---- Grouped reads split by player (the Players page)
#
# A query that groups by player can be run as N partitions of the players, each in its own
# process, and the groups put together again: every player's group is in exactly one partition.

PARTITION_EVENTS = 300_000  # a smaller range is quicker in one process


def player_partition(player, count, index):
    """SQL keeping the players of partition `index` of `count` (a stable spread of the ids)."""
    return f"((unicode(substr({player}, -1)) + length({player})) % {int(count)}) = {int(index)}"


def _partition(task):
    settings, path, sql, args, prepare = task
    from . import insights
    from .storage import Storage

    with Storage(settings).connect(path) as connection:
        getattr(insights, prepare)(connection)
        return [dict(row) for row in connection.execute(sql, args)]


def grouped_rows(storage, path, make_sql, args, prepare, check=None):
    """Every row of make_sql(index, count) for each partition, computed in the pool.

    prepare names a function in insights that registers the SQL functions the query uses."""
    count = processes(storage.settings)
    pool = _executor(count)
    futures = [
        pool.submit(
            _partition, (storage.settings, str(path), make_sql(index, count), args, prepare)
        )
        for index in range(count)
    ]
    rows = []
    try:
        for future in futures:
            while True:
                (check or readbudget.check)()
                try:
                    rows.extend(future.result(timeout=0.25))
                    break
                except FutureTimeout:
                    continue
    finally:
        for future in futures:
            future.cancel()
    return rows


def _sqlite_order(value):
    """A Python key that orders non-NULL values as SQLite does: numbers, then text (BINARY),
    then blobs."""
    if isinstance(value, (int, float)):
        return (0, value)
    if isinstance(value, str):
        return (1, value)
    return (2, bytes(value))


def order_like_sqlite(rows, key, descending, then):
    """Sort rows as ORDER BY key IS NULL, key [DESC], then... would; then is a list of
    (column, descending). Stable sorts, last tie-breaker first."""
    for column, down in reversed(then):
        rows.sort(key=lambda row, column=column: _sqlite_order(row[column]), reverse=down)
    present = [row for row in rows if row[key] is not None]
    missing = [row for row in rows if row[key] is None]
    present.sort(key=lambda row: _sqlite_order(row[key]), reverse=descending)
    return present + missing
