"""The Levels summary's worker turns under steady ingest: a dictionary edit is re-interpreted,
reads stay exact during worker catch-up."""

from datetime import timedelta
from uuid import UUID, uuid4

from parity import HIDE_TEST, build_fixture, make_storage, ranges
from synthetic import ANCHOR

from avn_analytics import journeys, level_rows, materialize, summaries
from avn_analytics.models import Batch, EventDefinition, GameCreate, timestamp


def _one_more_event(storage, game_id, minute):
    event = {
        "device_id": "steady-player",
        "session_id": "steady-session",
        "app_version": "1.1",
        "build": "101",
        "platform": "android",
        "event_id": str(uuid4()),
        "name": "MM_ANALYSIS",
        "params": {},
        "client_ts": timestamp(ANCHOR - timedelta(hours=2) + timedelta(minutes=minute)),
    }
    storage.ingest(game_id, Batch.model_validate({"events": [event]}), country="DE")


def _same_hour_game(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game = storage.register_game(
        GameCreate(name="One hour", bundle_id="com.avn.level-hour", platform="android")
    )["id"]
    return storage, game


def _starts(storage, game, timings):
    events = [
        {
            "event_id": str(UUID(int=key)),
            "client_ts": timestamp(ANCHOR + timedelta(microseconds=offset)),
            "name": "LEVEL_ANALYSIS",
            "params": {"STATE": "Started", "LEVEL_NUMBER": 1},
        }
        for key, offset in timings
    ]
    storage.ingest(
        game,
        Batch.model_validate(
            {
                "context": {
                    "device_id": "player",
                    "session_id": "session",
                    "app_version": "1",
                    "build": "1",
                    "platform": "android",
                },
                "events": events,
            }
        ),
        country="US",
    )


def test_late_start_rewrites_only_its_block_in_a_busy_hour(tmp_path, monkeypatch):
    storage, game = _same_hour_game(tmp_path)
    _starts(storage, game, ((i, 2 * i) for i in range(1, 401)))
    with storage.connect(storage.game_path(game)) as connection:
        assert level_rows.SUMMARY.refresh(connection) == 400
    _starts(storage, game, [(401, 3)])
    work = []
    decoded = level_rows._decoded

    def measure(*args, **kwargs):
        work.append(args[0])
        return decoded(*args, **kwargs)

    monkeypatch.setattr(level_rows, "_decoded", measure)
    with storage.connect(storage.game_path(game)) as connection:
        assert level_rows.SUMMARY.refresh(connection, max_rows=1) == 401
    assert len(work) <= 2
    start, end = timestamp(ANCHOR), timestamp(ANCHOR + timedelta(minutes=1))
    assert journeys.level_progress(storage, game, start, end)["levels"][0]["attempts"] == 401


def test_late_start_allows_concurrent_ingest(tmp_path):
    import threading
    from dataclasses import replace

    storage, game = _same_hour_game(tmp_path)
    _starts(storage, game, ((i, 2 * i) for i in range(1, 401)))
    _starts(storage, game, [(401, 3)])
    summary = level_rows.SUMMARY
    with storage.connect(storage.game_path(game)) as writer:
        assert summary.refresh(writer, max_rows=400) == 400
        started = threading.Event()
        results = []

        def ingest():
            started.set()
            results.append(
                storage.ingest(
                    game,
                    Batch.model_validate(
                        {
                            "context": {
                                "device_id": "unrelated",
                                "session_id": "s",
                                "app_version": "1",
                                "build": "1",
                                "platform": "android",
                            },
                            "events": [
                                {
                                    "event_id": str(UUID(int=402)),
                                    "client_ts": timestamp(ANCHOR + timedelta(seconds=1)),
                                    "name": "LEVEL_ANALYSIS",
                                    "params": {"STATE": "Started", "LEVEL_NUMBER": 1},
                                }
                            ],
                        }
                    ),
                    country="US",
                )
            )

        thread = threading.Thread(target=ingest)

        def add(conn, low, high):
            thread.start()
            assert started.wait(2)
            return summary.add(conn, low, high)

        replace(summary, add=add).refresh(writer, max_rows=1)
    thread.join()
    assert len(results) == 1
    assert results[0]["accepted"] == 1


def test_refresh_can_commit_a_prefix_of_its_fact_span(tmp_path, monkeypatch):
    storage, game = _same_hour_game(tmp_path)
    _starts(storage, game, ((i, 2 * i) for i in range(1, 41)))
    start, end = timestamp(ANCHOR), timestamp(ANCHOR + timedelta(minutes=1))
    live = journeys.level_progress(storage, game, start, end)
    monkeypatch.setattr(level_rows, "WRITE_EVENTS", 16, raising=False)
    with storage.connect(storage.game_path(game)) as connection:
        partial = level_rows.SUMMARY.refresh(connection, stop=lambda: True)
        assert 0 < partial < 40
        assert level_rows.SUMMARY.current(connection) == partial
    assert journeys.level_progress(storage, game, start, end) == live
    with storage.connect(storage.game_path(game)) as connection:
        assert level_rows.SUMMARY.refresh(connection) == 40
    assert journeys.level_progress(storage, game, start, end) == live


def test_quiet_game_rebuilds_after_summary_upgrade(tmp_path, monkeypatch):
    storage, game = _same_hour_game(tmp_path)
    _starts(storage, game, ((i, 2 * i) for i in range(1, 41)))
    start, end = timestamp(ANCHOR), timestamp(ANCHOR + timedelta(minutes=1))
    live = journeys.level_progress(storage, game, start, end)
    with storage.connect(storage.game_path(game)) as connection:
        assert level_rows.SUMMARY.refresh(connection) == 40
        level_rows.SUMMARY._set(connection, version=level_rows.VERSION - 1)
        assert level_rows.SUMMARY.behind(connection) < level_rows.CATCH_UP_ROWS
        assert level_rows.catch_up(connection)
        assert level_rows.SUMMARY.current(connection) == 40
    monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", 1)
    assert journeys.level_progress(storage, game, start, end) == live


def test_dictionary_edit_is_reinterpreted_while_events_keep_arriving(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = build_fixture(storage, events_target=600, seed=5)
    path = storage.game_path(game_id)
    with storage.connect(path) as connection:
        connection.isolation_level = None
        while level_rows.catch_up(connection):
            pass
        storage.write_definition(
            connection,
            "MM_ANALYSIS",
            EventDefinition.model_validate(
                {
                    "canonical": [
                        {
                            "action": "level_started",
                            "op": "exists",
                            "param": "LEVEL_NUMBER",
                            "number_param": "LEVEL_NUMBER",
                        }
                    ]
                }
            ),
        )
    # One new event between worker turns (a game with steady traffic).
    for minute in range(20):
        _one_more_event(storage, game_id, minute)
        with storage.connect(path) as connection:
            connection.isolation_level = None
            summaries.catch_up(connection, lambda job: None)
    decoded_as = level_rows.fingerprint(storage.get_dictionary(game_id))
    with storage.connect(path) as connection:
        assert not level_rows._stale(connection, "level_attempts", decoded_as), (
            "20 worker turns later every kept block is still on the old dictionary: "
            "Levels stays on the slow re-interpreting path"
        )


def test_level_summary_reads_during_worker_catch_up(tmp_path):
    """Prepared reads and the kept Levels summary together: exact before and after catch-up,
    while events keep arriving and the worker shares its turns."""
    storage = make_storage(tmp_path, read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, level_rollup=False
    )
    game = build_fixture(storage, events_target=600, seed=24)
    days = ranges()[0][1:]

    def same():
        for read in (journeys.level_progress, journeys.level_features):
            assert read(storage, game, *days, HIDE_TEST) == read(live, game, *days, HIDE_TEST)
        assert journeys.level_players(storage, game, *days, HIDE_TEST, 1) == (
            journeys.level_players(live, game, *days, HIDE_TEST, 1)
        )

    same()  # nothing kept yet: live answers
    with storage.connect(storage.game_path(game)) as connection:
        level_rows.SUMMARY.refresh(connection, max_rows=10**9)
    worker = materialize.Worker(storage, identity="test")
    for tick in range(10):
        _one_more_event(storage, game, tick)
        worker.tick()
        same()  # kept rows plus the newer facts read live
    with storage.connect(storage.game_path(game)) as connection:
        through = level_rows.SUMMARY.current(connection)
        newest = connection.execute("SELECT max(id) FROM analytics_facts").fetchone()[0]
    # Under CATCH_UP_ROWS the worker leaves the newer facts to reads.
    assert 0 < newest - through <= level_rows.CATCH_UP_ROWS


def test_reads_far_behind_use_the_original_path(tmp_path, monkeypatch):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, level_rollup=False
    )
    game = build_fixture(storage, events_target=600, seed=5)
    days = ranges()[0][1:]
    with storage.connect(storage.game_path(game)) as connection:
        level_rows.SUMMARY.refresh(connection, max_rows=10**9)
    for minute in range(5):
        _one_more_event(storage, game, minute)
    definitions = journeys._definitions(storage, game)

    def kept():
        return level_rows.dashboard(storage, game, *days, HIDE_TEST, "all", definitions, level=None)

    assert kept() is not None
    monkeypatch.setattr(level_rows, "MAX_BEHIND", 4)
    assert kept() is None  # five facts behind a bound of four: the original path answers
    assert journeys.level_progress(storage, game, *days, HIDE_TEST) == journeys.level_progress(
        live, game, *days, HIDE_TEST
    )
