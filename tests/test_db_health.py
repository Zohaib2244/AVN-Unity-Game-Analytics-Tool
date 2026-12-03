from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from parity import make_storage

from avn_analytics import db_health, materialize, storage_report, summaries
from avn_analytics import storage as storage_module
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


def test_worker_records_first_measurement_per_utc_day(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game = _game(storage)
    _ingest(storage, game, 20, NOW - timedelta(days=1), monkeypatch)
    now = NOW
    worker = materialize.Worker(storage, identity="test-worker", clock=lambda: now)
    worker.tick()

    _ingest(storage, game, 10, NOW, monkeypatch)
    # Still the same UTC day, although the worker clock's local date is yesterday.
    now = NOW.astimezone(timezone(timedelta(hours=-5)))
    worker.tick()
    result = db_health.describe(storage, NOW)["games"][0]
    assert result["snapshot"]["events"] == result["snapshot"]["facts"] == 20
    assert result["snapshot"]["events_received"] == 0
    assert result["snapshot"]["events_per_day"] == 20
    assert result["snapshot"]["oldest_server_ts"] == timestamp(NOW - timedelta(days=1))

    now = NOW + timedelta(days=1)
    worker.tick()
    result = db_health.describe(storage, now)["games"][0]
    assert result["snapshot"]["events"] == result["snapshot"]["facts"] == 30
    assert result["snapshot"]["newest_server_ts"] == timestamp(NOW)
    assert [point["date"] for point in result["history"]] == ["2026-01-22", "2026-01-23"]
    assert result["table_sizes"] is None


def test_daily_measurement_does_not_scan_events_or_facts(tmp_path):
    storage = make_storage(tmp_path)
    game = _game(storage)
    date = timestamp(NOW)
    with storage.connect(storage.game_path(game)) as connection:
        connection.execute(
            """WITH RECURSIVE ids(id) AS (VALUES(1) UNION ALL SELECT id+1 FROM ids WHERE id<50000)
               INSERT INTO events SELECT CAST(id AS TEXT), 'event', ?, ?, '{}' FROM ids""",
            (date, date),
        )
        connection.commit()
        connection.execute("BEGIN")
        steps = 0
        # Index lookups only: a fixed allowance plus one per registered summary (its cursor
        # and newest fact id). Reading 50,000 rows would need far more.
        budget = 2000 + 1000 * len(summaries.registered())

        def stop_scans():
            nonlocal steps
            steps += 100
            return steps > budget

        connection.set_progress_handler(stop_scans, 100)
        measured = db_health._measure(connection, NOW.date())
        assert measured[2:4] == (50_000, 50_000)
        assert steps < budget


def test_tally_interrupt_preserves_the_day_sample(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game = _game(storage)
    with storage.connect(storage.game_path(game)) as connection:
        connection.executemany(
            "INSERT INTO ingest_tally (day, platform, app_version, delivery, accepted)"
            " VALUES (?, 'android', ?, '', 1)",
            [(NOW.date().isoformat(), str(version)) for version in range(2000)],
        )
    arrivals = db_health._arrivals
    clock = SimpleNamespace(monotonic=lambda: 0)

    def overdue_tally(*args):
        clock.monotonic = lambda: db_health.READ_SECONDS
        return arrivals(*args)

    monkeypatch.setattr(db_health, "time", clock)
    monkeypatch.setattr(db_health, "_arrivals", overdue_tally)
    assert db_health.step(storage, game, NOW)
    snapshot = db_health.describe(storage, NOW)["games"][0]["snapshot"]
    assert snapshot["events"] == 0
    assert snapshot["events_received"] is None


def test_confirmed_full_checkpoint_is_visible_before_next_sample(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game = _game(storage)
    assert db_health.step(storage, game, NOW)
    assert db_health.describe(storage, NOW)["games"][0]["last_full_checkpoint_at"] is None
    monkeypatch.setenv("AVN_DATA_DIR", str(tmp_path))
    checkpoint_at = NOW + timedelta(minutes=10)
    monkeypatch.setattr(
        db_health, "timestamp", lambda value=None: timestamp(value or checkpoint_at)
    )
    assert storage_report.main(["--game", game, "--compact", "--yes"]) == 0
    checkpoint = db_health.describe(storage, NOW)["games"][0]
    assert checkpoint["last_full_checkpoint_at"] == timestamp(checkpoint_at)
    assert checkpoint["snapshot"]["last_full_checkpoint_at"] is None
    assert not db_health.record_checkpoint(storage, game, NOW)
    day = NOW + timedelta(days=1)
    assert db_health.step(storage, game, day)
    snapshot = db_health.describe(storage, day)["games"][0]["snapshot"]
    assert snapshot["last_full_checkpoint_at"] == checkpoint["last_full_checkpoint_at"]


def test_thresholds_growth_and_live_read_without_game_connections(tmp_path, monkeypatch):
    storage = make_storage(tmp_path, warn_wal_mb=1, warn_disk_percent=15, warn_lag_minutes=30)
    monkeypatch.setattr(summaries, "CATCH_UP_ROWS", 0)  # a tiny game stands in for a big backlog
    game = _game(storage)
    _ingest(storage, game, 10, NOW - timedelta(minutes=60), monkeypatch)
    _ingest(storage, game, 10, NOW, monkeypatch)
    assert db_health.step(storage, game, NOW)
    for day in (NOW - timedelta(days=7), NOW - timedelta(days=1)):
        assert db_health.step(storage, game, day)
    with storage.connect(storage.root / "registry.sqlite3") as connection:
        connection.execute(
            "UPDATE db_health SET file_bytes=0, wal_bytes=0 WHERE date<?", (NOW.date().isoformat(),)
        )
        connection.execute(
            "UPDATE db_health SET file_bytes=700, wal_bytes=0 WHERE date=?",
            (NOW.date().isoformat(),),
        )

    original = storage.connect

    def registry_only(path, **kwargs):
        assert path.name == "registry.sqlite3"
        return original(path, **kwargs)

    monkeypatch.setattr(storage, "connect", registry_only)
    wal = storage.game_path(game).with_suffix(".sqlite3-wal")
    with wal.open("wb") as output:
        output.truncate(db_health.MIB)

    monkeypatch.setattr(
        db_health.shutil, "disk_usage", lambda _: SimpleNamespace(total=1000, free=150)
    )
    result = db_health.describe(storage, NOW)
    assert {warning["kind"] for warning in result["warnings"]} == {"lag"}
    assert result["games"][0]["growth_bytes_per_day"] == 100
    assert result["disk"]["days_until_full"] == 1.5
    assert result["games"][0]["wal_bytes"] == db_health.MIB
    assert result["games"][0]["snapshot"]["events_received"] == 20
    expected = {module.SUMMARY.name for module in summaries.registered()}
    assert set(result["games"][0]["snapshot"]["summary_lag"]) == expected
    assert {item["summary"] for item in result["warnings"]} == expected

    with original(storage.root / "registry.sqlite3") as connection:
        connection.execute("UPDATE db_health SET facts_per_minute=20.0/30")
    with wal.open("wb") as output:
        output.truncate(db_health.MIB + 1)
    monkeypatch.setattr(
        db_health.shutil, "disk_usage", lambda _: SimpleNamespace(total=1000, free=149)
    )
    result = db_health.describe(storage, NOW)
    assert {warning["kind"] for warning in result["warnings"]} == {"disk", "wal"}


def test_small_backlog_is_not_a_lag_warning(tmp_path, monkeypatch):
    # The worker leaves backlogs up to CATCH_UP_ROWS to the readers' live tail, so a small game
    # whose summaries were never built is normal, however slowly its events arrive.
    storage = make_storage(tmp_path, warn_lag_minutes=30)
    game = _game(storage)
    _ingest(storage, game, 10, NOW - timedelta(minutes=600), monkeypatch)
    _ingest(storage, game, 10, NOW, monkeypatch)
    assert db_health.step(storage, game, NOW)
    result = db_health.describe(storage, NOW)
    assert all(item["facts"] > 0 for item in result["games"][0]["snapshot"]["summary_lag"].values())
    assert result["warnings"] == []


def test_summary_lag_is_measured_again_during_the_day(tmp_path, monkeypatch):
    # A release builds its summaries in its first hours: the day's first sample must not keep
    # reporting that backlog until tomorrow.
    storage = make_storage(tmp_path, warn_lag_minutes=30)
    monkeypatch.setattr(summaries, "CATCH_UP_ROWS", 0)
    game = _game(storage)
    _ingest(storage, game, 10, NOW - timedelta(minutes=60), monkeypatch)
    _ingest(storage, game, 10, NOW, monkeypatch)
    assert db_health.step(storage, game, NOW)
    assert db_health.describe(storage, NOW)["warnings"]

    with storage.connect(storage.game_path(game)) as connection:
        connection.isolation_level = None
        for module in summaries.registered():
            module.SUMMARY.refresh(connection)
    soon = NOW + timedelta(seconds=db_health.LAG_SECONDS - 1)
    assert not db_health.step(storage, game, soon)
    assert db_health.describe(storage, soon)["warnings"]

    later = NOW + timedelta(seconds=db_health.LAG_SECONDS)
    assert db_health.step(storage, game, later)
    result = db_health.describe(storage, later)
    snapshot = result["games"][0]["snapshot"]
    assert result["warnings"] == []
    assert {item["facts"] for item in snapshot["summary_lag"].values()} == {0}
    assert snapshot["lag_measured_at"] == timestamp(later)
    assert snapshot["measured_at"] == timestamp(NOW)  # sizes and tallies stay the day's sample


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
    result = db_health.describe(storage, moment)["worker"]
    assert (result["game_id"], result["job"], result["job_age_seconds"]) == (game, "catching up", 4)
    moment += timedelta(seconds=2)
    worker.job = (game, "checking facts")
    worker._write_status(observed="running", force=True)
    assert db_health.describe(storage, moment)["worker"]["job_age_seconds"] == 0
    moment += timedelta(seconds=16)
    result = db_health.describe(storage, moment)["worker"]
    assert result["state"] == "unavailable" and result["job"] is None
