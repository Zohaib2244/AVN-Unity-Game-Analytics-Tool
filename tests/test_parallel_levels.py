"""Levels worked out in several processes give exactly the answers of one process."""

import pytest
from parity import HIDE_TEST, build_fixture, make_storage, ranges

from avn_analytics import journeys, materialize, parallel_levels, views


@pytest.fixture
def game(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = build_fixture(storage, events_target=600, seed=24)
    return tmp_path, game_id, ranges()[0][1:]


def answers(storage, game_id, days, scope):
    return (
        journeys.level_progress(storage, game_id, *days, HIDE_TEST, scope=scope),
        journeys.level_features(storage, game_id, *days, HIDE_TEST, scope=scope),
        journeys.level_players(storage, game_id, *days, HIDE_TEST, 1, scope=scope),
        journeys.level_players(storage, game_id, *days, HIDE_TEST, 2, group="started", scope=scope),
    )


@pytest.mark.parametrize("scope", ["all", "first_session"])
def test_live_levels_in_a_pool_equal_one_process(game, scope, monkeypatch):
    root, game_id, days = game
    one = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0)
    expected = answers(one, game_id, days, scope)
    monkeypatch.setattr(parallel_levels, "MIN_PLAYERS", 1)
    monkeypatch.setattr(parallel_levels, "SLICE_PLAYERS", 3)  # many slices, kept in order
    used = []
    real = parallel_levels.player_parts
    monkeypatch.setattr(
        parallel_levels,
        "player_parts",
        lambda *args, **kwargs: used.append(1) or real(*args, **kwargs),
    )
    pooled = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0, scan_processes=2)
    assert answers(pooled, game_id, days, scope) == expected
    assert used


def test_live_pool_still_refuses_too_much_history(game, monkeypatch):
    root, game_id, days = game
    monkeypatch.setattr(parallel_levels, "MIN_PLAYERS", 1)
    monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", 10)
    pooled = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0, scan_processes=2)
    with pytest.raises(Exception) as raised:
        journeys.level_progress(pooled, game_id, *days, HIDE_TEST)
    assert getattr(raised.value, "status_code", None) == 400


@pytest.mark.parametrize("scope", ["all", "first_session"])
def test_prepared_levels_from_a_pool_equal_live(game, scope, monkeypatch):
    root, game_id, days = game
    live = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0)
    expected = answers(live, game_id, days, scope)
    monkeypatch.setattr(views, "BATCH_PLAYERS", 2)  # several slices in each worker step
    storage = make_storage(
        root, analytics_read_mode="prepared", read_cache_seconds=0, scan_processes=2
    )
    used = []
    real = parallel_levels.player_parts
    monkeypatch.setattr(
        parallel_levels,
        "player_parts",
        lambda *args, **kwargs: used.append(1) or real(*args, **kwargs),
    )
    journeys.level_progress(storage, game_id, *days, HIDE_TEST, scope=scope)
    worker = materialize.Worker(storage, identity="test")
    for _ in range(200):
        worker.tick()
        with storage.connect(storage.game_path(game_id)) as db:
            rows = db.execute("SELECT answer, stage, error FROM analytics_views").fetchall()
        assert not any(row["error"] for row in rows), [row["error"] for row in rows]
        if rows and all(row["answer"] is not None and row["stage"] is None for row in rows):
            break
    else:
        pytest.fail("preparation did not finish")
    assert used
    monkeypatch.setattr(journeys, "_scan_levels", lambda *args: pytest.fail("unexpected live scan"))
    assert answers(storage, game_id, days, scope) == expected


def test_scan_processes_is_a_bounded_setting(monkeypatch):
    from avn_analytics.config import Settings

    monkeypatch.setenv("AVN_ADMIN_TOKEN", "x" * 40)
    monkeypatch.setenv("AVN_SCAN_PROCESSES", "4")
    assert Settings.from_env().scan_processes == 4
    monkeypatch.setenv("AVN_SCAN_PROCESSES", "0")
    with pytest.raises(ValueError, match="AVN_SCAN_PROCESSES"):
        Settings.from_env()
