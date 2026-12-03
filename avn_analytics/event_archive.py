"""Immutable Parquet parts and archive-aware raw reads."""

import json
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import analytics, readbudget
from .archive_format import ArchiveDamaged as ArchiveDamaged
from .archive_format import ArchiveError as ArchiveError
from .archive_format import ArchiveMissing as ArchiveMissing
from .archive_format import ArchiveTimeout as ArchiveTimeout
from .archive_format import digest as digest
from .archive_format import encode as encode
from .archive_format import part_path as part_path

EVENT_COLUMNS = "event_id, name, client_ts, server_ts, payload"
ARCHIVE_NOTE = "Older events are archived and the archive is not reachable."
IO_SECONDS = 5.0
# Writing, syncing and re-reading a part of up to 8 MB on a USB disk or network mount.
PREPARE_SECONDS = 15.0
READ_SECONDS_WITHOUT_BUDGET = 60.0
TIMEOUT_NOTE = "Older events are archived. Reading the archive timed out."
DAMAGED_NOTE = "Older events are archived. An archive part is damaged."
_stuck = []
_lock = threading.Lock()


def root(settings):
    return Path(settings.archive_dir).expanduser() if settings.archive_dir else None


@contextmanager
def call(storage, action, *, seconds=IO_SECONDS, interrupt=lambda: False, **arguments):
    """Run archive filesystem work in a killable subprocess, using only local files here.

    A hard NFS mount can leave a killed process in kernel wait. Do not wait for it after
    the deadline or start more archive operations while one such process is outstanding.
    """
    directory = root(storage.settings)
    if directory is None:
        raise ArchiveMissing("AVN_ARCHIVE_DIR is unset")
    with _lock:
        _stuck[:] = [process for process in _stuck if process.poll() is None]
        if _stuck:
            raise ArchiveTimeout("Archive I/O is still waiting after a timeout")
    local = storage.root / "exports"
    with (
        tempfile.TemporaryFile(dir=local, mode="w+t", encoding="utf-8") as request,
        tempfile.TemporaryFile(dir=local, mode="w+t", encoding="utf-8") as result,
        tempfile.TemporaryFile(dir=local, mode="w+t", encoding="utf-8") as errors,
    ):
        json.dump({"directory": str(directory), "action": action, **arguments}, request)
        request.seek(0)
        process = subprocess.Popen(
            [sys.executable, "-m", "avn_analytics.archive_io"],
            stdin=request,
            stdout=result,
            stderr=errors,
        )
        began = time.monotonic()
        budget = readbudget.current()
        if seconds is None:
            deadline = (
                budget.deadline - min(1.0, max(0.0, (budget.deadline - began) / 5))
                if budget and budget.deadline is not None
                else began + READ_SECONDS_WITHOUT_BUDGET
            )
        else:
            deadline = began + seconds
        try:
            while process.poll() is None:
                budget = readbudget.current()
                if time.monotonic() >= deadline or interrupt() or (budget and budget.spent()):
                    raise ArchiveTimeout("Archive I/O timed out or was interrupted")
                try:
                    process.wait(timeout=min(0.1, max(0, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                with _lock:
                    _stuck.append(process)
        if process.returncode:
            errors.seek(0)
            try:
                failure = json.loads(errors.readline(1024))
            except ValueError:
                raise ArchiveError("Archive I/O process failed") from None
            error = (
                ArchiveDamaged
                if failure.get("damaged")
                else ArchiveMissing
                if failure["missing"]
                else ArchiveError
            )
            raise error(failure["reason"])
        result.seek(0)
        yield result


def _catalog(connection, start, end, basis, player):
    if not analytics._exists(connection, "retention_parts"):
        return []
    time_column = "server" if basis == "server_ts" else "client"
    terms, args = ["deleted > 0"], []
    if start is not None:
        terms.append(f"max_{time_column} >= ?")
        args.append(start)
    if end is not None:
        terms.append(f"min_{time_column} < ?")
        args.append(end)
    if player is not None:
        terms.append("checksum IN (SELECT checksum FROM retention_part_players WHERE player=?)")
        args.append(player)
    return [
        dict(row)
        for row in connection.execute(
            f"""SELECT month, checksum, row_count, deleted FROM retention_parts
                WHERE {" AND ".join(terms)} ORDER BY checksum""",
            args,
        )
    ]


def stage(storage, connection, game_id, start=None, end=None, *, basis="client_ts", player=None):
    """Read network files before opening a SQLite snapshot, then check its catalog matches."""
    for _ in range(2):
        parts = _catalog(connection, start, end, basis, player)
        try:
            if parts:
                with call(
                    storage,
                    "read",
                    seconds=None,
                    game_id=game_id,
                    parts=parts,
                    start=start,
                    end=end,
                    basis=basis,
                    player=player,
                ) as rows:
                    connection.execute("BEGIN")
                    if parts != _catalog(connection, start, end, basis, player):
                        connection.rollback()
                        continue
                    create_stage(connection)
                    connection.executemany(
                        "INSERT INTO temp.archive_events VALUES (?, ?, ?, ?, ?, ?)",
                        (json.loads(line) for line in readbudget.ticked(rows)),
                    )
                    return True, None
            else:
                connection.execute("BEGIN")
                if not _catalog(connection, start, end, basis, player):
                    return False, None
                connection.rollback()
        except (OSError, ArchiveError) as error:
            if isinstance(error, ArchiveDamaged):
                from .retention import record_problem

                record_problem(storage, game_id, "damaged_part", str(error))
                note = DAMAGED_NOTE
            elif isinstance(error, ArchiveTimeout):
                note = TIMEOUT_NOTE
            else:
                note = ARCHIVE_NOTE
            connection.execute("BEGIN")
            return False, note
    connection.execute("BEGIN")
    return False, "Archive changed during this read. Retry to include older events."


def expose_events(connection):
    connection.execute(f"""CREATE TEMP VIEW events AS
        SELECT {EVENT_COLUMNS} FROM main.events
        UNION ALL SELECT {EVENT_COLUMNS} FROM temp.archive_events""")


def create_stage(connection):
    connection.execute(
        """CREATE TEMP TABLE archive_events (
               fact_id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, name TEXT NOT NULL,
               client_ts TEXT NOT NULL, server_ts TEXT NOT NULL, payload TEXT NOT NULL
           )"""
    )


FACT_COLUMNS = f"id, {analytics.COLUMNS}, client_ts, server_ts, player"


def archived_fact_select():
    values = ", ".join(
        f"{expression.format(row='a')} AS {column}"
        for column, expression in analytics.EXTRACTED.items()
    )
    return f"""SELECT fact_id, {values}, client_ts, server_ts,
               coalesce(json_extract(payload, '$.user_id'), json_extract(payload, '$.device_id'))
        FROM temp.archive_events AS a"""


def expose_facts(connection):
    """Expose the archived rows with exactly the same extraction as the live facts."""
    connection.execute(f"""CREATE TEMP VIEW analytics_facts AS
        SELECT {FACT_COLUMNS} FROM main.analytics_facts
        UNION ALL {archived_fact_select()}""")
