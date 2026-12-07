from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

from stores import make_storage

from avn_analytics import db_health, materialize
from avn_analytics import storage as storage_module
from avn_analytics.ch.pages.health import describe
from avn_analytics.models import Batch, BatchContext, EventIn, GameCreate, timestamp

NOW = datetime(2026, 1, 22, 1, tzinfo=UTC)


def _game(storage):
    return storage.register_game(
        GameCreate(name="Synthetic", bundle_id="com.example.synthetic", platform="android")
    )["id"]


def _ingest(storage, game, count, moment, monkeypatch):
    monkeypatch.setattr(storage_module, "timestamp", lambda value=None: timestamp(value or moment))
    context = BatchContext(
        device_id="device", session_id="session", app_version="1", build="1", platform="android"
    )
    events = [EventIn(event_id=uuid4(), name="example", client_ts=moment) for _ in range(count)]
    assert storage.ingest(game, Batch(context=context, events=events))["accepted"] == count


def test_worker_job_age_tracks_job_changes_and_heartbeats(tmp_path):
    storage = make_storage(tmp_path)
    game = _game(storage)
    moment = NOW
    worker = materialize.Worker(storage, identity="test-worker", clock=lambda: moment)
    worker.acknowledged = 1
    worker.job = (game, "catching up")
    assert worker._claim()
    moment += timedelta(seconds=4)
    worker._write_status(observed="running", force=True)
    result = describe(storage.clickhouse, storage, moment)["worker"]
    assert (result["game_id"], result["job"], result["job_age_seconds"]) == (game, "catching up", 4)
    moment += timedelta(seconds=2)
    worker.job = (game, "checking facts")
    worker._write_status(observed="running", force=True)
    assert describe(storage.clickhouse, storage, moment)["worker"]["job_age_seconds"] == 0
    moment += timedelta(seconds=16)
    result = describe(storage.clickhouse, storage, moment)["worker"]
    assert result["state"] == "unavailable" and result["job"] is None


def test_worker_records_first_measurement_per_utc_day(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game = _game(storage)
    _ingest(storage, game, 20, NOW - timedelta(days=1), monkeypatch)
    assert db_health.step(storage, game, NOW)
    first = storage.records.one("db_health", game_id=game, date=NOW.date().isoformat())
    assert first["rows"] == 20
    assert first["events_per_day"] == 20
    _ingest(storage, game, 10, NOW, monkeypatch)
    assert not db_health.step(storage, game, NOW.astimezone(timezone(timedelta(hours=-5))))
    assert storage.records.one("db_health", game_id=game, date=NOW.date().isoformat()) == first
    tomorrow = NOW + timedelta(days=1)
    assert db_health.step(storage, game, tomorrow)
    second = storage.records.one("db_health", game_id=game, date=tomorrow.date().isoformat())
    assert second["rows"] == 30
    assert second["newest_server_time"] == timestamp(NOW)
