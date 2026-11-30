"""Levels worked out in several processes give exactly the answers of one process."""

import json

import pytest
from parity import HIDE_TEST, PLAYER_RULES, build_fixture, make_storage, ranges

from avn_analytics import insights, journeys, materialize, parallel_levels, views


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


def test_a_slice_over_its_allowance_splits_in_the_pool_with_the_same_contributions(game):
    root, game_id, days = game
    storage = make_storage(
        root, analytics_read_mode="facts", read_cache_seconds=0, scan_processes=2
    )
    with storage.connect(storage.game_path(game_id)) as db:
        players = journeys.scanned_players(db, *days, HIDE_TEST, "all")
    parts = (*days, HIDE_TEST, "all", None)
    definitions = storage.get_dictionary(game_id)

    def summaries(**limits):
        return [
            (player, count, part[0])
            for player, count, part in parallel_levels.player_parts(
                storage,
                storage.game_path(game_id),
                players,
                parts,
                definitions,
                mode="prepared",
                slice_players=8,
                **limits,
            )
        ]

    whole = summaries()
    # One row per batch forces every slice down to single players, who get the solo allowance.
    assert summaries(max_rows=1, solo_rows=1_000_000) == whole
    with pytest.raises(journeys.BatchTooBig):
        summaries(max_rows=1, solo_rows=1)


PLAYER_QUESTIONS = [
    *(
        {"sort": sort, "order": order}
        for sort in (
            "last_seen",
            "first_seen",
            "events",
            "sessions",
            "session_length",
            "playtime",
            "version",
            "country",
            "level",
            "player",
        )
        for order in ("asc", "desc")
    ),
    {"offset": 7, "limit": 5},
    {"search": "u00", "offset": 2},
    *(
        {"sort": "metric0", "conditions": rules["conditions"], "metrics": rules["metrics"]}
        for rules in PLAYER_RULES
    ),
]


@pytest.mark.parametrize("filters", [{}, HIDE_TEST])
def test_players_in_a_pool_equal_one_query(game, filters, monkeypatch):
    root, game_id, days = game
    one = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0)
    expected = [
        insights.players(one, game_id, *days, filters, **question) for question in PLAYER_QUESTIONS
    ]
    monkeypatch.setattr(parallel_levels, "PARTITION_EVENTS", 0)
    used = []
    real = parallel_levels.grouped_rows
    monkeypatch.setattr(
        parallel_levels,
        "grouped_rows",
        lambda *args, **kwargs: used.append(1) or real(*args, **kwargs),
    )
    # The pool reads every fact: the kept activity rows (on for `one`) would answer instead.
    pooled = make_storage(
        root,
        analytics_read_mode="facts",
        read_cache_seconds=0,
        scan_processes=3,
        activity_rollup=False,
    )
    for question, answer in zip(PLAYER_QUESTIONS, expected, strict=True):
        assert insights.players(pooled, game_id, *days, filters, **question) == answer, question
    assert len(used) == len(PLAYER_QUESTIONS)


def test_rows_are_ordered_like_sqlite_with_mixed_types_and_nulls():
    import sqlite3

    values = [None, 3, 2.5, "b", "B", "a", 10, None, "é", -1, 2.5]
    rows = [
        {"k": value, "last_seen": f"2026-01-0{index % 3}", "player": f"p{index:02d}"}
        for index, value in enumerate(values)
    ]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t(k, last_seen, player)")
    db.executemany("INSERT INTO t VALUES(:k, :last_seen, :player)", rows)
    for direction in ("ASC", "DESC"):
        expected = [
            row[0]
            for row in db.execute(
                f"SELECT player FROM t ORDER BY k IS NULL, k {direction}, last_seen DESC, player"
            )
        ]
        ordered = parallel_levels.order_like_sqlite(
            [dict(row) for row in rows],
            "k",
            direction == "DESC",
            [("last_seen", True), ("player", False)],
        )
        assert [row["player"] for row in ordered] == expected


TABLE_QUESTIONS = [
    {"sort": sort, "order": order, "offset": offset, "limit": 7}
    for sort in (
        "last_seen",
        "first_seen",
        "events",
        "sessions",
        "session_length",
        "playtime",
        "version",
        "country",
        "level",
        "player",
    )
    for order in ("asc", "desc")
    for offset in (0, 5)
]


@pytest.mark.parametrize("processes", [1, 3])
@pytest.mark.parametrize("filters", [{}, HIDE_TEST])
def test_prepared_players_table_equals_the_live_query(game, filters, processes, monkeypatch):
    root, game_id, days = game
    live = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0)
    expected = [
        insights.players(live, game_id, *days, filters, **question) for question in TABLE_QUESTIONS
    ]
    storage = make_storage(
        root, analytics_read_mode="prepared", read_cache_seconds=0, scan_processes=processes
    )
    # The first read registers the table (and answers live), then the worker prepares it.
    first = insights.players(storage, game_id, *days, filters)
    assert first == insights.players(live, game_id, *days, filters)
    worker = materialize.Worker(storage, identity="test")
    for _ in range(50):
        worker.tick()
        with storage.connect(storage.game_path(game_id)) as db:
            rows = db.execute("SELECT spec, answer, error FROM analytics_views").fetchall()
        assert not any(row["error"] for row in rows), [row["error"] for row in rows]
        if any(row["spec"].startswith('["players"') and row["answer"] for row in rows):
            break
    else:
        pytest.fail("the players table was not prepared")
    monkeypatch.setattr(
        insights, "player_table", lambda *args, **kwargs: pytest.fail("unexpected live table")
    )
    for question, answer in zip(TABLE_QUESTIONS, expected, strict=True):
        assert insights.players(storage, game_id, *days, filters, **question) == answer, question


def test_prepared_filter_menus_equal_the_live_ones(game, monkeypatch):
    from datetime import date, timedelta

    from fastapi.testclient import TestClient

    from avn_analytics.api import create_app
    from avn_analytics.config import Settings

    root, game_id, days = game
    start, end = days[0][:10], days[1][:10]
    after = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    live = make_storage(root, analytics_read_mode="facts", read_cache_seconds=0)
    expected = insights.facets_with_builds(
        live, game_id, f"{start}T00:00:00.000000+00:00", f"{after}T00:00:00.000000+00:00"
    )
    settings = Settings(
        data_dir=root, admin_token="x" * 40, analytics_read_mode="prepared", read_cache_seconds=0
    )
    client = TestClient(create_app(settings, admin=True))
    headers = {"Authorization": "Bearer " + "x" * 40}
    query = {"start": start, "end": end}
    first = client.get(f"/v1/games/{game_id}/insights/facets", params=query, headers=headers)
    assert first.status_code == 200
    storage = make_storage(root, analytics_read_mode="prepared", read_cache_seconds=0)
    worker = materialize.Worker(storage, identity="test")
    for _ in range(50):
        worker.tick()
        with storage.connect(storage.game_path(game_id)) as db:
            ready = db.execute(
                "SELECT answer FROM analytics_views WHERE spec LIKE '[\"facets\"%'"
            ).fetchone()
        if ready and ready["answer"]:
            break
    else:
        pytest.fail("the filter menus were not prepared")
    monkeypatch.setattr(
        insights, "facets_with_builds", lambda *args: pytest.fail("unexpected live menus")
    )
    again = client.get(f"/v1/games/{game_id}/insights/facets", params=query, headers=headers)
    assert again.status_code == 200
    assert first.json() == again.json() == json.loads(json.dumps(expected))


def test_the_overview_tool_reads_the_prepared_overview(game, monkeypatch):
    from avn_analytics.nutbot import NutBot

    root, game_id, days = game
    storage = make_storage(root, analytics_read_mode="prepared", read_cache_seconds=0)
    expected = insights.summary(storage, game_id, *days, HIDE_TEST)
    asked = []
    real = views.answer
    monkeypatch.setattr(
        views, "answer", lambda *args, **kwargs: asked.append(args[2]) or real(*args, **kwargs)
    )
    bot = NutBot.__new__(NutBot)
    bot.storage = storage
    monkeypatch.setattr(NutBot, "_range", lambda self, run, args: days)
    monkeypatch.setattr(NutBot, "_filters", lambda self, run, args: HIDE_TEST)
    assert bot.tool_get_overview(None, game_id, {}) == expected
    assert asked == ["summary"]
