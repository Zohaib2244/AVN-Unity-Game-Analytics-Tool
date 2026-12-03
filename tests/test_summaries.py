"""Shared summary lifecycle and snapshot checks."""

import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest
from parity import make_storage
from summary_parity import assert_summary_parity
from synthetic import generate

from avn_analytics import cleanup, event_stats, insights, summaries
from avn_analytics.models import Batch, GameCreate


def _ingest(storage, game, seed):
    for country, batch in generate(300, seed=seed, days=20, batch_size=100):
        storage.ingest(game, Batch.model_validate(batch), country=country)


@pytest.fixture
def game(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = storage.register_game(
        GameCreate(name="summary", bundle_id="com.avn.summary", platform="android")
    )["id"]
    _ingest(storage, game_id, seed=3)
    return storage, game_id


def test_summary_parity_lifecycle(game, monkeypatch):
    storage, game_id = game
    plain = make_storage(storage.root, read_cache_seconds=0, event_stats_rollup=False)
    monkeypatch.setattr(event_stats, "refreshed", lambda storage, game_id: None)
    with storage.connect(storage.game_path(game_id)) as connection:
        version = connection.execute(
            "SELECT app_version FROM analytics_facts WHERE app_version IS NOT NULL LIMIT 1"
        ).fetchone()[0]
    assert_summary_parity(
        storage,
        game_id,
        event_stats.SUMMARY,
        kept_answer=lambda: insights.discovery(storage, game_id),
        live_answer=lambda: insights.discovery(plain, game_id),
        ingest_more=lambda: _ingest(storage, game_id, seed=4),
        delete_facts=lambda: cleanup.delete(storage, game_id, [version]),
        partial_rows=101,
        chunk_rows=17,
    )


def test_event_totals_snapshot_excludes_a_concurrent_refresh(game, monkeypatch):
    storage, game_id = game
    summary = event_stats.SUMMARY
    path = storage.game_path(game_id)
    with storage.connect(path) as connection:
        assert summary.refresh(connection, max_rows=21, chunk_rows=20) == 21
        expected, newest = connection.execute(
            "SELECT count(*), max(id) FROM analytics_facts"
        ).fetchone()
    current = summaries.Summary.current

    def refresh_after_cursor(self, connection):
        through = current(self, connection)
        with storage.connect(path) as writer:
            assert self.refresh(writer) == newest
        return through

    monkeypatch.setattr(summaries.Summary, "current", refresh_after_cursor)
    with storage.connect(path) as connection:
        counts = event_stats.name_totals(connection)
        assert sum(item["events"] for item in counts.values()) == expected
        assert not connection.in_transaction


def test_older_summary_metadata_is_adopted_without_rebuilding(game):
    storage, game_id = game
    summary = event_stats.SUMMARY
    with storage.connect(storage.game_path(game_id)) as connection:
        through = summary.refresh(connection)
        counts = event_stats.name_totals(connection)
        connection.execute("DELETE FROM event_stats_meta WHERE key='facts_ready_at'")
        assert summary.current(connection) == through
    storage.initialize()
    with storage.connect(storage.game_path(game_id)) as connection:
        assert summary.current(connection) == through
        assert event_stats.name_totals(connection) == counts
        assert connection.execute(
            "SELECT value FROM event_stats_meta WHERE key='facts_ready_at'"
        ).fetchone()[0]


@pytest.mark.parametrize("change", ["update", "missing_trigger", "missing_table", "version"])
def test_rebuilds_leave_partial_clears_unreadable(game, change):
    storage, game_id = game
    summary = event_stats.SUMMARY
    with storage.connect(storage.game_path(game_id)) as connection:
        through = summary.refresh(connection)
        before = connection.execute("SELECT count(*) FROM event_name_players").fetchone()[0]
        if change == "update":
            connection.execute("UPDATE analytics_facts SET name='changed' WHERE id=1")
        elif change == "missing_trigger":
            connection.execute(f"DROP TRIGGER {summary.triggers[0]}")
        elif change == "missing_table":
            connection.execute("DROP TABLE event_param_stats")
        else:
            summary = replace(summary, version=summary.version + 1)
        assert summary.current(connection) is None
        assert summary.refresh(connection, max_rows=3, chunk_rows=2) is None
        assert summary.current(connection) is None
        remaining = connection.execute("SELECT count(*) FROM event_name_players").fetchone()[0]
        assert remaining == before - 3
        assert summary.refresh(connection, chunk_rows=29) == through
        assert summary.current(connection) == through


def test_an_audit_repair_keeps_the_summaries_usable(game):
    """An audit that finds a gap resets ready/ready_at and coverage sets them again; the kept
    rows stay exact (repairs add facts above the cursor or fire the stale trigger), so nothing
    rebuilds."""
    storage, game_id = game
    with storage.connect(storage.game_path(game_id)) as connection:
        cursors = {}
        for module in summaries.registered():
            cursors[module] = module.SUMMARY.refresh(connection)
        connection.execute("UPDATE analytics_meta SET value='0' WHERE key='ready'")
        connection.execute("UPDATE analytics_meta SET value=NULL WHERE key='ready_at'")
        connection.commit()
        for module in summaries.registered():
            assert module.SUMMARY.current(connection) is None  # facts not ready: read live
        connection.execute("UPDATE analytics_meta SET value='1' WHERE key='ready'")
        connection.execute("UPDATE analytics_meta SET value='later' WHERE key='ready_at'")
        connection.commit()
        for module, through in cursors.items():
            assert module.SUMMARY.current(connection) == through


def test_summaries_take_turns_and_a_failing_one_does_not_block_the_others(monkeypatch):
    calls = []

    def module(name, result):
        def catch_up(connection, stop=None):
            calls.append(name)
            if isinstance(result, Exception):
                raise result
            return result

        return SimpleNamespace(SUMMARY=SimpleNamespace(name=name, job=name), catch_up=catch_up)

    first, broken, last = module("a", True), module("b", RuntimeError("boom")), module("c", True)
    monkeypatch.setattr(summaries, "registered", lambda: (first, broken, last))
    monkeypatch.setattr(summaries, "_turn", 0)
    # No database here: no layout migration is building the next facts table.
    monkeypatch.setattr(summaries.analytics, "_exists", lambda connection, name: False)
    assert summaries.catch_up(None, lambda job: None)
    assert summaries.catch_up(None, lambda job: None)
    assert calls == ["a", "b", "c"]  # the second turn started after "a" and skipped "b"
    interrupted = module("i", sqlite3.OperationalError("interrupted"))
    monkeypatch.setattr(summaries, "registered", lambda: (interrupted,))
    with pytest.raises(sqlite3.OperationalError):
        summaries.catch_up(None, lambda job: None)
