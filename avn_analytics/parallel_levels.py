"""Levels scans spread over several processes (AVN_SCAN_PROCESSES).

Working out each player's part of the Levels page (journeys.player_levels) is plain Python and
was the whole cost of a big game's Levels: one core busy, the others idle. Each player's part
depends only on that player's own rows, so the players are split into contiguous slices, the
slices are worked out in a pool of processes, and the caller adds the parts up in player order
exactly as before. The answers are the same; only the wall time changes.

Each slice opens its own read connection. With one process (the default) the scan stays in
the request process.
"""

import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, contextmanager, nullcontext

from . import ch, readbudget

SLICE_PLAYERS = 250  # players per task: small enough to stop soon, big enough to be worth it
MIN_PLAYERS = 1000  # below this the pool costs more than it saves

_pool = None
_pool_size = 0
_pool_lock = threading.Lock()

# Per worker process: the labeler for the last dictionary seen (building one is not free).
_labeler = (None, None)


@contextmanager
def _read_scope():
    # The worker processes get only the reading end. Closing the writing end broadcasts EOF
    # to every slice, including ones still in the executor queue. The executor retains each
    # task's reference to the reading end until it sends a copy to the child.
    reader, writer = multiprocessing.Pipe(duplex=False)
    budget = readbudget.current()
    with writer:
        yield reader, budget.deadline if budget is not None else None, readbudget.what()


class _StopSignal:
    def __init__(self, reader):
        self.reader = reader
        self.next_poll = 0
        self.cancelled = False

    def is_set(self):
        if self.cancelled:
            return True
        now = time.monotonic()
        if now >= self.next_poll:
            self.next_poll = now + 0.05
            self.cancelled = self.reader.poll(0)
        return self.cancelled


@contextmanager
def _child_budget(scope):
    reader, deadline, origin = scope
    with (
        reader,
        readbudget.use(readbudget.Budget(0, _StopSignal(reader), deadline=deadline), origin),
    ):
        readbudget.check()
        yield


def processes(settings):
    return max(1, int(getattr(settings, "scan_processes", 1) or 1))


@contextmanager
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
        pool = _pool
    yield pool


@contextmanager
def _read_connection(settings, path):
    from .storage import Storage

    # SQLite defers closing a connection with outstanding statements. End the transaction
    # explicitly, even if a reducer failed or a reader was interrupted.
    records = (
        ch.connect(settings, apply_migrations=False)
        if settings.records_store == "clickhouse"
        else nullcontext(None)
    )
    with (
        records as clickhouse,
        Storage(settings, clickhouse=clickhouse).connect(path) as connection,
    ):
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            connection.set_progress_handler(None, 0)
            connection.rollback()


def _reader(definitions, defer_details):
    from . import journeys, stories

    global _labeler
    digest = json.dumps(definitions, sort_keys=True, default=str)
    if _labeler[0] != digest:
        _labeler = (digest, stories.Labeler(definitions))
    return journeys._Reader(_labeler[1], defer_details=defer_details)


def _slice(task, budget):
    """One slice of players: [(player, rows read, part or None)] in player order."""
    (settings, path, players, parts, definitions, limits) = task
    with _child_budget(budget), _read_connection(settings, path) as connection:
        reader = _reader(definitions, defer_details=True)
        return _players(connection, players, parts, reader, limits)


def _players(connection, players, parts, reader, limits):
    """The parts of these players. A batch over its row or byte allowance is split in halves
    here, in the pool, down to single players, who get the larger solo allowance. Each
    player's part does not depend on the batch it was read in."""
    from . import journeys

    start, end, filters, scope = parts
    max_rows, max_bytes, solo_rows, solo_bytes = limits
    alone = len(players) == 1
    found = []
    rows = journeys.player_rows(
        connection,
        players,
        start,
        end,
        filters,
        max_rows=solo_rows if alone and solo_rows else max_rows,
        max_bytes=solo_bytes if alone and solo_bytes else max_bytes,
    )
    try:
        with closing(rows):
            for player, events in rows:
                readbudget.check()
                counted = journeys.counted_rows(player, events, scope, filters)
                part = journeys.player_levels(*counted, scope, start, reader) if counted else None
                found.append((player, len(events), part))
    except journeys.BatchTooBig:
        if alone:
            raise
        half = len(players) // 2
        return _players(connection, players[:half], parts, reader, limits) + _players(
            connection, players[half:], parts, reader, limits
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
    check=None,
    slice_players=None,
    max_rows=None,
    max_bytes=None,
    solo_rows=None,
    solo_bytes=None,
):
    """Yield (player, rows read, part) for these players in player order, computed in the pool.

    The part is the player’s live Levels result, or None if they do not count.
    check is called while waiting; whatever it raises stops the scan (queued slices are dropped).
    """
    size = processes(storage.settings)
    tasks = [
        (
            storage.settings,
            str(path),
            chunk,
            parts,
            definitions,
            (max_rows, max_bytes, solo_rows, solo_bytes),
        )
        for chunk in _slices(list(players), slice_players or SLICE_PLAYERS)
    ]
    # Keep at most a few slices per process in flight, so a stopped scan leaves little behind
    # and finished slices waiting to be added up stay few.
    ahead = 3 * size
    futures = []
    verify = check or readbudget.check
    try:
        with _executor(size) as pool, _read_scope() as budget:
            verify()
            for task in tasks[:ahead]:
                futures.append(pool.submit(_slice, task, budget))
            for index in range(len(tasks)):
                found = _result(futures[index], verify)
                if len(futures) < len(tasks):
                    futures.append(pool.submit(_slice, tasks[len(futures)], budget))
                futures[index] = None
                yield from readbudget.ticked(found)
    finally:
        for future in futures:
            if future is not None:
                future.cancel()


def _result(future, check):
    while True:
        check()
        try:
            result = future.result(timeout=0.1)
        except FutureTimeout:
            if future.done():  # the task itself raised a TimeoutError
                result = future.result()
            else:
                continue
        check()
        return result


def wanted(storage, count):
    """Whether a scan of this many players should use the pool."""
    return processes(storage.settings) > 1 and count >= MIN_PLAYERS


def warm(storage):
    """Start the pool's processes ahead of the first big scan (they take a moment to start)."""
    if processes(storage.settings) <= 1:
        return
    size = processes(storage.settings)
    began = time.monotonic()
    with _executor(size) as pool:
        futures = [pool.submit(os.getpid) for _ in range(size)]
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


def _partition(task, budget):
    settings, path, sql, args, prepare = task
    from . import insights

    with _child_budget(budget), _read_connection(settings, path) as connection:
        getattr(insights, prepare)(connection)
        with closing(connection.execute(sql, args)) as rows:
            return [dict(row) for row in readbudget.ticked(rows)]


def grouped_rows(storage, path, make_sql, args, prepare, check=None):
    """Every row of make_sql(index, count) for each partition, computed in the pool.

    prepare names a function in insights that registers the SQL functions the query uses."""
    count = processes(storage.settings)
    futures = []
    verify = check or readbudget.check
    rows = []
    try:
        with _executor(count) as pool, _read_scope() as budget:
            verify()
            for index in range(count):
                task = (storage.settings, str(path), make_sql(index, count), args, prepare)
                futures.append(pool.submit(_partition, task, budget))
            for future in futures:
                rows.extend(_result(future, verify))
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
