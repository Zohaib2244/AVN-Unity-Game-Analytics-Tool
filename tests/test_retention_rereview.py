"""Second review of raw retention: clock outliers, contention, fallbacks and stuck parts."""

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from test_retention import NOW, OLD, count, install, refresh, step
from test_retention_review import _archived_game, _send_full, send_at

from avn_analytics import (
    activity,
    archive_rebuild,
    db_health,
    dictionary_import,
    event_archive,
    history,
    insights,
    level_rows,
    retention,
    storage_report,
)
from avn_analytics import storage as storage_module
from avn_analytics.models import Batch, timestamp
from avn_analytics.storage import Storage


def test_future_device_clock_in_archive_keeps_live_days_readable(tmp_path, monkeypatch):
    storage, gid, _ = install(tmp_path)
    # Received long ago and archived, but the device clock said 2030.
    _send_full(storage, gid, monkeypatch, OLD, datetime(2030, 1, 1, tzinfo=UTC), "tap", {})
    _send_full(storage, gid, monkeypatch, OLD + timedelta(seconds=1), OLD, "tap", {})
    live = datetime(2026, 2, 25, 10, tzinfo=UTC)
    _send_full(storage, gid, monkeypatch, live, live, "tap", {})
    refresh(storage, gid)
    while step(storage, gid):
        pass
    assert count(storage, gid) == 1
    start, end = "2026-02-25T00:00:00.000000+00:00", "2026-02-26T00:00:00.000000+00:00"
    with storage.connect(storage.game_path(gid)) as connection:
        assert history.clip(connection, start, end) == start
        # A range that does reach the retired receipts is still cut.
        old_start = timestamp(OLD - timedelta(days=1))
        assert history.clip(connection, old_start, end) > old_start


def test_player_rollup_replays_only_the_sessions_it_needs(tmp_path, monkeypatch):
    storage, gid, _ = install(tmp_path)
    _send_full(storage, gid, monkeypatch, OLD, OLD, "session_start", {})
    _send_full(storage, gid, monkeypatch, OLD, OLD + timedelta(seconds=40), "tap", {})
    refresh(storage, gid)
    while step(storage, gid):
        pass
    _send_full(storage, gid, monkeypatch, NOW, OLD + timedelta(seconds=90), "session_end", {})
    calls = []
    original = activity.session_facts

    def spy(connection, condition, args, time, **options):
        calls.append((condition, options))
        return original(connection, condition, args, time, **options)

    monkeypatch.setattr(activity, "session_facts", spy)
    insights.player_table(
        storage, gid, "2026-01-08T00:00:00+00:00", "2026-01-09T00:00:00+00:00", {}
    )
    replays = [options for condition, options in calls if "player_live_sessions" in condition]
    assert replays and all(
        options.get("session_ids") or options.get("bounds") for options in replays
    )


def _hold(storage, gid):
    holder = sqlite3.connect(storage.game_path(gid), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_locked_game_database_gives_up_maintenance_and_rebuild_turns(tmp_path, monkeypatch):
    storage, gid = _archived_game(tmp_path, monkeypatch)
    holder = _hold(storage, gid)
    try:
        assert retention.maintenance(storage, gid, NOW, 45) is False
    finally:
        holder.rollback()
    # A summary to rebuild from the archive, then another writer while it stores a slice.
    monkeypatch.setattr(level_rows, "SUMMARY", replace(level_rows.SUMMARY, version=999))
    holder = _hold(storage, gid)
    try:
        assert archive_rebuild.step(storage, gid, lambda: False) is False
    finally:
        holder.rollback()
    assert archive_rebuild.step(storage, gid, lambda: False)


def test_discovery_and_import_fallbacks_refuse_live_only_totals(tmp_path, monkeypatch):
    storage, gid = _archived_game(tmp_path, monkeypatch)
    plain = Storage(replace(storage.settings, event_stats_rollup=False))
    with pytest.raises(history.Unavailable):
        insights.discovery(plain, gid)
    with storage.connect(storage.game_path(gid)) as connection:
        with pytest.raises(history.Unavailable):
            dictionary_import._read(connection, use_totals=False)


def test_stale_temporary_part_is_removed_by_the_next_prepare(tmp_path, monkeypatch):
    storage, gid, folder = install(tmp_path)
    _send_full(storage, gid, monkeypatch, OLD, OLD, "tap", {})
    send_at(storage, gid, monkeypatch, NOW, "session_start")
    refresh(storage, gid)
    month = folder / gid / OLD.strftime("%Y-%m")
    month.mkdir(parents=True)
    stale = month / ".part-killed.tmp"
    stale.write_bytes(b"x" * 1024)
    seconds = []
    original = event_archive.call

    def timed(storage, action, **arguments):
        if action == "prepare":
            seconds.append(arguments.get("seconds"))
        return original(storage, action, **arguments)

    monkeypatch.setattr(event_archive, "call", timed)
    assert step(storage, gid)
    assert not stale.exists()
    assert seconds and set(seconds) == {event_archive.PREPARE_SECONDS}


def test_dedup_keys_outlive_a_retention_window_over_ninety_days(tmp_path, monkeypatch):
    storage, gid, _ = install(tmp_path, days=120)
    later = OLD + timedelta(days=130)
    moment = OLD

    def stamp(value=None):
        return timestamp(value or moment)

    monkeypatch.setattr(storage_module, "timestamp", stamp)
    duplicate = Batch.model_validate(
        {
            "events": [
                {
                    "event_id": str(uuid4()),
                    "device_id": "p1",
                    "session_id": "s1",
                    "client_ts": OLD,
                    "name": "tap",
                    "app_version": "3",
                    "build": "4",
                    "platform": "android",
                    "params": {},
                }
            ]
        }
    )
    storage.ingest(gid, duplicate, country="US")
    refresh(storage, gid)
    with patch.object(retention, "_safe_now", lambda connection, now: now):
        while retention.step(storage, gid, later, interrupt=lambda: False)[0]:
            pass
    assert count(storage, gid) == 0
    moment = later
    send_at(storage, gid, monkeypatch, later, "session_start", player="p2")
    while retention.maintenance(storage, gid, later, 120):
        pass
    monkeypatch.setattr(storage_module, "timestamp", stamp)
    storage.ingest(gid, duplicate, country="US")
    with storage.connect(storage.game_path(gid)) as connection:
        found = connection.execute(
            "SELECT count(*) FROM events WHERE event_id=?",
            (str(duplicate.events[0].event_id),),
        ).fetchone()[0]
    assert found == 0


def test_owner_seals_a_part_damaged_after_deletions_and_retention_continues(
    tmp_path, monkeypatch, capsys
):
    storage, gid, folder = install(tmp_path)
    for n in range(3):
        _send_full(storage, gid, monkeypatch, OLD, OLD + timedelta(seconds=n), "tap", {})
    send_at(storage, gid, monkeypatch, NOW, "session_start")
    refresh(storage, gid)
    assert step(storage, gid, limit=1)
    part = next(folder.rglob("*.parquet"))
    part.write_bytes(b"no longer parquet")
    assert not step(storage, gid, limit=1)
    assert not step(storage, gid, limit=1)  # stuck: the pending part cannot be verified
    monkeypatch.setenv("AVN_DATA_DIR", str(storage.root))
    assert storage_report.main(["--game", gid, "--seal-damaged-retention-plan", "--yes"]) == 0
    assert '"lost": 1' in capsys.readouterr().out
    problems = db_health.describe(storage, NOW)["games"][0]["retention"]["problems"]
    assert "lost_part" in problems and "1 archived events" in problems["lost_part"]
    while step(storage, gid):
        pass
    assert count(storage, gid) == 1  # only the live event is left in SQLite


def test_stale_replay_rows_are_found_through_an_index(tmp_path, monkeypatch):
    storage, gid = _archived_game(tmp_path, monkeypatch)
    with storage.connect(storage.game_path(gid)) as connection:
        plan = " ".join(
            row[3]
            for row in connection.execute(
                """EXPLAIN QUERY PLAN SELECT p.id FROM retention_session_facts AS p
                   WHERE p.server_ts < ? ORDER BY p.server_ts LIMIT 1""",
                ("2026-01-01",),
            )
        )
    assert "retention_session_received" in plan
