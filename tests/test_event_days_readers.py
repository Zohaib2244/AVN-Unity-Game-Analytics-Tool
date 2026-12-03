"""Every reader that uses the kept player-day rows answers exactly as it does from the facts."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from parity import make_storage
from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk
from test_systems import events_of_the_game

from avn_analytics import (
    ads,
    cleanup,
    compare,
    counting,
    event_days,
    insights,
    segment_performance,
    stability,
    systems,
)
from avn_analytics.exports import period_bounds
from avn_analytics.models import Batch, GameCreate, timestamp
from avn_analytics.nutbot import NutBot

HIDE = {"exclude_environments": insights.TEST_ENVIRONMENTS}
FILTERS = ({}, HIDE, {"countries": ["US", "IN"]}, {"exclude_app_versions": ["1.0"]})


def _game(storage, name="readers"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _pair(tmp_path):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, event_day_rollup=False
    )
    return kept, plain


def _ingest_sdk(storage, game_id, count=2500, seed=5):
    for country, batch in generate_sdk(count, seed=seed, days=20, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)


def _ingest_hand(storage, game_id):
    for start in range(0, len(events := events_of_the_game()), 50):
        storage.ingest(game_id, Batch.model_validate({"events": events[start : start + 50]}))


def _refresh(storage, game_id, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return event_days.refresh(connection, **limits)


def _same(kept, plain, where=""):
    """Equal, floats to nine places (a sum of row sums adds in another order)."""
    if isinstance(kept, dict):
        assert isinstance(plain, dict) and kept.keys() == plain.keys(), where
        for key in kept:
            _same(kept[key], plain[key], f"{where}/{key}")
    elif isinstance(kept, list | tuple):
        assert isinstance(plain, list | tuple) and len(kept) == len(plain), where
        for index, (a, b) in enumerate(zip(kept, plain, strict=True)):
            _same(a, b, f"{where}[{index}]")
    elif isinstance(kept, float) or isinstance(plain, float):
        assert kept == pytest.approx(plain, rel=1e-9, abs=1e-9), where
    else:
        assert kept == plain, where


@pytest.fixture
def used(monkeypatch):
    """How many reads the kept rows answered (a read that is not exact reads the facts)."""
    count = []
    original = event_days.scoped

    def spy(*args, **kwargs):
        table = original(*args, **kwargs)
        if table is not None:
            count.append(table)
        return table

    monkeypatch.setattr(event_days, "scoped", spy)
    return count


# --- the SDK game: ads, launches, level results, economy ----------------------------------------

MIDNIGHT = ANCHOR.replace(hour=0)
SDK_WINDOWS = (
    (MIDNIGHT - timedelta(days=14), MIDNIGHT - timedelta(days=2)),  # whole days
    (MIDNIGHT - timedelta(days=9, hours=-5, minutes=-17), MIDNIGHT - timedelta(days=2, hours=-3)),
    (MIDNIGHT - timedelta(days=30), MIDNIGHT + timedelta(days=1)),  # everything
    (MIDNIGHT - timedelta(days=5, hours=5), MIDNIGHT - timedelta(days=1, hours=5)),  # UTC+5 days
)


def _sdk_answers(storage, game_id):
    answers = {}
    for index, (start, end) in enumerate(SDK_WINDOWS):
        s, e = timestamp(start), timestamp(end)
        for number, filters in enumerate(FILTERS):
            key = (index, number)
            for group in ads.HEALTH_GROUPS:
                answers[("health", *key, group)] = ads.health(
                    storage, game_id, s, e, filters, group
                )
            for group in ads.REVENUE_GROUPS:
                then = "network" if group != "network" else "format"
                answers[("revenue", *key, group)] = ads.revenue(
                    storage, game_id, s, e, filters, group, 15, then
                )
            answers[("placements", *key)] = ads.placements(storage, game_id, s, e, filters)
            for group in stability.GROUPS:
                if group in ("device_tier", "ram_band"):
                    continue
                answers[("stability", *key, group)] = stability.stability(
                    storage, game_id, s, e, filters, group
                )
            answers[("performance", *key)] = segment_performance.report(
                storage, game_id, s, e, filters, 1
            )
            answers[("powerups", *key)] = systems.economy(
                storage, game_id, s, e, filters, "powerups"
            )
            for case, args in COUNTS.items():
                answers[("count", case, *key)] = counting.count_events(
                    storage, game_id, s, e, filters, *args[:1], **args[1]
                )
    return answers


STATE = lambda value, op="eq": {"param": "STATE", "op": op, "value": value}  # noqa: E731
COUNTS = {
    "completed": ("LEVEL_ANALYSIS", {"where": [STATE("Completed")]}),
    "failed by version": (
        "LEVEL_ANALYSIS",
        {"where": [STATE("Failed")], "group_by": ["app_version", "day"]},
    ),
    "players by state": ("AD_ANALYSIS", {"metric": "players", "group_by": "param:STATE"}),
    "banner ads": (
        "AD_ANALYSIS",
        {
            "where": [{"param": "FORMAT", "op": "eq", "value": "Banner"}, STATE("Revenue", "ne")],
            "group_by": ["country", "param:FORMAT"],
        },
    ),
    "contains": (
        "AD_ANALYSIS",
        {"where": [{"param": "PLACEMENT", "op": "contains", "value": "lev"}]},
    ),
    "exists": (
        "AD_ANALYSIS",
        {"where": [{"param": "NETWORK", "op": "exists"}], "group_by": "param:NETWORK", "limit": 3},
    ),
    "a parameter that is not kept": (
        "LEVEL_ANALYSIS",
        {"where": [{"param": "ATTEMPT", "op": "gte", "value": 2}]},
    ),
    "a sum": ("AD_ANALYSIS", {"metric": "sum", "param": "REVENUE", "group_by": "day"}),
    "sessions": ("LEVEL_ANALYSIS", {"metric": "sessions"}),
    "median": ("LEVEL_ANALYSIS", {"metric": "median", "param": "SECONDS"}),
}


def test_readers_answer_the_same_at_every_cursor_state(tmp_path, used, monkeypatch):
    kept, plain = _pair(tmp_path)
    game_id = _game(kept)
    _ingest_sdk(kept, game_id)

    def same(stage):
        _same(_sdk_answers(kept, game_id), _sdk_answers(plain, game_id), stage)

    # Driven by hand so each state is seen: nothing kept, part kept, all kept.
    monkeypatch.setattr(event_days, "refreshed", lambda storage, game_id: None)
    same("nothing kept")
    through = _refresh(kept, game_id, max_rows=900, chunk_rows=300)
    assert 0 < through
    same("part kept")
    _refresh(kept, game_id)
    used.clear()
    same("all kept")
    assert len(used) > 100  # the kept rows answered most of it
    _ingest_sdk(kept, game_id, count=700, seed=6)  # late events for old days
    same("late events in the live tail")
    _refresh(kept, game_id, chunk_rows=150)
    same("late events kept")
    versions = [row["app_version"] for row in cleanup.versions(kept, game_id)["versions"]]
    cleanup.delete(kept, game_id, versions[:1])
    same("stale after a deletion")
    _refresh(kept, game_id)
    same("rebuilt after a deletion")


# --- the hand-built game: economy, store, tutorials, level exits ---------------------------------

START, END = period_bounds("custom", date(2026, 10, 1), date(2026, 10, 10))
HAND_WINDOWS = (
    (START, END),
    # UTC+5 days: the edges cut through the afternoon's events
    (
        timestamp(MIDNIGHT.replace(2026, 10, 1) + timedelta(hours=14)),
        timestamp(MIDNIGHT.replace(2026, 10, 9) + timedelta(hours=14)),
    ),
)


def _hand_answers(storage, game_id):
    answers = {}
    for index, (start, end) in enumerate(HAND_WINDOWS):
        for number, filters in enumerate(
            ({}, {"app_versions": ["1.1"]}, {"platforms": ["android"]})
        ):
            key = (index, number)
            answers[("powerups", *key)] = systems.economy(
                storage, game_id, start, end, filters, "powerups"
            )
            answers[("currency", *key)] = systems.economy(
                storage, game_id, start, end, filters, "currency"
            )
            answers[("store", *key)] = systems.store(storage, game_id, start, end, filters)
            answers[("onboarding", *key)] = systems.onboarding(
                storage, game_id, start, end, filters
            )
            for group in ("none", "app_version", "device_tier", "ram_band", "device_model"):
                answers[("stability", *key, group)] = stability.stability(
                    storage, game_id, start, end, filters, group
                )
            answers[("performance", *key)] = segment_performance.report(
                storage, game_id, start, end, filters, 1
            )
            answers[("versions", *key)] = compare.versions(
                storage, game_id, start, end, filters, "1.0", "1.1"
            )
    return answers


def test_economy_store_and_launches_read_the_same_from_the_kept_rows(tmp_path, used):
    kept, plain = _pair(tmp_path)
    game_id = _game(kept)
    _ingest_hand(kept, game_id)
    expected = _hand_answers(plain, game_id)
    _same(_hand_answers(kept, game_id), expected, "nothing kept")
    _refresh(kept, game_id, max_rows=60, chunk_rows=25)
    _same(_hand_answers(kept, game_id), expected, "part kept")
    _refresh(kept, game_id)
    used.clear()
    answers = _hand_answers(kept, game_id)
    _same(answers, expected, "all kept")
    assert used
    # The store really counted purchases: not an empty answer on both sides.
    assert answers[("store", 0, 0)]["purchases"]["products"]
    assert answers[("powerups", 0, 0)]["powerups"]
    assert answers[("stability", 0, 0, "none")]["all"]["launches"] == 8


def test_the_environment_of_a_session_applies_to_the_kept_rows_at_read_time(tmp_path):
    """Events that send no environment take their session's, and a later fix applies to them,
    without anything rebuilt: the key keeps the session for exactly these events."""
    kept, plain = _pair(tmp_path)
    game_id = _game(kept)
    _ingest_hand(kept, game_id)
    _refresh(kept, game_id)
    filters = {"exclude_environments": ["development"]}

    def counts():
        return (
            counting.count_events(
                kept, game_id, START, END, filters, "LEVEL_ANALYSIS", metric="players"
            ),
            counting.count_events(
                plain, game_id, START, END, filters, "LEVEL_ANALYSIS", metric="players"
            ),
        )

    first, second = counts()
    _same(first, second)
    with kept.connect(kept.game_path(game_id)) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO sessions SELECT DISTINCT session_id, 'development'"
            " FROM analytics_facts WHERE session_id IS NOT NULL"
        )
    first, second = counts()
    assert first["available"] is False  # every session is a development one now: nothing is left
    _same(first, second)
    with kept.connect(kept.game_path(game_id)) as connection:
        connection.execute(
            "INSERT INTO environment_fixes (from_environment, to_environment, app_version,"
            " build, note, created_at) VALUES ('development', 'production', NULL, NULL, '', ?)",
            (timestamp(),),
        )
    first, second = counts()
    _same(first, second)


# --- compare_segments: the hourly rows or one row per event, the same numbers ---------------------


def test_compare_segments_reads_the_same_from_the_hourly_rows(tmp_path):
    from avn_analytics import activity

    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path,
        analytics_read_mode="facts",
        read_cache_seconds=0,
        activity_rollup=False,
        event_day_rollup=False,
    )
    game_id = _game(kept)
    _ingest_sdk(kept, game_id)

    def answers():
        out = {}
        for storage, label in ((kept, "kept"), (plain, "plain")):
            bot = NutBot.__new__(NutBot)
            bot.storage = storage
            for number, filters in enumerate(({}, {"countries": ["US", "IN"]})):
                run = SimpleNamespace(
                    defaults={
                        "start": (MIDNIGHT - timedelta(days=12)).date().isoformat(),
                        "end": (MIDNIGHT - timedelta(days=2)).date().isoformat(),
                        "hide_test": number == 0,
                        "filters": {
                            key: []
                            for key in (
                                "environments",
                                "app_versions",
                                "builds",
                                "countries",
                                "platforms",
                            )
                        },
                    }
                )
                for dimension in ("country", "platform", "app_version"):
                    out[(label, number, dimension)] = bot.tool_compare_segments(
                        run, game_id, {"dimension": dimension, "filters": filters}
                    )
        return out

    def same(stage):
        got = answers()
        for key, value in got.items():
            if key[0] == "kept":
                _same(value, got[("plain", *key[1:])], f"{stage}{key}")

    same("nothing kept")
    with kept.connect(kept.game_path(game_id)) as connection:
        connection.isolation_level = None
        activity.refresh(connection)
    same("kept")
    _ingest_sdk(kept, game_id, count=500, seed=8)
    same("late events")
