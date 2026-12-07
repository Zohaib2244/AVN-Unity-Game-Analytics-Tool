"""The worker: a background process for the app's periodic upkeep.

It runs as its own process (Compose service `worker`: `python -m avn_analytics.materialize`), never
inside a web request. Events need no upkeep of their own (ClickHouse answers every page from them
directly), so its one job today is the daily database-health sample of each game
(db_health.step), one game per turn. Between turns it re-reads its control so a Stop takes effect
at once.

Control and status are ClickHouse records:

- analytics_worker_control: what an admin asked for (running or stopped) and a revision that goes
  up with every change. Set from the website (PUT /v1/admin/analytics-worker); a new
  installation starts running, and the stored choice wins from then on, across restarts.
- analytics_worker_status: the worker's heartbeat, the control revision it has acted on, what it
  is doing, and its last success and errors.

The website shows "stopped" only once the worker has acknowledged the matching Stop; a heartbeat
older than UNAVAILABLE_SECONDS shows "unavailable", never "stopped".
"""

import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from datetime import UTC, datetime

from clickhouse_connect.driver.exceptions import Error as ClickHouseError

from .ch import QueryStopped
from .ch.records import registry_lock
from .models import timestamp

logger = logging.getLogger("avn_analytics.worker")

UNAVAILABLE_SECONDS = 15  # a heartbeat older than this: the worker is not running
POLL_SECONDS = 1.0  # how often an idle worker looks at its control and for new work
HEARTBEAT_SECONDS = 2.0


def _record_default():
    return {
        "id": 1,
        "desired": "running",
        "revision": 1,
        "changed_at": timestamp(),
        "changed_by": "installation default",
    }


def install_record_control(storage):
    with registry_lock:
        if not storage.records.one("analytics_worker_control", id=1):
            storage.records.write("analytics_worker_control", [_record_default()])


def current_control(storage):
    return storage.records.one("analytics_worker_control", id=1) or _record_default()


def status_rows(storage):
    return current_control(storage), storage.records.one("analytics_worker_status", id=1)


def set_desired(storage, desired, actor):
    """Ask the worker to run or stop. Asking for what is already asked changes nothing."""
    if desired not in ("running", "stopped"):
        raise ValueError("desired must be running or stopped")
    records = storage.records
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
        "pending": {},
        "games": [],
    }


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
        self.last_success = None
        self.failing = {}  # game id -> {"message", "at"}, until that game succeeds again
        self._stopping = threading.Event()
        self._heartbeat_at = 0.0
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
            except (ClickHouseError, QueryStopped) as error:  # records unavailable: try again
                logger.warning("analytics worker: %s", type(error).__name__)
                worked = False
            if not worked:
                self._stopping.wait(POLL_SECONDS)
        self._write_status(observed="exited", force=True)
        logger.info("analytics worker %s exited", self.identity)

    def tick(self):
        """Read the control, report, and do at most one piece of work. True if it did."""
        control = self._control()
        if not self._claim():
            return False
        self.acknowledged = control["revision"]
        if control["desired"] == "stopped":
            self.observed = "stopped"
            self.job = (None, None)
            self._write_status()
            return False
        worked = self._work(control["revision"])
        self.job = (None, None)
        self.observed = "running"
        self._write_status(force=not worked)
        return worked

    def should_stop(self, revision):
        """Whether to stop: shutdown, or the control changed."""
        if self._stopping.is_set():
            return True
        return self._control()["revision"] != revision

    # ---- control, status and claim

    def _control(self):
        return current_control(self.storage)

    def _claim(self):
        """Take the worker role unless another live worker has it."""
        with registry_lock:
            row = self.storage.records.one("analytics_worker_status", id=1)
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
                self._write(observed=self.observed, previous=row)
                self.active = True
            return True

    def _write_status(self, observed=None, force=False):
        if not self.active and observed != "exited":
            return
        changed = self._written != (observed or self.observed, self.acknowledged, self.job)
        if not (force or changed) and time.monotonic() - self._heartbeat_at < HEARTBEAT_SECONDS:
            return
        with registry_lock:
            row = self.storage.records.one("analytics_worker_status", id=1)
            if row is None or row["worker"] == self.identity:
                self._write(observed=observed or self.observed, previous=row)

    def _write(self, observed, previous=None):
        game_id, job = self.job
        now = timestamp(self.clock())
        previous = previous or {}
        same_job = (
            job
            and previous.get("worker") == self.identity
            and previous.get("started_at") == self.started_at
            and previous.get("game_id") == game_id
            and previous.get("job") == job
        )
        self.storage.records.write(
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
                    "pending": "{}",
                    "last_success_at": self.last_success or previous.get("last_success_at"),
                    "errors": json.dumps(self.failing),
                }
            ],
        )
        self._heartbeat_at = time.monotonic()
        self._written = (observed, self.acknowledged, self.job)

    # ---- work

    def _work(self, revision):
        """Sample one game's database health (once per UTC day). True if a sample was taken."""
        from . import db_health

        games = [game["id"] for game in self.storage.list_games()]
        if not games or self.should_stop(revision):
            return False
        game_id = games[self._db_health_turn % len(games)]
        self._db_health_turn += 1
        self.job = (game_id, "database health")
        try:
            worked = db_health.step(self.storage, game_id, self.clock())
        except (OSError, ClickHouseError, QueryStopped) as error:
            logger.warning("Database health for %s: %s", game_id, type(error).__name__)
            self.failing[game_id] = {
                "message": f"{type(error).__name__}: {str(error)[:300]}",
                "at": timestamp(self.clock()),
            }
            return False
        if self.failing.pop(game_id, None) is not None:
            self._write_status(force=True)
        if worked:
            self.last_success = timestamp(self.clock())
        return worked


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
