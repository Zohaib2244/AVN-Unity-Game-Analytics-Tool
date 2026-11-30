"""The hourly activity rows (activity.py) give exactly what counting every fact gives."""

from datetime import timedelta

import pytest
from parity import make_storage
from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk

from avn_analytics import activity, cleanup, events, insights, website
from avn_analytics.models import Batch, GameCreate, timestamp


def _game(storage, name="hours"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _ingest(storage, game_id, count=1500, seed=5):
    for country, batch in generate_sdk(count, seed=seed, days=20, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)


def _refresh(storage, game_id, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return activity.refresh(connection, **limits)


def _pair(tmp_path):
    """Two servers on one data directory: one reads the hourly rows, one every fact."""
    rolled = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, activity_rollup=False
    )
    return rolled, plain


RANGE_DAYS = (21, 7, 1)
OFFSETS = (0, 300, -420)
FILTERS = (
    {},
    {"exclude_environments": insights.TEST_ENVIRONMENTS},
    {"countries": ["PK", "US"], "platforms": ["android"]},
    {"exclude_app_versions": ["1.0.0"]},
)


def _windows(offset):
    # Local midnights in the viewer's offset, as the website asks for them.
    end = (ANCHOR + timedelta(days=1)).replace(hour=0) - timedelta(minutes=offset)
    for days in RANGE_DAYS:
        yield timestamp(end - timedelta(days=days)), timestamp(end)


def _answers(storage, game_id):
    answers = {}
    for offset in OFFSETS:
        for start, end in _windows(offset):
            for index, chosen in enumerate(FILTERS):
                key = (offset, start, index)
                answers[("summary", *key)] = insights.summary(
                    storage, game_id, start, end, chosen, offset
                )
                answers[("events", *key)] = events.overview(
                    storage, game_id, start, end, chosen, offset
                )
            answers[("facets", offset, start)] = insights.facets_with_builds(
                storage, game_id, start, end
            )
    for offset in OFFSETS:
        found = website.overview(storage, timezone_offset_minutes=offset)
        answers[("games", offset)] = [
            {key: game.get(key) for key in ("id", "dau_today", "dau_yesterday")}
            for game in found["games"]
        ]
    return answers


def _same(rolled, plain, game_id):
    assert _answers(rolled, game_id) == _answers(plain, game_id)


def test_pages_read_the_same_from_the_hourly_rows_as_from_every_fact(tmp_path, monkeypatch):
    rolled, plain = _pair(tmp_path)
    game_id = _game(rolled)
    _ingest(rolled, game_id)
    # Driven by hand here so each state is seen: nothing kept, part kept, all kept.
    monkeypatch.setattr(activity, "refreshed", lambda storage, game_id: None)
    _same(rolled, plain, game_id)
    through = _refresh(rolled, game_id, max_rows=600, chunk_rows=250)
    assert 0 < through < 1500
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id)
    _same(rolled, plain, game_id)
    # New events after the kept rows: read live, then kept, never twice.
    _ingest(rolled, game_id, count=500, seed=6)
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id, chunk_rows=97)
    _same(rolled, plain, game_id)


def test_the_hourly_rows_are_far_fewer_than_the_events(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=3000)
    _refresh(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        facts = connection.execute("SELECT count(*) FROM analytics_facts").fetchone()[0]
        rows, kept = connection.execute(
            "SELECT count(*), sum(events) FROM activity_hours"
        ).fetchone()
    assert kept == facts
    assert rows * 2 < facts


def test_the_rows_are_used_only_where_they_are_exact(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=300)
    _refresh(storage, game_id)
    whole, later = "2026-09-01T00:00:00+00:00", "2026-09-08T05:00:00.000000+00:00"
    with storage.connect(storage.game_path(game_id)) as connection:
        facts = insights.FACTS

        def through(start, end, filters=None, offset=0, source=facts):
            return insights.rollup_through(connection, source, start, end, filters, offset)

        assert through(whole, later) is not None
        assert through(whole, later, offset=300) is not None
        assert through(whole, later, offset=330) is None  # half-hour time zones
        assert through("2026-09-01T00:30:00+00:00", later) is None
        assert through("2026-09-01T00:00:00Z", later) is None
        assert through(whole, later, {"segments": [{"kind": "event", "event": "x"}]}) is None
        assert through(whole, later, source=insights.LEGACY) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-09-01T05:00:00+00:00", True),
        ("2026-09-01T05:00:00.000000+00:00", True),
        ("2026-09-01T05:00:00.000+00:00", False),
        ("2026-09-01T05:00:01+00:00", False),
        ("2026-09-01T05:00:00+05:00", False),
        ("2026-09-01T05:00:00", False),
        ("not a time", False),
    ],
)
def test_whole_hour_bounds(value, expected):
    assert activity.whole_hour(value) is expected


def test_deleting_events_or_rebuilding_facts_starts_the_rows_again(tmp_path, monkeypatch):
    rolled, plain = _pair(tmp_path)
    game_id = _game(rolled)
    _ingest(rolled, game_id, count=800)
    _refresh(rolled, game_id)
    with rolled.connect(rolled.game_path(game_id)) as connection:
        versions = [
            row[0] for row in connection.execute("SELECT DISTINCT app_version FROM analytics_facts")
        ]
    cleanup.delete(rolled, game_id, versions[:1])
    with rolled.connect(rolled.game_path(game_id)) as connection:
        assert activity.current(connection) is None  # stale: not read until rebuilt
    monkeypatch.setattr(activity, "refreshed", lambda storage, game_id: None)
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id)
    with rolled.connect(rolled.game_path(game_id)) as connection:
        assert activity.current(connection) is not None
    _same(rolled, plain, game_id)


def test_a_refresh_during_a_read_counts_nothing_twice(tmp_path, monkeypatch):
    """Rows kept by another connection between reading `through` and reading the rows must not
    be added to the live count of newer facts as well."""
    rolled, plain = _pair(tmp_path)
    game_id = _game(rolled)
    _ingest(rolled, game_id, count=900)
    _refresh(rolled, game_id, max_rows=200, chunk_rows=200)
    monkeypatch.setattr(activity, "refreshed", lambda storage, game_id: None)
    start, end = next(_windows(0))
    expected = insights.summary(plain, game_id, start, end, {}, 0)
    original = activity.current

    def current_then_refresh(connection):
        through = original(connection)
        _refresh(rolled, game_id)  # another connection keeps every remaining fact
        return through

    monkeypatch.setattr(activity, "current", current_then_refresh)
    assert insights.summary(rolled, game_id, start, end, {}, 0) == expected
