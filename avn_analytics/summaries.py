"""Keep exact derived tables beside the analytics facts.

Define a Summary with its own version, table names and DDL, and an add function for
low_id < id <= high_id. A redo function can also replay touched sessions or other units
through high_id. Register the module in registered(). Store facts as sent and apply mappings
and filters at read time. Read the kept rows and the live tail in one snapshot via reading()
or Summary.read(); fall back to the live path when the cursor is absent or the shape is inexact.
See docs/analytics-pipeline.md for the lifecycle and parity test contract.
"""

import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from . import analytics

log = logging.getLogger(__name__)

CHUNK_ROWS = 20_000  # id span added (or kept rows cleared) per write transaction
REFRESH_ROWS = 100_000  # per request; the rest is counted live
CATCH_UP_ROWS = 20_000  # backlog above which the worker takes a turn
WORKER_ROWS = 200_000  # at most this much work in a turn

Reduce = Callable[[sqlite3.Connection, int, int], None]
Add = Callable[[sqlite3.Connection, int, int], int | None]
Reset = Callable[[sqlite3.Connection, int], int]


@dataclass(frozen=True)
class Summary:
    name: str
    version: int
    tables: tuple[str, ...]
    ddl: str
    add: Add  # may publish a smaller prefix to bound work independent of the ID span
    redo: Reduce | None = None
    reset: Reset | None = None  # optional extra cleanup; remove up to limit, return rows removed
    setting: str | None = None  # boolean Settings field for reads and request-side refresh
    job: str = ""  # worker status label
    chunk_rows: int = CHUNK_ROWS  # a summary may need smaller write transactions
    clear_rows: int | None = None  # cap cleanup of wide summary rows independently

    @property
    def meta_table(self):
        return f"{self.name}_meta"

    @property
    def triggers(self):
        return f"{self.name}_fact_deleted", f"{self.name}_fact_changed"

    def enabled(self, settings):
        return self.setting is None or getattr(settings, self.setting)

    def _meta(self, connection):
        try:
            return dict(connection.execute(f"SELECT key, value FROM {self.meta_table}"))
        except sqlite3.OperationalError as error:
            if str(error) != f"no such table: {self.meta_table}":
                raise
            return {}

    def _set(self, connection, **values):
        connection.executemany(
            f"INSERT INTO {self.meta_table} (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(key, None if value is None else str(value)) for key, value in values.items()],
        )

    def _has_schema(self, connection, meta):
        if meta.get("version") != str(self.version):
            return False
        marks = ",".join("?" * len(self.tables))
        found = connection.execute(
            f"""SELECT count(*) FROM sqlite_master
                WHERE (type='table' AND name IN ({marks}))
                   OR (type='trigger' AND tbl_name=? AND name IN (?, ?))""",
            (*self.tables, analytics.TABLE, *self.triggers),
        ).fetchone()[0]
        return found == len(self.tables) + len(self.triggers)

    def _usable(self, meta, facts):
        return (
            facts.get("ready") == "1"
            and meta.get("stale") != "1"
            # installed_at changes on a fresh install and on a layout swap. ready_at is NOT
            # compared: an audit repair resets and re-sets it, but repairs only add facts above
            # the cursor (read live) or delete and re-insert them (the stale trigger fires), so
            # the kept rows stay exact. facts_ready_at is kept in meta for reporting only.
            and meta.get("facts_installed_at") == facts.get("installed_at")
        )

    def _start(self, connection, facts):
        self._set(
            connection,
            version=self.version,
            through=0,
            stale=0,
            facts_installed_at=facts.get("installed_at"),
            facts_ready_at=facts.get("ready_at"),
            archive_replay=0,
        )

    def _create(self, connection, facts):
        for trigger in self.triggers:
            connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        for table in (*self.tables, self.meta_table):
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        connection.execute(f"CREATE TABLE {self.meta_table} (key TEXT PRIMARY KEY, value TEXT)")
        for statement in analytics._statements(self.ddl):
            connection.execute(statement)
        for action, trigger in zip(("DELETE", "UPDATE"), self.triggers, strict=True):
            connection.execute(f"""CREATE TRIGGER {trigger} AFTER {action} ON main.{analytics.TABLE}
                BEGIN
                    INSERT INTO {self.meta_table} (key, value) VALUES ('stale', '1')
                    ON CONFLICT(key) DO UPDATE SET value='1';
                END""")
        self._start(connection, facts)

    def install(self, connection):
        """Install an empty summary or adopt existing metadata. Rebuilds happen in refresh()."""
        if not analytics._exists(connection, analytics.TABLE):
            return
        analytics._begin(connection)
        meta = self._meta(connection)
        if not meta and not any(analytics._exists(connection, table) for table in self.tables):
            if analytics.archived_fact_id(connection):
                return  # A new summary needs the archived history just as a rebuild does.
            self._create(connection, analytics.read_meta(connection))
        elif "facts_ready_at" not in meta and self._has_schema(connection, meta):
            facts = analytics.read_meta(connection)
            if self._usable(meta, facts):
                self._set(connection, facts_ready_at=facts.get("ready_at"))

    def _clear(self, connection, limit):
        """Clear one batch while readers fall back to the live path."""
        for table in self.tables:
            removed = _clear_table(connection, table, limit)
            if removed:
                return removed
        return self.reset(connection, limit) if self.reset is not None else 0

    def refresh(self, connection, max_rows=REFRESH_ROWS, chunk_rows=None, *, stop=None):
        """Advance under short write locks, atomically publishing rows with their cursor.

        A rebuild clears stale rows in batches before counting facts from zero. The budget
        counts removed summary rows and the span of facts ids processed in this call.
        Use a dedicated writer connection because this method owns its transactions.
        """
        chunk_rows = self.chunk_rows if chunk_rows is None else chunk_rows
        if chunk_rows < 1 or max_rows < 0:
            raise ValueError("Summary budgets require chunk_rows > 0 and max_rows >= 0")
        if not analytics.facts_ready(connection):
            return None
        if connection.in_transaction:
            connection.commit()
        done = 0
        while True:
            connection.execute("BEGIN IMMEDIATE")
            try:
                through, worked = self._refresh_chunk(connection, min(chunk_rows, max_rows - done))
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            done += worked
            if not worked or done >= max_rows or (stop is not None and stop()):
                return through

    def _refresh_chunk(self, connection, limit):
        from .archive_rebuild import overlay

        facts = analytics.read_meta(connection)
        if facts.get("ready") != "1":
            return None, 0
        meta = self._meta(connection)
        has_schema = self._has_schema(connection, meta)
        replay = overlay(connection)
        if meta.get("archive_replay") == "1" and not replay:
            analytics._require_full_history(connection)
        if has_schema and self._usable(meta, facts):
            through = int(meta.get("through") or 0)
            if "facts_ready_at" not in meta:
                self._set(connection, facts_ready_at=facts.get("ready_at"))
        else:
            if not replay:
                analytics._require_full_history(connection)
            if not limit:
                return None, 0
            if meta and meta.get("stale") != "1":
                self._set(connection, stale=1)
            removed = self._clear(connection, min(limit, self.clear_rows or limit))
            if removed:
                return None, removed
            if has_schema:
                self._start(connection, facts)
            else:
                self._create(connection, facts)
            through = 0
            if replay:
                self._set(connection, archive_replay=1)
        upper = min(_newest(connection), through + limit)
        if upper <= through:
            return through, 0
        finished = self.add(connection, through, upper)
        if finished is not None:
            if not through < finished <= upper:
                raise ValueError("Summary add must advance to a cursor within the requested span")
            upper = finished
        if self.redo is not None:
            self.redo(connection, through, upper)
        self._set(
            connection,
            through=upper,
            archive_replay=int(replay and upper < analytics.archived_fact_id(connection)),
        )
        return upper, upper - through

    def current(self, connection):
        """The usable cursor, or None. Call inside the snapshot that reads the rows."""
        meta = self._meta(connection)
        if (
            meta.get("archive_replay") == "1"
            or not self._has_schema(connection, meta)
            or not self._usable(meta, analytics.read_meta(connection))
        ):
            return None
        return int(meta.get("through") or 0)

    def read(self, connection):
        """Read the cursor, kept rows and live facts in a single snapshot."""
        return reading(connection, lambda: self.current(connection))

    def refreshed(self, storage, game_id):
        """Try a bounded catch-up in a writer of its own."""
        if not self.enabled(storage.settings):
            return
        try:
            with storage.connect(storage.game_path(game_id)) as connection:
                connection.isolation_level = None
                self.refresh(connection)
        except (sqlite3.OperationalError, analytics.RestoreRequired) as error:
            log.info("%s not refreshed for %s: %s", self.job or self.name, game_id, error)

    def behind(self, connection):
        """The span of facts ids beyond the usable cursor (all ids if there is no cursor)."""
        with self.read(connection) as through:
            return _newest(connection) - (through or 0)

    def catch_up(self, connection, max_rows=WORKER_ROWS, *, threshold=CATCH_UP_ROWS, stop=None):
        """Rebuild an unusable summary, or catch up a usable cursor above the threshold."""
        if not analytics.facts_ready(connection):
            return False
        with self.read(connection) as through:
            if through is None:
                analytics._require_full_history(connection)
            if through is not None and _newest(connection) - through <= threshold:
                return False
        self.refresh(connection, max_rows=max_rows, stop=stop)
        return True


def _clear_table(connection, table, limit):
    row = connection.execute(
        "SELECT wr FROM pragma_table_list WHERE schema='main' AND name=?", (table,)
    ).fetchone()
    if row is None:
        return 0
    keys = "rowid"
    if row[0]:  # WITHOUT ROWID tables are addressed by their primary key, possibly composite.
        keys = ", ".join(
            '"' + column[0].replace('"', '""') + '"'
            for column in connection.execute(
                "SELECT name FROM pragma_table_info(?, 'main') WHERE pk > 0 ORDER BY pk", (table,)
            )
        )
    return connection.execute(
        f"DELETE FROM main.{table} WHERE ({keys}) IN (SELECT {keys} FROM main.{table} LIMIT ?)",
        (limit,),
    ).rowcount


def _newest(connection):
    return connection.execute(f"SELECT {analytics.fact_id_floor()}").fetchone()[0]


@contextmanager
def reading(connection, cursor, *, keep_temp=False):
    """Yield cursor() and pin its snapshot until the kept rows and live tail have been read.

    An existing transaction belongs to the caller. Otherwise keep successful temp-table writes
    only if requested. A read must finish consuming its rows before leaving this context.
    """
    if connection.in_transaction:
        yield cursor()
        return
    connection.execute("BEGIN")
    try:
        yield cursor()
        if keep_temp:
            connection.commit()
    finally:
        if connection.in_transaction:
            connection.rollback()


def registered():
    """Modules in worker priority order, each exporting SUMMARY and catch_up()."""
    from . import activity, event_days, event_stats, level_rows, player_lifetime

    return (event_stats, activity, player_lifetime, event_days, level_rows)


def install(connection):
    for module in registered():
        module.SUMMARY.install(connection)


TURN_SECONDS = 5.0  # a worker turn on summaries; every chunk inside it is its own short transaction
_turn = 0  # which summary goes first next time, so one long rebuild can't starve the others


def catch_up(connection, set_job, seconds=TURN_SECONDS, *, report_problem=None):
    """Give one backlogged summary this game's worker turn, taking summaries in turn.

    A summary whose catch-up raises is logged and skipped so the others still get turns; an
    interrupt (the worker's control changed) is passed on.
    """
    global _turn
    deadline = time.monotonic() + seconds

    def stop():
        return time.monotonic() >= deadline

    modules = registered()
    # While the next facts layout is being built, the swap will invalidate every cursor
    # (analytics.py drops their triggers and sets a new installed_at), so a long build now is
    # thrown away and only slows the migration and the reads waiting for it. Summaries close
    # to current keep their short tail.
    building_next = analytics._exists(connection, analytics.NEXT)
    for offset in range(len(modules)):
        index = (_turn + offset) % len(modules)
        module = modules[index]
        if building_next and module.SUMMARY.behind(connection) > REFRESH_ROWS:
            continue
        set_job(module.SUMMARY.job or module.SUMMARY.name)
        try:
            worked = module.catch_up(connection, stop=stop)
        except analytics.RestoreRequired as error:
            if report_problem:
                report_problem(module.SUMMARY.name, str(error))
            log.debug("Summary %s is waiting for archived facts", module.SUMMARY.name)
            worked = False
        except sqlite3.OperationalError as error:
            if str(error) == "interrupted":
                raise
            log.warning("summary %s failed: %s", module.SUMMARY.name, type(error).__name__)
            worked = False
        except Exception as error:  # never let one summary block the others
            log.warning("summary %s failed: %s", module.SUMMARY.name, type(error).__name__)
            worked = False
        if worked:
            _turn = index + 1
            return True
    return False
