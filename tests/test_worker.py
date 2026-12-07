"""The analytics worker (materialize.py): starts, stops, resumes and reports truthfully."""

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from stores import make_storage

from avn_analytics import materialize
from avn_analytics.models import GameCreate


def _game(storage, name):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _wait(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


class _Running:
    """A worker running its loop in a thread, as the worker container does."""

    def __init__(self, storage, identity="test-worker"):
        self.worker = materialize.Worker(storage, identity=identity)
        self.thread = threading.Thread(target=self.worker.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.worker

    def __exit__(self, *exc):
        self.worker.stop()
        self.thread.join(10)
        assert not self.thread.is_alive()


@pytest.fixture
def storage(tmp_path, monkeypatch, request):
    monkeypatch.setattr(materialize, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(materialize, "HEARTBEAT_SECONDS", 0.1)
    yield make_storage(tmp_path)


def test_a_new_installation_starts_as_configured_and_the_stored_choice_wins_afterwards(tmp_path):
    first = make_storage(tmp_path)
    assert materialize.describe(first)["desired"] == "running"
    materialize.set_desired(first, "stopped", "boss@example.com")
    materialize.set_desired(first, "running", "boss@example.com")
    for _ in range(2):  # restarts, with either default, keep the admin's choice
        again = make_storage(tmp_path)
        control = materialize.describe(again)
        assert (control["desired"], control["changed_by"]) == ("running", "boss@example.com")
    materialize.set_desired(first, "stopped", "boss@example.com")
    assert materialize.describe(make_storage(tmp_path))["desired"] == "stopped"


def test_rapid_start_and_stop_end_in_the_last_request(storage):
    _game(storage, "rapid")
    revisions = [materialize.describe(storage)["revision"]]
    with _Running(storage):
        for desired in ("stopped", "running", "stopped", "stopped", "running"):
            revisions.append(materialize.set_desired(storage, desired, "a@example.com")["revision"])
        # Asking for what is already asked changes nothing; every real change counts up.
        assert revisions == [1, 2, 3, 4, 4, 5]
        assert _wait(
            lambda: (
                materialize.describe(storage)["state"] in ("running", "catching_up")
                and materialize.describe(storage)["worker"]["acknowledged_revision"] == 5
            )
        )
        materialize.set_desired(storage, "stopped", "a@example.com")
        assert _wait(lambda: materialize.describe(storage)["state"] == "stopped", 5)


def test_an_acknowledgement_of_an_older_request_never_counts_for_a_newer_one(storage):
    worker = materialize.Worker(storage, identity="slow")
    materialize.set_desired(storage, "stopped", "a@example.com")
    worker.tick()  # acknowledges the stop (revision 2)
    assert materialize.describe(storage)["state"] == "stopped"
    materialize.set_desired(storage, "running", "a@example.com")  # revision 3, not seen yet
    assert materialize.describe(storage)["state"] == "starting"
    materialize.set_desired(storage, "stopped", "a@example.com")  # revision 4
    # The worker's stop acknowledgement is for revision 2: this stop isn't acknowledged yet.
    assert materialize.describe(storage)["state"] == "stopping"
    worker.tick()
    assert materialize.describe(storage)["state"] == "stopped"


def test_a_worker_that_stops_reporting_is_unavailable_not_stopped(storage):
    later = datetime.now(UTC) + timedelta(seconds=materialize.UNAVAILABLE_SECONDS + 1)
    worker = materialize.Worker(storage, identity="gone")
    materialize.set_desired(storage, "stopped", "a@example.com")
    worker.tick()
    assert materialize.describe(storage)["state"] == "stopped"
    assert materialize.describe(storage, now=later)["state"] == "unavailable"
    assert materialize.check_health(storage) == 0
    assert materialize.check_health(storage, now=later) == 1


def test_only_one_worker_works_at_a_time(storage, monkeypatch):
    _game(storage, "claim")
    first = materialize.Worker(storage, identity="first")
    second = materialize.Worker(storage, identity="second")
    assert first.tick() is True
    assert second.tick() is False
    late = datetime.now(UTC) + timedelta(seconds=materialize.UNAVAILABLE_SECONDS + 1)
    second.clock = lambda: late
    second.tick()
    assert second.active


def test_the_container_health_check_follows_the_heartbeat(storage, monkeypatch):
    monkeypatch.setenv("AVN_DATA_DIR", str(storage.root))
    assert materialize.main(["health"]) == 1  # never ran
    materialize.Worker(storage, identity="w").tick()
    assert materialize.main(["health"]) == 0
