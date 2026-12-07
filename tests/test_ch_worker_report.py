"""Worker control and disk reporting keep working after SQLite event tables are removed."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from ch_load import load_game
from parity import make_storage
from test_backend import event

from avn_analytics import materialize, storage_report
from avn_analytics.ch.copy_records import copy_records
from avn_analytics.config import Settings
from avn_analytics.models import Batch, GameCreate
from avn_analytics.storage import Storage


@pytest.fixture
def moved(clickhouse, clickhouse_settings, tmp_path):
    source = make_storage(tmp_path)
    game = source.register_game(
        GameCreate(name="Report", bundle_id="com.avn.report", platform="android")
    )["id"]
    source.ingest(game, Batch(events=[event(), event()]))
    load_game(clickhouse, source, game)
    copy_records(tmp_path, clickhouse)
    settings = replace(
        clickhouse_settings,
        reads="clickhouse",
        events_store="clickhouse",
        records_store="clickhouse",
    )
    return Storage(settings, clickhouse=clickhouse), game


def test_worker_needs_no_sqlite(moved, monkeypatch):
    storage, game = moved

    def forbidden(*args, **kwargs):
        pytest.fail("ClickHouse worker inspected SQLite facts, events or retention")

    monkeypatch.setattr(storage, "connect", forbidden)
    monkeypatch.setattr(materialize.analytics, "progress", forbidden)
    worker = materialize.Worker(
        storage, identity="report-test", clock=lambda: datetime(2026, 12, 7, tzinfo=UTC)
    )
    assert not worker.tick()
    assert worker.observed == "running"
    assert worker.pending == {"waiting": 0, "facts_remaining": 0}
    assert storage.records.rows("db_health", game_id=game)
    result = materialize.describe(storage, now=worker.clock())
    assert result["state"] == "running"
    assert result["games"] == []
    assert result["pending"] == worker.pending


def test_storage_report(moved):
    storage, game = moved
    report = storage_report.clickhouse_report(storage.clickhouse, game)
    assert report["events"] == 2
    assert report["bytes_on_disk"] >= report["compressed_bytes"] > 0
    assert report["uncompressed_bytes"] > 0
    assert report["active_parts"] > 0
    assert report["bytes_per_event"] == round(report["bytes_on_disk"] / 2)


def test_storage_report_cli_needs_no_sqlite(moved, monkeypatch, capsys):
    storage, game = moved
    monkeypatch.setattr(Settings, "from_env", lambda: storage.settings)

    def forbidden(*args, **kwargs):
        pytest.fail("ClickHouse report opened SQLite")

    monkeypatch.setattr(Storage, "connect", forbidden)
    assert storage_report.main(["--game", game]) == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["game"], row["name"], row["events"]) == (game, "Report", 2)
    for option in (
        "--slim",
        "--compact",
        "--enable-incremental-vacuum",
        "--discard-retention-plan",
        "--seal-damaged-retention-plan",
    ):
        assert storage_report.main(["--game", game, option, "--yes"]) == 2
    assert "does not apply" in capsys.readouterr().err
    assert storage_report.main(["--game", "00000000-0000-0000-0000-000000000001"]) == 1


def test_stopped_worker_needs_no_sqlite(moved, monkeypatch):
    storage, _ = moved
    materialize.set_desired(storage, "stopped", "test")
    monkeypatch.setattr(storage, "connect", lambda *a, **k: pytest.fail("SQLite read"))
    worker = materialize.Worker(storage, identity="stopped-test")
    assert not worker.tick()
    assert worker.observed == "stopped"
    assert worker.pending == {"waiting": 0, "facts_remaining": 0}
    assert materialize.describe(storage)["state"] == "stopped"
