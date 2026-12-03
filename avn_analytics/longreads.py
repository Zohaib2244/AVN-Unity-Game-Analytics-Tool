"""Log connections that stay open long enough to hold back WAL checkpoints.

It times how long each connection has been open (Storage.connect to close), not how long a read
transaction has held its snapshot: an open connection that is idle between statements is logged
too, although only an open read transaction keeps a checkpoint from resetting the log. The log
says where to look, not that a checkpoint was blocked."""

import logging
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import readbudget

logger = logging.getLogger("avn_analytics.longreads")


@dataclass(eq=False)
class _Open:
    path: str
    origin: str
    started: float
    deadline: float


_pending: set[_Open] = set()
_lock = threading.Condition()
_watcher = None
_INTERNAL = {"longreads.py", "storage.py", "contextlib.py"}


def _opening_stack():
    # Capture names and line numbers, without loading source or retaining frame references.
    frame = sys._getframe(1)
    frames = []
    while frame is not None and len(frames) < 5:
        filename = Path(frame.f_code.co_filename).name
        if filename not in _INTERNAL:
            frames.append(f"{filename}:{frame.f_code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return " > ".join(frames)


def opened(path, seconds):
    """Register a connection for a one-time warning, including while it is still open."""
    if not seconds:
        return None
    global _watcher
    started = time.monotonic()
    entry = _Open(
        Path(path).name, readbudget.what() or _opening_stack(), started, started + seconds
    )
    with _lock:
        _pending.add(entry)
        if _watcher is None:
            _watcher = threading.Thread(target=_watch, name="long-reads", daemon=True)
            _watcher.start()
        _lock.notify()
    return entry


def closed(entry):
    if entry is None:
        return
    with _lock:
        if entry not in _pending:
            return
        _pending.remove(entry)
    now = time.monotonic()
    if now >= entry.deadline:
        _log(entry, now)


def _watch():
    while True:
        with _lock:
            if not _pending:
                _lock.wait()
                continue
            first = min(_pending, key=lambda item: item.deadline)
            now = time.monotonic()
            if now < first.deadline:
                _lock.wait(first.deadline - now)
                continue
            _pending.remove(first)
        _log(first, now)


def _log(entry, now):
    logger.warning(
        "long read: %s open for %.2f s, opened by %s", entry.path, now - entry.started, entry.origin
    )
