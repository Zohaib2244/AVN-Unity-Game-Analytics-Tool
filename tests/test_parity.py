"""The production dashboards give exactly the answers of the frozen reference (tests/reference),
whichever way they read the events (AVN_ANALYTICS_READ_MODE)."""

import shutil
from datetime import timedelta

import pytest
from parity import (
    PRODUCTION,
    REFERENCE,
    build_fixture,
    compare,
    make_storage,
    migrate,
    snapshot,
    to_layout_1,
    without_added_level_fields,
)

from avn_analytics import analytics, insights, session_state


@pytest.fixture(autouse=True)
def everyone_has_gone_home(monkeypatch):
    """The fixture's events were received just now; the reference has no idea of an open session."""
    later = session_state.clock() + timedelta(days=1)
    monkeypatch.setattr(session_state, "clock", lambda: later)


@pytest.fixture(scope="module")
def fixture(tmp_path_factory):
    path = tmp_path_factory.mktemp("parity")
    storage = make_storage(path)
    game_id = build_fixture(storage)
    return path, game_id, snapshot(storage, game_id, REFERENCE)


def _source(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return insights.read_source(storage, connection)


@pytest.mark.parametrize("mode", ["legacy", "facts"])
def test_production_answers_match_the_frozen_reference(fixture, mode):
    path, game_id, expected = fixture
    storage = make_storage(path, analytics_read_mode=mode)
    assert _source(storage, game_id) == (insights.FACTS if mode == "facts" else insights.LEGACY)
    actual = snapshot(storage, game_id, PRODUCTION)
    assert len(expected) > 500
    assert compare(expected, actual) == []


def test_facts_are_read_only_once_every_event_has_them(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = build_fixture(storage, events_target=900, seed=21)
    expected = snapshot(storage, game_id, REFERENCE, full=False)
    with storage.connect(storage.game_path(game_id)) as connection:
        for kind, name in analytics.DERIVED:  # as if written before facts existed
            connection.execute(f"DROP {kind} IF EXISTS {name}")
        analytics.install(connection)
    assert _source(storage, game_id) == insights.LEGACY
    assert compare(expected, snapshot(storage, game_id, PRODUCTION, full=False)) == []
    with storage.connect(storage.game_path(game_id)) as connection:
        analytics.step(connection, backfill_rows=300)  # some facts, not all
    assert _source(storage, game_id) == insights.LEGACY
    assert compare(expected, snapshot(storage, game_id, PRODUCTION, full=False)) == []
    analytics.prepare_all(storage, game_id)
    assert _source(storage, game_id) == insights.FACTS
    assert compare(expected, snapshot(storage, game_id, PRODUCTION, full=False)) == []


def test_older_layout_facts_and_their_migration_give_the_same_answers(fixture, tmp_path):
    """Layout-1 facts (text times, as older releases wrote them) are read with text ranges; the
    background migration to layout 2 then changes no answer either."""
    path, game_id, expected = fixture
    copy = tmp_path / "copy"
    shutil.copytree(path, copy)
    storage = make_storage(copy, analytics_read_mode="facts")
    to_layout_1(storage, game_id)
    storage.initialize()  # a service starting: the migration is prepared, nothing rebuilt
    assert _source(storage, game_id) == insights.FACTS_TEXT
    assert compare(expected, snapshot(storage, game_id, PRODUCTION)) == []
    migrate(storage, game_id, backfill_rows=500)
    assert _source(storage, game_id) == insights.FACTS
    assert compare(expected, snapshot(storage, game_id, PRODUCTION)) == []


def _answer(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception as error:
        return {"error": type(error).__name__, "detail": getattr(error, "detail", str(error))}


@pytest.mark.parametrize("mode", ["legacy", "facts"])
def test_levels_refuse_too_much_data_as_before(fixture, monkeypatch, mode):
    from parity import HIDE_TEST, ranges
    from reference import legacy_journeys

    from avn_analytics import journeys

    path, game_id, _ = fixture
    storage = make_storage(path, analytics_read_mode=mode, read_cache_seconds=0)
    _, start, end = ranges()[2]  # a week: its history is far larger than its own events
    # Below the range's own events, around the first session's, below its whole history, above.
    for limit in (40, 300, 400, 900):
        monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", limit)
        monkeypatch.setattr(legacy_journeys, "MAX_FUNNEL_EVENTS", limit)
        for scope in ("all", "first_session"):
            for name, arguments in (
                ("level_progress", (HIDE_TEST, scope)),
                ("level_players", (HIDE_TEST, 1)),
            ):
                extra = {"scope": scope} if name == "level_players" else {}
                expected = _answer(
                    getattr(legacy_journeys, name),
                    storage,
                    game_id,
                    start,
                    end,
                    *arguments,
                    **extra,
                )
                actual = _answer(
                    getattr(journeys, name), storage, game_id, start, end, *arguments, **extra
                )
                assert without_added_level_fields(actual) == without_added_level_fields(expected), (
                    limit,
                    scope,
                    name,
                )
