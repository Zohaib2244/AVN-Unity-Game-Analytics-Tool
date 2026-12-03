import gzip
import json
import os
import sys
import time
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from parity import make_storage
from summary_parity import assert_summary_parity

from avn_analytics import (
    analytics,
    db_health,
    event_archive,
    event_stats,
    insights,
    journeys,
    level_rows,
    materialize,
    player_tools,
    retention,
    storage_report,
    summaries,
)
from avn_analytics import storage as storage_module
from avn_analytics.exports import build_export
from avn_analytics.models import Batch, GameCreate, timestamp

NOW = datetime(2026, 3, 3, 12, tzinfo=UTC)
OLD = datetime(2026, 1, 8, 12, tzinfo=UTC)
CLIENT = datetime(2026, 2, 21, 10, tzinfo=UTC)
START, END = "2026-02-21", "2026-02-22"


def game(storage):
    return storage.register_game(
        GameCreate(name="Archive", bundle_id="com.example.archive", platform="android")
    )["id"]


def install(tmp_path, days=45, directory=True):
    folder = tmp_path / "archive"
    if directory:
        folder.mkdir()
        (folder / ".avn-archive").touch()
    storage = make_storage(
        tmp_path / "sqlite",
        raw_retention_days=days,
        archive_dir=str(folder) if directory else "",
        read_cache_seconds=0,
    )
    return storage, game(storage), folder


def send(storage, game_id, monkeypatch, received, offset=0, name="example", params=None):
    monkeypatch.setattr(
        storage_module, "timestamp", lambda moment=None: timestamp(moment or received)
    )
    payload = Batch.model_validate(
        {
            "events": [
                {
                    "event_id": str(uuid4()),
                    "device_id": "device",
                    "session_id": "session",
                    "client_ts": CLIENT + timedelta(seconds=offset),
                    "name": name,
                    "app_version": "3",
                    "build": "4",
                    "platform": "android",
                    "params": {"seq": offset, **(params or {})},
                }
            ]
        }
    )
    assert storage.ingest(game_id, payload, country="US", delivery="test")["accepted"] == 1
    return payload


def refresh(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        for module in summaries.registered():
            module.SUMMARY.refresh(connection)


def step(storage, game_id, limit=32, stop=lambda: False):
    # This fixture deliberately makes the whole game dormant to exercise archive cases.
    # The clock-guard regression calls the production step directly.
    with patch.object(retention, "_safe_now", lambda connection, now: now):
        return retention.step(storage, game_id, NOW, interrupt=stop, limit=limit)[0]


def count(storage, game_id, table="events"):
    with storage.connect(storage.game_path(game_id)) as connection:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def export_rows(storage, game_id, moment, basis, filters=None):
    path = build_export(storage, game_id, "day", moment.date(), basis, filters=filters)
    with zipfile.ZipFile(path) as package:
        manifest = json.loads(package.read("manifest.json"))
        rows = [
            json.loads(line)
            for line in gzip.decompress(package.read("events.jsonl.gz")).splitlines()
        ]
        assert manifest["event_count"] == len(rows)
    return rows


def test_verification_failure_never_deletes(tmp_path, monkeypatch):
    storage, game_id, folder = install(tmp_path)
    send(storage, game_id, monkeypatch, OLD)
    refresh(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        month, records = retention._candidates(connection, timestamp(NOW - timedelta(days=45)), 1)
        checksum = event_archive.digest(records)
        retention._register(connection, retention._plan(month, records))
    damaged = event_archive.part_path(folder / game_id, month, checksum)
    damaged.parent.mkdir(parents=True)
    damaged.write_bytes(b"damaged parquet")
    assert not step(storage, game_id)
    assert count(storage, game_id) == count(storage, game_id, "analytics_facts") == 1
    assert damaged.read_bytes() == b"damaged parquet"
    status = db_health.describe(storage, NOW)["games"][0]["retention"]
    assert status["rows_deleted"] == 0
    assert status["reason"] == "Archive checksum verification failed"


def test_published_part_resumes_and_reads_are_snapshot_exact(tmp_path, monkeypatch):
    storage, game_id, folder = install(tmp_path)
    one = send(storage, game_id, monkeypatch, OLD)
    exact_cutoff = NOW - timedelta(days=45)
    send(storage, game_id, monkeypatch, OLD, 1)
    send(storage, game_id, monkeypatch, exact_cutoff, 2)
    refresh(storage, game_id)
    expected = export_rows(storage, game_id, CLIENT, "client_ts", {"countries": ["US"]})
    server_expected = export_rows(storage, game_id, OLD, "server_ts")
    first_page = insights.journey(storage, game_id, "device", START, END)
    before = player_tools.raw_events(storage, game_id, "device", START, END)

    def interrupted(*args, **kwargs):
        raise InterruptedError

    with monkeypatch.context() as stop_after_publish:
        stop_after_publish.setattr(retention, "_delete", interrupted)
        assert not step(storage, game_id)
    [part] = folder.rglob("*.parquet")
    inode = part.stat().st_ino
    assert count(storage, game_id) == 3
    assert step(storage, game_id, limit=1)
    assert count(storage, game_id) == 2
    assert export_rows(storage, game_id, CLIENT, "client_ts") == expected
    assert step(storage, game_id, limit=1)
    assert count(storage, game_id) == count(storage, game_id, "analytics_facts") == 1
    assert not step(storage, game_id)
    assert storage.game_details(game_id)["events"] == 3
    assert part.stat().st_ino == inode
    assert export_rows(storage, game_id, OLD, "server_ts") == server_expected
    assert player_tools.raw_events(storage, game_id, "device", START, END) == before
    assert (
        insights.journey(storage, game_id, "device", START, END, snapshot=first_page["snapshot"])
        == first_page
    )
    assert storage.ingest(game_id, one)["duplicates"] == 1
    assert db_health.describe(storage, NOW)["games"][0]["retention"] == {
        "history_from": timestamp(exact_cutoff),
        "days": 45,
        "last_month": "2026-01",
        "rows_deleted": 2,
        "reason": None,
    }
    send(storage, game_id, monkeypatch, OLD, 3)
    refresh(storage, game_id)
    assert step(storage, game_id)
    assert len(list(part.parent.glob("*.parquet"))) == 2
    assert part.stat().st_ino == inode
    (folder / ".avn-archive").unlink()
    timeline = insights.journey(storage, game_id, "device", START, END)
    assert timeline["archive_note"] == event_archive.ARCHIVE_NOTE
    assert len(timeline["events"]) == 1
    assert player_tools.raw_events(storage, game_id, "device", START, END)["note"] == (
        event_archive.ARCHIVE_NOTE
    )
    output = build_export(storage, game_id, "day", CLIENT.date(), "client_ts")
    with zipfile.ZipFile(output) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["archive_note"] == event_archive.ARCHIVE_NOTE
        assert manifest["event_count"] == 1
        assert event_archive.ARCHIVE_NOTE in package.read("ANALYSIS.md").decode()


def test_override_and_missing_directory(tmp_path, monkeypatch):
    storage, game_id, folder = install(tmp_path, days=0, directory=False)
    send(storage, game_id, monkeypatch, OLD)
    refresh(storage, game_id)
    assert not step(storage, game_id)
    retention.set_override(storage, game_id, 45)
    assert not step(storage, game_id)
    assert db_health.describe(storage, NOW)["archive_directory_missing"]
    assert db_health.describe(storage, NOW)["games"][0]["retention"]["reason"] == (
        "AVN_ARCHIVE_DIR is unset"
    )
    storage.settings = replace(storage.settings, archive_dir=str(folder), raw_retention_days=45)
    assert not step(storage, game_id)
    assert count(storage, game_id) == 1
    folder.mkdir()
    assert not step(storage, game_id)
    status = db_health.describe(storage, NOW)
    assert status["archive_directory_missing"]
    assert status["games"][0]["retention"]["reason"] == "Archive marker .avn-archive is missing"
    (folder / ".avn-archive").touch()
    retention.set_override(storage, game_id, 0)
    assert not step(storage, game_id)
    retention.set_override(storage, game_id, None)
    monkeypatch.setattr(retention, "_safe_now", lambda connection, now: now)
    worker = materialize.Worker(storage, identity="retention-test", clock=lambda: NOW)
    assert worker.tick()
    assert count(storage, game_id) == 0
    assert db_health.describe(storage, NOW)["games"][0]["retention"]["rows_deleted"] == 1


def test_resume_requires_writable_archive_and_pending_checksum(tmp_path, monkeypatch):
    storage, game_id, folder = install(tmp_path)
    send(storage, game_id, monkeypatch, OLD)
    send(storage, game_id, monkeypatch, OLD, 1)
    refresh(storage, game_id)
    assert step(storage, game_id, limit=1)
    [part] = folder.rglob("*.parquet")
    mode = folder.stat().st_mode
    folder.chmod(0o555)
    try:
        if not os.access(folder, os.W_OK):
            assert not step(storage, game_id)
            assert "writing" in db_health.describe(storage, NOW)["games"][0]["retention"]["reason"]
    finally:
        folder.chmod(mode)
    part.write_bytes(b"damaged")
    assert not step(storage, game_id)
    assert count(storage, game_id) == count(storage, game_id, "analytics_facts") == 1
    assert (
        "verification failed" in db_health.describe(storage, NOW)["games"][0]["retention"]["reason"]
    )


def test_network_timeout_yields_without_deletion(tmp_path, monkeypatch):
    storage, game_id, _ = install(tmp_path)
    send(storage, game_id, monkeypatch, OLD)
    refresh(storage, game_id)
    call = event_archive.call
    popen = event_archive.subprocess.Popen

    def hang(*args, **kwargs):
        # A separate process, so the test exercises cancellation of a blocked filesystem call.
        return popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

    @contextmanager
    def archive_call(storage, action, **kwargs):
        if action != "prepare":
            with call(storage, action, **kwargs) as result:
                yield result
            return
        # Archive preparation must give another writer access to the game's database.
        with storage.connect(storage.game_path(game_id), timeout=0.05) as connection:
            connection.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as child_process:
            child_process.setattr(event_archive.subprocess, "Popen", hang)
            with call(storage, action, **{**kwargs, "seconds": 0.1}) as result:
                yield result

    with monkeypatch.context() as mount:
        mount.setattr(event_archive, "call", archive_call)
        began = time.monotonic()
        assert not step(storage, game_id)
        assert time.monotonic() - began < 3
    assert count(storage, game_id) == count(storage, game_id, "analytics_facts") == 1
    with storage.connect(storage.root / "registry.sqlite3") as connection:
        assert (
            "timed out" in connection.execute("SELECT reason FROM retention_status").fetchone()[0]
        )
    # A killed process normally exits immediately. The next turn can recover the persisted plan.
    for child in event_archive._stuck:
        child.wait(timeout=2)
    assert step(storage, game_id)


def test_kept_summary_parity_and_rebuild_refusal(tmp_path, monkeypatch):
    storage, game_id, _ = install(tmp_path)
    send(storage, game_id, monkeypatch, OLD, name="first_open")
    send(storage, game_id, monkeypatch, OLD, 1, "reward")
    send(storage, game_id, monkeypatch, NOW, 2, "active")
    summary = event_stats.SUMMARY

    def live():
        with storage.connect(storage.game_path(game_id)) as connection:
            return dict(connection.execute("SELECT name, count(*) FROM events GROUP BY name"))

    def kept():
        with storage.connect(storage.game_path(game_id)) as connection:
            through = summary.current(connection) or 0
            if not through:
                return live()
            return dict(
                connection.execute(
                    """SELECT name, sum(total) FROM (
                       SELECT name, sum(events) AS total FROM event_name_stats GROUP BY name
                       UNION ALL SELECT name, count(*) FROM analytics_facts WHERE id>?
                       GROUP BY name
                   ) GROUP BY name""",
                    (through,),
                )
            )

    def delete():
        with storage.connect(storage.game_path(game_id)) as connection:
            connection.execute("DELETE FROM events WHERE name='reward'")
            analytics.delete_facts(connection, "name='reward'")

    def archive():
        refresh(storage, game_id)
        receipts = {}
        with storage.connect(storage.game_path(game_id)) as connection:
            for module in summaries.registered():
                receipts[module.SUMMARY.name] = module.SUMMARY.current(connection)
        assert step(storage, game_id)
        with storage.connect(storage.game_path(game_id)) as connection:
            for module in summaries.registered():
                assert module.SUMMARY.current(connection) == receipts[module.SUMMARY.name]

    assert_summary_parity(
        storage,
        game_id,
        summary,
        kept_answer=kept,
        live_answer=live,
        ingest_more=lambda: send(storage, game_id, monkeypatch, NOW, 3, "tail"),
        delete_facts=delete,
        partial_rows=1,
        chunk_rows=1,
        archive_facts=archive,
    )
    with storage.connect(storage.game_path(game_id)) as connection:
        new_version = replace(summary, version=summary.version + 1)
        with pytest.raises(retention.RestoreRequired, match="Restore the archived events"):
            new_version.refresh(connection)
        with pytest.raises(retention.RestoreRequired):
            new_version.catch_up(connection)
        assert summary.current(connection) is not None


def test_late_events_keep_level_and_session_history(tmp_path, monkeypatch):
    storage, game_id, _ = install(tmp_path)
    other, expected, _ = install(tmp_path / "reference", days=0, directory=False)
    for target, key in ((storage, game_id), (other, expected)):
        send(target, key, monkeypatch, OLD, name="session_start")
        send(
            target,
            key,
            monkeypatch,
            OLD,
            10,
            "LEVEL_ANALYSIS",
            {"STATE": "Started", "LEVEL_NUMBER": 1},
        )
        refresh(target, key)
    assert step(storage, game_id)
    assert count(storage, game_id, "analytics_facts") == 0
    for target, key in ((storage, game_id), (other, expected)):
        send(
            target,
            key,
            monkeypatch,
            NOW,
            30,
            "LEVEL_ANALYSIS",
            {"STATE": "Completed", "LEVEL_NUMBER": 1},
        )
        send(target, key, monkeypatch, NOW, 60, "session_end", {"end_reason": "quit"})
    for _ in range(2):
        for target, key in ((storage, game_id), (other, expected)):
            with target.connect(target.game_path(key)) as connection:
                max_id = connection.execute("SELECT max(id) FROM analytics_facts").fetchone()[0]
                assert max_id == 4  # the archive may have removed the prior largest fact ID
        observed = level_rows.dashboard(storage, game_id, START, END, {}, "all", {}, level=None)
        reference = level_rows.dashboard(other, expected, START, END, {}, "all", {}, level=None)
        assert observed == reference
        refresh(storage, game_id)
        refresh(other, expected)
    with storage.connect(storage.game_path(game_id)) as connection:
        kept = dict(connection.execute("SELECT * FROM activity_sessions").fetchone())
    with other.connect(other.game_path(expected)) as connection:
        assert kept == dict(connection.execute("SELECT * FROM activity_sessions").fetchone())
    assert kept["events"] == 4
    assert kept["seconds"] == 60
    assert journeys.player_story(storage, game_id, "device", START, END)["events"] == 4


def test_incremental_vacuum_conversion_and_worker_step(tmp_path, monkeypatch):
    storage, game_id, _ = install(tmp_path)
    path = storage.game_path(game_id)
    assert storage_report.enable_incremental_vacuum(path) == {"changed": True}
    assert storage_report.enable_incremental_vacuum(path) == {"changed": False}
    send(storage, game_id, monkeypatch, OLD)
    refresh(storage, game_id)
    with storage.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        connection.execute("CREATE TABLE throwaway (filler)")
        connection.execute("INSERT INTO throwaway VALUES (zeroblob(500000))")
        connection.execute("DROP TABLE throwaway")
    assert step(storage, game_id)
    with storage.connect(path) as connection:
        before = connection.execute("PRAGMA freelist_count").fetchone()[0]
    assert step(storage, game_id)
    with storage.connect(path) as connection:
        after = connection.execute("PRAGMA freelist_count").fetchone()[0]
    assert 0 < before - after <= retention.VACUUM_PAGES
