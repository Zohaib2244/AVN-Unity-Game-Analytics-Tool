"""Keeps each database's write-ahead log (the `-wal` file) from growing without end.

SQLite can only reset the log when no reader holds an old snapshot and nobody writes at that
moment. A worker that runs turn after turn, plus page reads, can leave no such gap, and the log
then grows for as long as that lasts (one game's 14 GB file once had a 31 GB log, docs/scale/
PLAN.md). `PRAGMA journal_size_limit` only shrinks a log after a reset, so it does not help.

The worker calls `Guard.between_turns` after a piece of work, with none of its own connections
open. For each database that is due (every AVN_WAL_CHECKPOINT_SECONDS, or as soon as the `-wal`
is over AVN_WAL_CHECKPOINT_MB) it first runs `wal_checkpoint(PASSIVE)`, which copies the log into
the database without blocking writers, again and again while that makes progress (for up to
PASSIVE_SECONDS). Only when few frames are left to copy (RESTART_PAGES) does it run
`wal_checkpoint(RESTART)` with a short busy timeout, then `TRUNCATE` to give the file back:
those two hold the write lock while they copy, and ingest waits at most a few seconds for it, so
they must never copy a large log. When a reader is in the way it logs (busy, pages) and tries
again later: 5 s after the first blocked try, twice as long after each further one, up to a
minute, and at once again after a success. After a TRUNCATE that got through,
`on_truncated(path)` is called (the worker records it for the Status page,
db_health.record_checkpoint).
"""

import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

logger = logging.getLogger("avn_analytics.walguard")

BUSY_MS = 250  # how long a checkpoint waits for readers before reporting busy
RETRY_SECONDS = 5.0  # first wait after a blocked checkpoint; doubles while it stays blocked
MAX_RETRY_SECONDS = 60.0
PASSIVE_SECONDS = 2.0  # how long passive copying may go on in one call
# RESTART and TRUNCATE hold the write lock while they copy what is left of the log: only start
# them when at most this many frames (pages) remain, so a writer waits milliseconds, not minutes.
RESTART_PAGES = 1000


def wal_bytes(path):
    try:
        return Path(f"{path}-wal").stat().st_size
    except OSError:
        return 0


def checkpoint(path):
    """PASSIVE while it makes progress, then RESTART and TRUNCATE if few frames are left.
    Returns (busy, pages_in_log, checkpointed); busy is 1 when a reader or writer kept it from
    finishing (nothing is lost, the log stays), so busy 0 means the TRUNCATE got through too."""
    # Open only an existing database. The short busy timeout applies to every operation here.
    uri = Path(path).absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_MS / 1000)) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        began = time.monotonic()
        busy, pages, done = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        while pages - done > RESTART_PAGES and time.monotonic() - began < PASSIVE_SECONDS:
            again = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            moved = again[2] > done or again[1] < pages  # copied more, or the log started over
            busy, pages, done = again
            if not moved:
                break  # a reader's snapshot or a writer is in the way: try again later
        if pages - done > RESTART_PAGES:
            return 1, pages, done
        busy, pages, done = connection.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
        if not busy:
            truncated = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if truncated[0]:
                return truncated
    return busy, pages, done


class Guard:
    def __init__(self, storage, clock=time.monotonic, on_truncated=None):
        self.storage = storage
        self.clock = clock
        self.on_truncated = on_truncated
        self._last = {}  # path -> clock time of the last try
        self._blocked = {}  # path -> seconds to wait, while its last try was busy
        self._jobs = {}

    def note_job(self, path, job):
        self._jobs[path] = job

    def due(self, path):
        settings = self.storage.settings
        now = self.clock()
        last = self._last.get(path)
        if last is None:
            self._last[path] = last = now  # a first look a full period after the worker starts
        waited = now - last
        if path in self._blocked:
            return waited >= self._blocked[path]
        if waited >= settings.wal_checkpoint_seconds:
            return True
        return wal_bytes(path) > settings.wal_checkpoint_mb * 1024 * 1024

    def run(self, path):
        """Checkpoint one database now. Never raises: a busy or failing database is logged."""
        size = wal_bytes(path)
        try:
            busy, pages, done = checkpoint(path)
        except sqlite3.Error as error:
            logger.warning("wal: %s checkpoint failed (%s)", Path(path).name, type(error).__name__)
            self._block(path)
            return None
        finally:
            self._last[path] = self.clock()
        if busy:
            wait = self._block(path)
            logger.warning(
                "wal: %s checkpoint blocked by a reader or writer (busy=%s, log pages=%s, "
                "checkpointed=%s, -wal %.0f MiB, last worker job=%s, next try in %.0f s)",
                Path(path).name,
                busy,
                pages,
                done,
                size / 1048576,
                self._jobs.get(path, "unknown"),
                wait,
            )
        else:
            self._blocked.pop(path, None)
            if self.on_truncated is not None:
                try:
                    self.on_truncated(path)
                except sqlite3.Error as error:
                    logger.warning(
                        "wal: %s checkpoint not recorded (%s)",
                        Path(path).name,
                        type(error).__name__,
                    )
            if size > self.storage.settings.wal_checkpoint_mb * 1024 * 1024:
                logger.info(
                    "wal: %s truncated (was %.0f MiB, %s pages)",
                    Path(path).name,
                    size / 1048576,
                    pages,
                )
        return busy, pages, done

    def _block(self, path):
        """Wait longer after each blocked try in a row; returns the new wait."""
        previous = self._blocked.get(path)
        wait = RETRY_SECONDS if previous is None else min(MAX_RETRY_SECONDS, previous * 2)
        self._blocked[path] = wait
        return wait

    def between_turns(self, paths):
        """Checkpoint whichever of `paths` is due. Call it with no connection of your own open."""
        done = {}
        for path in paths:
            if Path(path).exists() and self.due(path):
                done[path] = self.run(path)
        return done
