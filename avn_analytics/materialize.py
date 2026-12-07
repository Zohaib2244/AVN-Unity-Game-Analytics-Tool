"""The analytics worker: keeps every game's derived analytics data up to date, in the background.

It runs as its own process (Compose service `worker`: `python -m avn_analytics.materialize`), never
inside a web request, so its memory and CPU have their own limits and a slow rebuild never holds
up the dashboards or ingest. Ingest keeps storing events (and their facts) whatever it does.

What it does, one bounded piece at a time, game after game: copy and check older events' facts
(analytics.step), audit facts, and maintain the derived summaries. Between pieces it re-reads
its control so a Stop takes effect at the next cancellation check.

Control and status live in the registry database:

- analytics_worker_control: what an admin asked for (running or stopped) and a revision that goes
  up with every change. Set from the website (PUT /v1/admin/analytics-worker); a new
  installation starts as AVN_ANALYTICS_WORKER_DEFAULT_ENABLED says, and the stored choice wins
  from then on, across restarts and deploys.
- analytics_worker_status: the worker's heartbeat, the control revision it has acted on, what it
  is doing, its backlog, and its last success and last error.

The website shows "stopped" only once the worker has acknowledged the matching Stop and released
its work; a heartbeat older than UNAVAILABLE_SECONDS shows "unavailable", never "stopped".
"""

import json
import logging
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime

from clickhouse_connect.driver.exceptions import Error as ClickHouseError

from . import analytics, summaries
from .ch import QueryStopped
from .ch.records import registry_lock
from .models import timestamp
from .walguard import Guard

logger = logging.getLogger("avn_analytics.worker")

UNAVAILABLE_SECONDS = 15  # a heartbeat older than this: the worker is not running
POLL_SECONDS = 1.0  # how often an idle worker looks at its control and for new work
HEARTBEAT_SECONDS = 2.0
SLICE_SECONDS = 0.5  # the longest piece of work between two looks at the control
AUDIT_SECONDS = 600  # how often each game's facts are counted against its events
PENDING_SECONDS = 5.0  # how often the backlog summary is recomputed
MAX_BACKOFF = 60.0

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS analytics_worker_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    desired TEXT NOT NULL CHECK (desired IN ('running', 'stopped')),
    revision INTEGER NOT NULL,
    changed_at TEXT NOT NULL,
    changed_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS analytics_worker_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    worker TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    acknowledged_revision INTEGER NOT NULL,
    observed TEXT NOT NULL,
    game_id TEXT,
    job TEXT,
    job_started_at TEXT,
    pending TEXT NOT NULL DEFAULT '{}',
    last_success_at TEXT,
    errors TEXT NOT NULL DEFAULT '{}'
);
"""


def install_control(connection, enabled):
    """Create the control tables; a new installation starts as `enabled` says (only once)."""
    connection.executescript(CONTROL_SCHEMA)
    connection.execute("BEGIN IMMEDIATE")
    if "job_started_at" not in {
        row[1] for row in connection.execute("PRAGMA table_info(analytics_worker_status)")
    }:
        connection.execute("ALTER TABLE analytics_worker_status ADD COLUMN job_started_at TEXT")
    connection.execute(
        "INSERT OR IGNORE INTO analytics_worker_control (id, desired, revision, changed_at,"
        " changed_by) VALUES (1, ?, 1, ?, 'installation default')",
        ("running" if enabled else "stopped", timestamp()),
    )


def read_control(connection):
    return dict(connection.execute("SELECT * FROM analytics_worker_control WHERE id=1").fetchone())


def _record_default(storage):
    enabled = storage.settings.analytics_worker_default_enabled
    return {
        "id": 1,
        "desired": "running" if enabled else "stopped",
        "revision": 1,
        "changed_at": timestamp(),
        "changed_by": "installation default",
    }


def install_record_control(storage):
    with registry_lock:
        if not storage.records.one("analytics_worker_control", id=1):
            storage.records.write("analytics_worker_control", [_record_default(storage)])


def current_control(storage):
    if records := storage.records:
        return records.one("analytics_worker_control", id=1) or _record_default(storage)
    with storage.connect(storage.root / "registry.sqlite3") as connection:
        return read_control(connection)


def status_rows(storage):
    if records := storage.records:
        return current_control(storage), records.one("analytics_worker_status", id=1)
    with storage.connect(storage.root / "registry.sqlite3") as connection:
        control = read_control(connection)
        status = connection.execute("SELECT * FROM analytics_worker_status WHERE id=1").fetchone()
    return control, status


def set_desired(storage, desired, actor):
    """Ask the worker to run or stop. Asking for what is already asked changes nothing."""
    if desired not in ("running", "stopped"):
        raise ValueError("desired must be running or stopped")
    if records := storage.records:
        with registry_lock:
            control = current_control(storage)
            changed = control["desired"] != desired
            if changed:
                control.update(
                    desired=desired,
                    revision=control["revision"] + 1,
                    changed_at=timestamp(),
                    changed_by=actor,
                )
                records.write("analytics_worker_control", [control])
            return {**control, "changed": changed}
    with storage.connect(storage.root / "registry.sqlite3") as connection:
        connection.execute("BEGIN IMMEDIATE")
        control = read_control(connection)
        if control["desired"] != desired:
            connection.execute(
                "UPDATE analytics_worker_control SET desired=?, revision=revision+1,"
                " changed_at=?, changed_by=? WHERE id=1",
                (desired, timestamp(), actor),
            )
            control = read_control(connection)
            control["changed"] = True
        else:
            control["changed"] = False
    return control


def _age(stamp, now):
    if not stamp:
        return None
    return max(0.0, (now - datetime.fromisoformat(stamp)).total_seconds())


def worker_state(control, status, now):
    heartbeat = _age(status["heartbeat_at"], now) if status else None
    alive = heartbeat is not None and heartbeat <= UNAVAILABLE_SECONDS
    if status and status["observed"] == "exited":
        alive = False
    if not alive:
        return "unavailable"
    if control["desired"] == "stopped":
        acknowledged = status["acknowledged_revision"] >= control["revision"]
        return "stopped" if acknowledged and status["observed"] == "stopped" else "stopping"
    if status["acknowledged_revision"] < control["revision"] or status["observed"] == "starting":
        return "starting"
    return "catching_up" if status["observed"] == "catching_up" else "running"


def _clickhouse_events(storage):
    """SQLite facts and summaries have no worker lifecycle for a ClickHouse event store."""
    return storage.clickhouse is not None and storage.settings.events_store == "clickhouse"


def describe(storage, now=None):
    """What the website shows an admin: the requested state, the worker's, and its work."""
    now = now or datetime.now(UTC)
    control, status = status_rows(storage)
    heartbeat = _age(status["heartbeat_at"], now) if status else None
    state = worker_state(control, status, now)
    names = {game["id"]: game["name"] for game in storage.list_games()}
    # A game's problem stays shown until that game's work succeeds again, whatever the others do.
    errors = sorted(
        (
            {"game_id": game_id, "game": names.get(game_id), **problem}
            for game_id, problem in (json.loads(status["errors"]) if status else {}).items()
        ),
        key=lambda item: item["at"],
        reverse=True,
    )
    games = []
    for game_id, name in names.items() if not _clickhouse_events(storage) else []:
        path = storage.game_path(game_id)
        if not path.exists():
            continue
        with storage.connect(path) as connection:
            games.append({"id": game_id, "name": name, "facts": analytics.progress(connection)})
    return {
        "desired": control["desired"],
        "revision": control["revision"],
        "changed_at": control["changed_at"],
        "changed_by": control["changed_by"],
        "state": state,
        "worker": {
            "heartbeat_at": status["heartbeat_at"],
            "heartbeat_age_seconds": round(heartbeat, 1),
            "started_at": status["started_at"],
            "acknowledged_revision": status["acknowledged_revision"],
            "observed": status["observed"],
            "game_id": status["game_id"],
            "game": names.get(status["game_id"]),
            "job": status["job"],
        }
        if status
        else None,
        "last_success_at": status["last_success_at"] if status else None,
        "error": errors[0] if errors else None,
        "errors": errors,
        "pending": {
            key: value
            for key, value in (json.loads(status["pending"]) if status else {}).items()
            if key in ("waiting", "facts_remaining")
        },
        "games": games,
        "read_mode": storage.settings.analytics_read_mode,
    }


# Drop children before their parents so foreign-key cascades cannot delete an entire view.
_RETIRED_TABLES = (
    "analytics_level_groups",
    "analytics_level_players",
    "analytics_level_staging",
    "analytics_group_tokens",
    "analytics_parts",
    "analytics_queue",
    "analytics_views",
)
_RETIRE_SECONDS = 0.1
_RETIRE_CHILD_ROWS = 5000
_RETIRE_VIEW_ROWS = 32


def retire_views_step(connection):
    """Spend an idle turn draining retired views, committing after each bounded batch."""
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
    }
    invalid = "answer IS NOT NULL OR stage IS NOT NULL OR fingerprint IS NOT NULL"
    if (
        "analytics_views" in tables
        and connection.execute(f"SELECT 1 FROM analytics_views WHERE {invalid} LIMIT 1").fetchone()
    ):
        # A rollback must rebuild from the source before it can publish any answer again.
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                f"UPDATE analytics_views SET answer=NULL, stage=NULL, fingerprint=NULL "
                f"WHERE {invalid}"
            )
        return True

    deadline = time.monotonic() + _RETIRE_SECONDS
    for table in _RETIRED_TABLES:
        if table not in tables:
            continue
        limit = _RETIRE_VIEW_ROWS if table == "analytics_views" else _RETIRE_CHILD_ROWS
        while True:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                deleted = connection.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} LIMIT ?)",
                    (limit,),
                ).rowcount
                if not deleted:
                    connection.execute(f"DROP TABLE {table}")
            if not deleted or time.monotonic() >= deadline:
                return True

    if "analytics_meta" in tables:
        keys = "WHERE key IN ('lease_owner', 'lease_until')"
        if connection.execute(f"SELECT 1 FROM analytics_meta {keys} LIMIT 1").fetchone():
            with connection:
                connection.execute(f"DELETE FROM analytics_meta {keys}")
            return True
    return False


class Worker:
    """One worker process. run() loops until stop() (or SIGTERM); tick() is one iteration."""

    def __init__(self, storage, identity=None, clock=None):
        self.storage = storage
        self.identity = identity or f"{socket.gethostname()}:{os.getpid()}:{time.time():.0f}"
        self.clock = clock or (lambda: datetime.now(UTC))
        self.started_at = timestamp(self.clock())
        self.observed = "starting"
        self.acknowledged = 0
        self.job = (None, None)
        self.pending = {}
        self.last_success = None
        self.failing = {}  # game id -> {"message", "at"}, until that game succeeds again
        self._stopping = threading.Event()
        self._heartbeat_at = 0.0
        self._pending_at = 0.0
        self._audited = {}
        self._migrated = set()  # games whose last turn went to a layout migration
        self._retention_limits = {}
        self._retention_overrides = {}
        self._retention_maintenance_at = {}
        self._retention_first = set()
        self._backoff = {}  # game id -> (monotonic time to retry, delay)
        self._turn = 0
        self._wal = Guard(storage, on_truncated=self._truncated)
        self._wal_paths = (float("-inf"), [])
        self._wal_games = {}  # game file path -> game id, for recording checkpoints
        self._db_health_turn = 0
        self.active = False  # whether this process holds the worker role
        self._written = None  # (observed, acknowledged, job) last written

    # ---- the loop

    def stop(self):
        self._stopping.set()

    def run(self):
        logger.info("analytics worker %s started", self.identity)
        while not self._stopping.is_set():
            try:
                worked = self.tick()
            except sqlite3.Error as error:  # the registry is busy or unavailable: try again
                logger.warning("analytics worker: %s", type(error).__name__)
                worked = False
            if not worked:
                self._stopping.wait(POLL_SECONDS)
        self._write_status(observed="exited", force=True)
        logger.info("analytics worker %s exited", self.identity)

    def tick(self):
        """Read the control, report, and do at most one bounded piece of work. True if it did."""
        control = self._control()
        if not self._claim():
            return False
        if control["desired"] == "stopped":
            self.observed = "stopped"
            self.acknowledged = control["revision"]
            self.job = (None, None)
            self._refresh_pending()
            self._write_status()
            return False
        self.acknowledged = control["revision"]
        worked = False
        try:
            worked = self._work(control["revision"])
            if self.job[0] and self.job[1]:
                self._wal.note_job(self.storage.game_path(self.job[0]), self.job[1])
            if not worked:
                self.job = (None, None)
            self._refresh_pending()
            self.observed = "catching_up" if self.pending.get("waiting") else "running"
            self._write_status(force=not worked)
            return worked
        finally:
            self._between_turns(worked)

    def _between_turns(self, worked):
        """Give readers time to drain, then checkpoint with our own connections closed."""
        rest_ms = self.storage.settings.worker_rest_ms
        if self.job[1] == "raw event retention":
            rest_ms = max(50, rest_ms)
        if worked and rest_ms:
            self._stopping.wait(rest_ms / 1000)
        if self._stopping.is_set() or _clickhouse_events(self.storage):
            return
        try:
            listed, paths = self._wal_paths
            if time.monotonic() - listed >= 30:
                self._wal_games = {
                    self.storage.game_path(game["id"]): game["id"]
                    for game in self.storage.list_games()
                }
                paths = [self.storage.root / "registry.sqlite3", *self._wal_games]
                self._wal_paths = (time.monotonic(), paths)
            self._wal.between_turns(paths)
        except sqlite3.Error:
            logger.exception("analytics worker: wal guard failed")

    def _truncated(self, path):
        """A game's log was checkpointed in full and truncated: the Status page shows when."""
        from . import db_health

        game_id = self._wal_games.get(path)
        if game_id is not None:
            db_health.record_checkpoint(self.storage, game_id, self.clock())

    def should_stop(self, revision):
        """Whether to stop the current piece of work: shutdown, or the control changed."""
        if self._stopping.is_set():
            return True
        return self._control()["revision"] != revision

    # ---- control, status and claim

    def _registry(self):
        return self.storage.connect(self.storage.root / "registry.sqlite3")

    def _control(self):
        return current_control(self.storage)

    def _claim(self):
        """Take the worker role unless another live worker has it."""
        if records := self.storage.records:
            with registry_lock:
                row = records.one("analytics_worker_status", id=1)
                return self._claim_row(row, None)
        with self._registry() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT worker, heartbeat_at, observed, errors "
                "FROM analytics_worker_status WHERE id=1"
            ).fetchone()
            return self._claim_row(row, connection)

    def _claim_row(self, row, connection):
        if (
            row
            and row["worker"] != self.identity
            and row["observed"] != "exited"
            and _age(row["heartbeat_at"], self.clock()) <= UNAVAILABLE_SECONDS
        ):
            if self.active:
                logger.warning("analytics worker %s: another worker took over", self.identity)
            self.active = False
            return False
        if not self.active:
            if row:
                self.failing = json.loads(row["errors"])
            self._write(connection, observed=self.observed, previous=row)
            self.active = True
        return True

    def _write_status(self, observed=None, force=False):
        if not self.active and observed != "exited":
            return
        changed = self._written != (observed or self.observed, self.acknowledged, self.job)
        if not (force or changed) and time.monotonic() - self._heartbeat_at < HEARTBEAT_SECONDS:
            return
        if records := self.storage.records:
            with registry_lock:
                row = records.one("analytics_worker_status", id=1)
                if row is None or row["worker"] == self.identity:
                    self._write(None, observed=observed or self.observed, previous=row)
            return
        with self._registry() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT worker FROM analytics_worker_status WHERE id=1"
            ).fetchone()
            if row and row["worker"] != self.identity:
                return
            self._write(connection, observed=observed or self.observed)

    def _write(self, connection, observed, previous=None):
        game_id, job = self.job
        now = timestamp(self.clock())
        if records := self.storage.records:
            previous = previous or {}
            same_job = (
                job
                and previous.get("worker") == self.identity
                and previous.get("started_at") == self.started_at
                and previous.get("game_id") == game_id
                and previous.get("job") == job
            )
            records.write(
                "analytics_worker_status",
                [
                    {
                        "id": 1,
                        "worker": self.identity,
                        "started_at": self.started_at,
                        "heartbeat_at": now,
                        "acknowledged_revision": self.acknowledged,
                        "observed": observed,
                        "game_id": game_id,
                        "job": job,
                        "job_started_at": (previous.get("job_started_at") or now)
                        if same_job
                        else now
                        if job
                        else None,
                        "pending": json.dumps(self.pending),
                        "last_success_at": self.last_success or previous.get("last_success_at"),
                        "errors": json.dumps(self.failing),
                    }
                ],
            )
        else:
            connection.execute(
                """INSERT INTO analytics_worker_status (id, worker, started_at, heartbeat_at,
                       acknowledged_revision, observed, game_id, job, pending, last_success_at,
                       errors, job_started_at)
                   VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET worker=excluded.worker,
                       started_at=excluded.started_at, heartbeat_at=excluded.heartbeat_at,
                       acknowledged_revision=excluded.acknowledged_revision,
                       observed=excluded.observed, game_id=excluded.game_id, job=excluded.job,
                       pending=excluded.pending,
                       last_success_at=coalesce(excluded.last_success_at, last_success_at),
                       errors=excluded.errors,
                       job_started_at=CASE WHEN excluded.job IS NOT NULL AND worker=excluded.worker
                         AND started_at=excluded.started_at
                         AND game_id IS excluded.game_id AND job=excluded.job
                         THEN coalesce(job_started_at, excluded.job_started_at)
                         ELSE excluded.job_started_at END""",
                (
                    self.identity,
                    self.started_at,
                    now,
                    self.acknowledged,
                    observed,
                    game_id,
                    job,
                    json.dumps(self.pending),
                    self.last_success,
                    json.dumps(self.failing),
                    now if job else None,
                ),
            )
        self._heartbeat_at = time.monotonic()
        self._written = (observed, self.acknowledged, self.job)

    # ---- work

    def _work(self, revision):
        from . import db_health

        games = [game["id"] for game in self.storage.list_games()]
        if not games:
            return False
        if not self.should_stop(revision):
            # One separately bounded read per tick, even while a game's facts are rebuilding.
            health_game = games[self._db_health_turn % len(games)]
            self._db_health_turn += 1
            try:
                db_health.step(self.storage, health_game, self.clock())
            except (OSError, sqlite3.Error, ClickHouseError, QueryStopped) as error:
                logger.warning("Database health for %s: %s", health_game, type(error).__name__)
        if _clickhouse_events(self.storage):
            return False
        try:
            with self._registry() as connection:
                self._retention_overrides = dict(
                    connection.execute("SELECT game_id, days FROM retention_settings")
                )
        except sqlite3.OperationalError:
            self._retention_overrides = None
        for offset in range(len(games)):
            if self.should_stop(revision):
                return False
            game_id = games[(self._turn + offset) % len(games)]
            retry = self._backoff.get(game_id)
            if retry and time.monotonic() < retry[0]:
                continue
            if not self.storage.game_path(game_id).exists():
                continue
            try:
                worked = self._work_on(game_id, revision)
            except Exception as error:  # keep going with the other games; never log payloads
                self._failed(game_id, error)
                continue
            self._backoff.pop(game_id, None)
            if game_id in self.failing:
                self.failing.pop(game_id)
                self._write_status(force=True)
            if worked:
                self._turn = (self._turn + offset + 1) % len(games)
                self.last_success = timestamp(self.clock())
                return True
        self._turn += 1
        return False

    def _failed(self, game_id, error):
        delay = min(MAX_BACKOFF, 2 * (self._backoff.get(game_id, (0, 1.0))[1]))
        self._backoff[game_id] = (time.monotonic() + delay, delay)
        message = f"{type(error).__name__}: {str(error)[:300]}"
        logger.warning(
            "analytics worker: game %s failed (%s), retry in %.0f s",
            game_id,
            message,
            delay,
        )
        self.failing[game_id] = {"message": message, "at": timestamp(self.clock())}
        self._write_status(force=True)

    def _work_on(self, game_id, revision):
        """Run one bounded piece of work on one game."""
        from .retention import record_problem

        path = self.storage.game_path(game_id)
        try:
            # While a layout migration runs (analytics.py) and the current facts are ready,
            # turns alternate between it and the usual work below, so summaries stay
            # fresh during a long migration.
            rest = game_id in self._migrated
            self._migrated.discard(game_id)
            if self._facts_turn(game_id, path, revision, rest):
                return True
            if time.monotonic() - self._audited.get(game_id, 0) > AUDIT_SECONDS:
                # Tried again AUDIT_SECONDS later whatever happens, even when it was cut off.
                self._audited[game_id] = time.monotonic()
                if self._audit(game_id, path, revision):
                    return True
                if self.should_stop(revision):
                    return False
            retention_first = game_id in self._retention_first
            self._retention_first.discard(game_id)
            if retention_first and self._retention_turn(game_id, revision):
                return True
            with self.storage.connect(path) as connection:
                connection.isolation_level = None
                connection.set_progress_handler(self._interrupt(revision), 10000)
                problems = {}
                if analytics.archived_fact_id(connection):
                    problems["report_problem"] = lambda name, reason: record_problem(
                        self.storage, game_id, name, reason
                    )
                if summaries.catch_up(
                    connection,
                    lambda job: setattr(self, "job", (game_id, job)),
                    **problems,
                ):
                    self._retention_first.add(game_id)
                    return True
            if rest and self._facts_turn(game_id, path, revision, False):
                return True
            if self.should_stop(revision):
                return False
            if not retention_first and self._retention_turn(game_id, revision):
                return True
            with self.storage.connect(path) as connection:
                if retire_views_step(connection):
                    self.job = (game_id, "removing retired views")
                    return True
            return False
        except sqlite3.OperationalError as error:
            if str(error) == "interrupted":
                if self.should_stop(revision):
                    return False
                raise TimeoutError(
                    f"Worker read exceeded its snapshot budget ({self.job[1]})"
                ) from error
            raise

    def _retention_turn(self, game_id, revision):
        from . import archive_rebuild, readbudget, retention

        self.job = (game_id, "raw event retention")
        budget = readbudget.Budget(self.storage.settings.worker_snapshot_seconds)
        with readbudget.use(budget, "raw event retention"):
            if archive_rebuild.step(self.storage, game_id, self._interrupt(revision)):
                self.job = (game_id, "rebuilding summaries from archive")
                return True
            if self._retention_overrides is None:
                return False
            kept = retention.days(self.storage.settings, self._retention_overrides.get(game_id))
            if not kept:
                return False
            now = time.monotonic()
            if now - self._retention_maintenance_at.get(game_id, 0) >= 2.0:
                self._retention_maintenance_at[game_id] = now
                if retention.maintenance(self.storage, game_id, self.clock(), kept):
                    return True
            worked, limit = retention.step(
                self.storage,
                game_id,
                self.clock(),
                interrupt=self._interrupt(revision),
                limit=self._retention_limits.get(game_id, retention.INITIAL_DELETE_ROWS),
                keep_days=kept,
            )
        self._retention_limits[game_id] = limit
        return worked

    def _audit(self, game_id, path, revision):
        """Count the game's facts against its events. True when some events have no facts (the
        backfill then runs again). An audit cut off by the snapshot cap (two count(*) over a
        large game) is logged and skipped: the rest of the turn still runs."""
        try:
            with self.storage.connect(path) as connection:
                self.job = (game_id, "auditing facts")
                connection.set_progress_handler(self._interrupt(revision), 10000)
                missing = analytics.audit(connection)
        except sqlite3.OperationalError as error:
            if str(error) != "interrupted" or self.should_stop(revision):
                raise
            logger.warning(
                "analytics worker: game %s facts audit took longer than "
                "AVN_WORKER_SNAPSHOT_SECONDS (%s s); skipped, tried again in %d s",
                game_id,
                self.storage.settings.worker_snapshot_seconds,
                AUDIT_SECONDS,
            )
            return False
        if missing:
            logger.warning("analytics worker: game %s has events without facts", game_id)
        return bool(missing)

    def _facts_turn(self, game_id, path, revision, rest):
        """Copy and check older events' facts, or migrate them to a new layout, a step at a
        time for up to SLICE_SECONDS. True if there was work. `rest` skips a migration whose
        current facts are ready (the usual work goes first this turn)."""
        began = time.monotonic()
        worked = False
        while True:
            with self.storage.connect(path) as connection:
                state = analytics.progress(connection)
                migration = state["migration"]
                if state["ready"] and (migration is None or rest):
                    break
                if migration is not None:
                    job = f"facts layout {migration['layout']}: {migration['phase']}"
                    self.job = (game_id, job)
                else:
                    self.job = (game_id, f"facts: {state['phase']}")
                self._write_status()
                connection.set_progress_handler(self._interrupt(revision), 10000)
                analytics.step(connection, backfill_rows=self.storage.settings.analytics_batch_rows)
            worked = True
            if self.should_stop(revision) or time.monotonic() - began >= SLICE_SECONDS:
                break
        if worked and state["ready"] and migration is not None:
            self._migrated.add(game_id)
        return worked

    def _interrupt(self, revision):
        checked = 0.0
        deadline = time.monotonic() + self.storage.settings.worker_snapshot_seconds

        def interrupt():
            nonlocal checked
            now = time.monotonic()
            if now >= deadline:
                return 1
            if now - checked < 0.1:
                return 0
            checked = now
            self._write_status()
            return int(self.should_stop(revision))

        return interrupt

    def _refresh_pending(self):
        if _clickhouse_events(self.storage):
            self.pending = {"waiting": 0, "facts_remaining": 0}
            return
        if time.monotonic() - self._pending_at < PENDING_SECONDS:
            return
        self._pending_at = time.monotonic()
        waiting, facts_remaining = 0, 0
        for game in self.storage.list_games():
            path = self.storage.game_path(game["id"])
            if not path.exists():
                continue
            with self.storage.connect(path) as connection:
                deadline = time.monotonic() + self.storage.settings.worker_snapshot_seconds
                connection.set_progress_handler(
                    lambda deadline=deadline: int(time.monotonic() >= deadline), 10000
                )
                facts = analytics.progress(connection)
            if not facts["ready"]:
                waiting += 1
                facts_remaining += max(0, facts["total"] - facts["done"])
            migration = facts["migration"]
            if migration is not None:
                waiting += 1 if facts["ready"] else 0  # else already counted
                facts_remaining += max(0, migration["total"] - migration["done"])
        self.pending = {
            "waiting": waiting,
            "facts_remaining": facts_remaining,
        }


def check_health(storage, now=None):
    """0 when this installation's worker heartbeat is recent (the container healthcheck)."""
    now = now or datetime.now(UTC)
    _control, row = status_rows(storage)
    if row is None or row["observed"] == "exited":
        return 1
    return 0 if _age(row["heartbeat_at"], now) <= UNAVAILABLE_SECONDS else 1


def main(arguments=None):
    """python -m avn_analytics.materialize [run|health]"""
    from . import ch
    from .config import Settings
    from .storage import Storage

    command = (arguments if arguments is not None else sys.argv[1:]) or ["run"]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    if command[0] not in ("run", "health"):
        raise SystemExit("usage: python -m avn_analytics.materialize [run|health]")
    with ch.connect(settings, apply_migrations=command[0] == "run") as clickhouse:
        storage = Storage(settings, clickhouse=clickhouse)
        if command[0] == "health":
            return check_health(storage)
        storage.initialize()
        worker = Worker(storage)
        signal.signal(signal.SIGTERM, lambda *_: worker.stop())
        signal.signal(signal.SIGINT, lambda *_: worker.stop())
        worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
