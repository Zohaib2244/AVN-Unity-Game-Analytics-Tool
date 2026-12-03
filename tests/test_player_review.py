"""What the review of the player rows found: one snapshot for the cursor and the rows, money
compared at USD micro, the legacy switch, the activity switch and the fallbacks' limits."""

import itertools
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from parity import make_storage
from player_data import ingest_game
from synthetic import ANCHOR

from avn_analytics import (
    acquisition,
    activity,
    churn_risk,
    insights,
    player_chips,
    player_groups,
    player_lifetime,
    player_reads,
    segments,
    separators,
    summaries,
)
from avn_analytics.models import Batch, GameCreate, PlayerGroupsQuery, timestamp

T0 = datetime(2026, 9, 10, 12, tzinfo=UTC)


def _game(storage, name="review"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _event(name, params, moment, device="p1", **extra):
    return {
        "event_id": str(uuid4()),
        "name": name,
        "params": params,
        "client_ts": moment.isoformat(),
        "device_id": device,
        "session_id": f"{device}-s",
        "app_version": "1.0.0",
        "build": "1",
        "platform": "android",
        "environment": "production",
        **extra,
    }


def _ingest(storage, game_id, events):
    storage.ingest(game_id, Batch.model_validate({"events": events}), country="US")


def _refresh(storage, game_id, summary=player_lifetime.SUMMARY, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return summary.refresh(connection, **limits)


def _revenue(moment, amount=0.01, device="p1"):
    return _event(
        "AD_ANALYSIS", {"STATE": "Revenue", "REVENUE": amount, "AD_ID": "a"}, moment, device
    )


def _storage(tmp_path, **settings):
    return make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0, **settings)


def _range():
    return (T0 - timedelta(days=1)).isoformat(), (T0 + timedelta(days=1)).isoformat()


def _count(connection, source, filters):
    start, end = _range()
    condition, args = insights.where(start, end, filters, source=source)
    return connection.execute(
        f"SELECT count(DISTINCT player) FROM analytics_facts WHERE {condition}", args
    ).fetchone()[0]


def test_the_cursor_is_only_read_inside_a_snapshot(tmp_path):
    storage = _storage(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, [_event("session_start", {}, T0), _revenue(T0)])
    _refresh(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        loose = insights.read_source(storage, connection)
        assert loose.players_kept and loose.players_through is None
        with summaries.reading(connection, lambda: insights.read_source(storage, connection)) as s:
            assert s.players_through is not None
    off = _storage(tmp_path, player_rollup=False)
    with off.connect(off.game_path(game_id)) as connection:
        assert not insights.read_source(off, connection).players_kept


def test_a_worker_commit_during_a_read_does_not_count_a_chunk_twice(tmp_path):
    """The cursor is read with the rows and the tail in one snapshot: a chunk the worker keeps
    meanwhile is not summed again from the facts above the old cursor."""
    storage = _storage(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, [_event("session_start", {}, T0), _revenue(T0)])
    _refresh(storage, game_id)
    _ingest(storage, game_id, [_revenue(T0 + timedelta(minutes=1))])  # earned is 0.02 in all
    filters = {"segments": player_chips.conditions([{"kind": "earned", "min": 0.025}])}
    with storage.connect(storage.game_path(game_id)) as connection:
        with summaries.reading(connection, lambda: insights.read_source(storage, connection)) as s:
            assert s.players_through is not None
            assert _count(connection, s, filters) == 0
            _refresh(storage, game_id)  # the worker (another connection) keeps the tail
            assert _count(connection, s, filters) == 0, "earned counted the kept chunk twice"
    with storage.connect(storage.game_path(game_id)) as connection:  # and afterwards
        source = insights.read_source(storage, connection)
        assert _count(connection, source, filters) == 0


def test_a_rebuild_during_a_read_does_not_lose_players(tmp_path):
    storage = _storage(tmp_path)
    game_id = _game(storage)
    install = {"STATE": "Install", "MEDIA_SOURCE": "organic"}
    _ingest(
        storage,
        game_id,
        [
            _event("session_start", {}, T0),
            _event("ATTRIBUTION_ANALYSIS", install, T0),
            _event("session_start", {}, T0, device="p2"),
        ],
    )
    _refresh(storage, game_id)
    filters = {"segments": segments.parse({"media_source": ["organic"]})}
    with storage.connect(storage.game_path(game_id)) as connection:
        with summaries.reading(connection, lambda: insights.read_source(storage, connection)) as s:
            assert _count(connection, s, filters) == 1
            with storage.connect(storage.game_path(game_id)) as other:
                other.isolation_level = None
                other.execute(
                    "DELETE FROM analytics_facts WHERE player=(SELECT player FROM analytics_facts"
                    " WHERE name='session_start' ORDER BY id DESC LIMIT 1)"
                )
                kept = sum(
                    other.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                    for t in player_lifetime.TABLES
                )
                player_lifetime.SUMMARY.refresh(other, max_rows=kept, chunk_rows=1)
            assert _count(connection, s, filters) == 1, "kept rows cleared under a read"


def test_install_source_pages_agree_with_the_facts_while_the_worker_runs(tmp_path):
    kept = _storage(tmp_path)
    live = _storage(tmp_path, player_rollup=False)
    game_id = _game(kept)
    ingest_game(kept, game_id, events=800, seed=3, days=20)
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id, max_rows=300, chunk_rows=100)
    filters = {"segments": segments.parse({"media_source": ["organic", "unityads_int"]})}
    start = timestamp(ANCHOR - timedelta(days=14))
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    for storage in (kept, live):
        storage.scans.clear() if hasattr(storage.scans, "clear") else None
    assert insights.summary(kept, game_id, start, end, filters, 0) == insights.summary(
        live, game_id, start, end, filters, 0
    )
    assert insights.players(kept, game_id, start, end, filters) == insights.players(
        live, game_id, start, end, filters
    )


def test_earned_sums_merged_per_chunk_compare_like_one_sum(tmp_path):
    """The kept earned is merged from per-chunk sums and the live one is a single sum(): they may
    differ in the last binary digit, and a chip at that value must still agree on both paths."""
    kept = _storage(tmp_path)
    live = _storage(tmp_path, player_rollup=False)
    game_id = _game(kept)
    moment = itertools.count()
    for amount in (0.1, 0.2, 0.3, 0.7, 0.03, 0.06):
        _ingest(kept, game_id, [_revenue(T0 + timedelta(seconds=next(moment)), amount)])
        _refresh(kept, game_id)  # one chunk per event
    with kept.connect(kept.game_path(game_id)) as connection:
        merged = connection.execute("SELECT earned FROM player_summary").fetchone()[0]
        single = connection.execute(
            "SELECT sum(coalesce(CAST(json_extract(params,'$.REVENUE') AS REAL),0)"
            " + coalesce(CAST(json_extract(params,'$.BANNER_REVENUE') AS REAL),0))"
            " FROM analytics_facts WHERE name IN ('AD_ANALYSIS','LEVEL_ANALYSIS')"
        ).fetchone()[0]
    for value in {merged, single, 1.39, 1.3900000000000001}:
        for chip in ({"max": value}, {"min": value}):
            chips = [{"kind": "earned", **chip}]
            assert player_chips.members(kept, game_id, chips) == player_chips.members(
                live, game_id, chips
            ), (value, chip)
    assert segments.money(1.3900000000000001) == segments.money(1.39) == 1.39
    assert segments.money(None) is None


def test_legacy_read_mode_never_reads_the_kept_rows(tmp_path):
    storage = _storage(tmp_path)
    game_id = _game(storage)
    install = {"STATE": "Install", "MEDIA_SOURCE": "organic", "CAMPAIGN": "c1"}
    _ingest(storage, game_id, [_event("ATTRIBUTION_ANALYSIS", install, T0)])
    _refresh(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute(
            "INSERT INTO player_values VALUES ('ghost', 'ATTRIBUTION_ANALYSIS', 'Install',"
            " 'CAMPAIGN', 'only-in-kept-rows')"
        )
        connection.commit()
        assert player_lifetime.reading(connection, storage.settings) is not None
    legacy = make_storage(tmp_path, analytics_read_mode="legacy", read_cache_seconds=0)
    assert not player_lifetime.enabled(legacy.settings)
    with legacy.connect(legacy.game_path(game_id)) as connection:
        with player_lifetime.reading(connection, legacy.settings) as view:
            assert view is None
    values = [item["value"] for item in player_chips.options(legacy, game_id)["campaign"]]
    assert values == ["c1"]
    members = player_chips.members(legacy, game_id, [{"kind": "media_source", "values": ["x"]}])
    assert members == frozenset()
    churn_risk._scan(legacy, game_id)  # reads the raw events, not the kept rows


def test_retention_anonymous_events_follow_the_activity_switch(tmp_path, monkeypatch):
    storage = _storage(tmp_path, activity_rollup=False)
    game_id = _game(storage)
    _ingest(storage, game_id, [_event("session_start", {}, T0)])
    _refresh(storage, game_id)
    _refresh(storage, game_id, activity.SUMMARY)
    used = []
    original = activity.current
    monkeypatch.setattr(activity, "current", lambda c: used.append(1) or original(c))
    day = T0.replace(hour=0)
    insights.retention(
        storage, game_id, day.isoformat(), (day + timedelta(days=1)).isoformat(), {}, 0
    )
    assert not used, "AVN_ACTIVITY_ROLLUP=false, yet retention read the hourly rows"


def test_a_segment_cannot_reach_the_hourly_rows_without_the_cursor(tmp_path):
    storage = _storage(tmp_path)
    game_id = _game(storage)
    install = {"STATE": "Install", "MEDIA_SOURCE": "organic"}
    _ingest(storage, game_id, [_event("ATTRIBUTION_ANALYSIS", install, T0)])
    _refresh(storage, game_id)
    _refresh(storage, game_id, activity.SUMMARY)
    filters = {"segments": segments.parse({"media_source": ["organic"]})}
    start = T0.replace(hour=0).isoformat()
    end = (T0.replace(hour=0) + timedelta(days=1)).isoformat()
    with storage.connect(storage.game_path(game_id)) as connection:
        with pytest.raises(ValueError, match="player cursor"):
            insights.where(start, end, filters, source=insights.ROLLUP)
        with summaries.reading(connection, lambda: insights.read_source(storage, connection)) as s:
            assert insights.rollup_through(connection, s, start, end, filters) is not None
            condition, args = insights.where(start, end, filters, source=insights.rolled(s))
            rows = connection.execute(
                f"SELECT count(*) FROM activity_hours WHERE {condition}", args
            ).fetchone()[0]
        assert rows == 1


def test_counts_and_sessions_with_an_install_source_chip(tmp_path):
    """The hourly rows and the kept player rows are read together by the group counts and the
    session report without a failure, and agree with the facts."""
    from avn_analytics import session_report

    kept = _storage(tmp_path)
    live = _storage(tmp_path, player_rollup=False)
    game_id = _game(kept)
    ingest_game(kept, game_id, events=800, seed=3, days=20)
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id)
    chips = [{"kind": "media_source", "values": ["unityads_int", "organic"]}]
    items = [{"id": "g", "definition": {"chips": chips}}]
    start = timestamp((ANCHOR - timedelta(days=10)).replace(hour=0))
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    filters = {"segments": player_chips.conditions(chips)}
    assert player_chips.counts(kept, game_id, start, end, {}, items) == player_chips.counts(
        live, game_id, start, end, {}, items
    )
    assert session_report.report(kept, game_id, start, end, filters) == session_report.report(
        live, game_id, start, end, filters
    )


def test_player_groups_keeps_the_bounded_candidate_read_without_hourly_rows(tmp_path, monkeypatch):
    storage = _storage(tmp_path)
    game_id = _game(storage)
    ingest_game(storage, game_id, events=600, seed=3, days=12)
    monkeypatch.setattr(
        player_groups, "scope_events", lambda *a, **k: pytest.fail("copied the whole range")
    )
    start = timestamp(ANCHOR - timedelta(days=8))
    query = PlayerGroupsQuery.model_validate(
        {
            "start": start[:10],
            "end": (ANCHOR + timedelta(days=2)).date().isoformat(),
            "filters": {},
            "entry_level": None,
            "behavior": {
                "kind": "event_count",
                "event": {"event": "AD_ANALYSIS"},
                "split": 0,
                "window_minutes": 600,
            },
            "outcome": {"kind": "event", "event": {"event": "session_start"}, "window_hours": 240},
        }
    ).model_dump()
    # the range runs past `now`, so it ends at a cutoff that is not a whole hour
    answer = player_groups.compare(
        storage,
        game_id,
        start,
        timestamp(ANCHOR + timedelta(days=2)),
        query,
        now=ANCHOR + timedelta(minutes=17),
    )
    assert answer["counts"]["candidates"] >= 0


@pytest.fixture
def pair(tmp_path):
    kept = _storage(tmp_path)
    live = _storage(tmp_path, player_rollup=False)
    game_id = _game(kept)
    ingest_game(kept, game_id, events=2500, seed=5, days=20)
    return kept, live, game_id


def _answers(storage, game_id):
    start = timestamp(ANCHOR - timedelta(days=14))
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    filters = {"exclude_environments": insights.TEST_ENVIRONMENTS}
    return {
        "retention": insights.retention(storage, game_id, start, end, filters, 0),
        "acquisition": acquisition.acquisition(storage, game_id, start, end, filters),
        "who": separators.analyse(storage, game_id, start, end, filters, "day_1"),
        "options": player_chips.options(storage, game_id),
        "members": player_chips.members(
            storage, game_id, [{"kind": "media_source", "values": ["organic"]}]
        ),
    }


def _kept_views(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        with player_lifetime.reading(connection, storage.settings) as view:
            return view is not None


def test_a_long_tail_is_read_from_the_facts(pair, monkeypatch):
    kept, live, game_id = pair
    monkeypatch.setattr(player_lifetime, "refreshed", lambda *args: None)
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id, max_rows=700, chunk_rows=300)
    assert _kept_views(kept, game_id)
    monkeypatch.setattr(player_lifetime, "TAIL_LIMIT", 10)
    assert not _kept_views(kept, game_id)
    assert _answers(kept, game_id) == _answers(live, game_id)


def test_a_tail_of_many_players_is_read_from_the_facts(pair, monkeypatch):
    kept, live, game_id = pair
    monkeypatch.setattr(player_lifetime, "refreshed", lambda *args: None)
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id, max_rows=700, chunk_rows=300)
    assert _kept_views(kept, game_id)
    monkeypatch.setattr(player_lifetime, "MAX_TAIL_PLAYERS", 1)
    assert not _kept_views(kept, game_id)
    assert _answers(kept, game_id) == _answers(live, game_id)


def test_many_reopened_players_are_read_from_the_facts(pair, monkeypatch):
    kept, live, game_id = pair
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id)
    with kept.connect(kept.game_path(game_id)) as connection:
        assert connection.execute("SELECT count(*) FROM player_summary WHERE opens > 1").fetchone()[
            0
        ]
    used = []
    real = player_reads.first_open_cohort

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        used.append(found)
        return found

    monkeypatch.setattr(player_reads, "first_open_cohort", spy)
    assert _answers(kept, game_id) == _answers(live, game_id)
    assert used and all(used)
    used.clear()
    monkeypatch.setattr(player_reads, "MAX_REOPENED", 0)
    assert _answers(kept, game_id) == _answers(live, game_id)
    assert used and not any(used)
