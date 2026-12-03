"""Kept player-day rows against the facts on awkward data: parameters sent as another type,
midnights and range ends, segments, environments, late events and fixes after the rows are kept."""

from uuid import uuid4

import pytest
from parity import make_storage

from avn_analytics import ads, counting, event_days, segment_performance, stability, systems
from avn_analytics.models import Batch, GameCreate


def ev(device, ts, name, session=None, env="production", version="1.0", build="1", **params):
    item = {
        "event_id": str(uuid4()),
        "name": name,
        "params": params,
        "device_id": device,
        "session_id": session or f"s-{device}",
        "app_version": version,
        "build": build,
        "platform": "android",
        "client_ts": ts,
    }
    if env is not None:
        item["environment"] = env
    return item


def setup(tmp_path, events):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, event_day_rollup=False
    )
    game = kept.register_game(
        GameCreate(name="probe", bundle_id="com.avn.probe", platform="android")
    )
    for start in range(0, len(events), 50):
        kept.ingest(game["id"], Batch.model_validate({"events": events[start : start + 50]}))
    with kept.connect(kept.game_path(game["id"])) as connection:
        connection.isolation_level = None
        event_days.refresh(connection)
    return kept, plain, game["id"]


@pytest.fixture
def used(monkeypatch):
    count = []
    original = event_days.scoped

    def spy(*args, **kwargs):
        table = original(*args, **kwargs)
        if table is not None:
            count.append(table)
        return table

    monkeypatch.setattr(event_days, "scoped", spy)
    return count


def same(a, b):
    assert a == pytest.approx(b) if isinstance(a, float) else a == b


# --- 1. parameter typing --------------------------------------------------------------------

TYPED = [
    ev("p1", "2026-10-02T10:00:00Z", "IAP_ANALYSIS", STATE="Purchased", PRODUCT=3, PRICE="0.99"),
    ev("p2", "2026-10-02T11:00:00Z", "IAP_ANALYSIS", STATE="Purchased", PRODUCT="3", PRICE=0.99),
    ev("p3", "2026-10-03T11:00:00Z", "IAP_ANALYSIS", STATE="Purchased", PRODUCT=3.0, PRICE="abc"),
    ev("p3", "2026-10-03T12:00:00Z", "IAP_ANALYSIS", STATE="Purchased", PRODUCT="True"),
    ev("p4", "2026-10-03T12:00:00Z", "IAP_ANALYSIS", STATE="Clicked", PRODUCT=""),
    ev("p4", "2026-10-03T13:00:00Z", "IAP_ANALYSIS", STATE="Clicked"),
    ev("p5", "2026-10-04T13:00:00Z", "POWERUP_ANALYSIS", STATE="Used", POWERUP=1, AMOUNT="x"),
    ev("p5", "2026-10-04T13:01:00Z", "POWERUP_ANALYSIS", STATE="Used", POWERUP="1", AMOUNT=""),
    ev("p5", "2026-10-04T13:02:00Z", "POWERUP_ANALYSIS", STATE="Used", POWERUP=1.0, AMOUNT=2.5),
    ev("p6", "2026-10-04T13:03:00Z", "POWERUP_ANALYSIS", STATE="Obtained", POWERUP="1"),
    ev("p6", "2026-10-04T14:00:00Z", "LEVEL_ANALYSIS", STATE="Completed", POWERUPS_USED="2"),
    ev("p6", "2026-10-04T14:01:00Z", "LEVEL_ANALYSIS", STATE="Completed", POWERUPS_USED="1.0"),
    ev("p6", "2026-10-04T14:02:00Z", "LEVEL_ANALYSIS", STATE="Failed", POWERUPS_USED=0.5),
    ev("p7", "2026-10-04T14:03:00Z", "LEVEL_ANALYSIS", STATE=1, REASON=1),
    ev("p7", "2026-10-04T14:04:00Z", "LEVEL_ANALYSIS", STATE="1", REASON="1"),
    ev("p7", "2026-10-04T14:05:00Z", "LEVEL_ANALYSIS", STATE="1.0"),
    ev("p7", "2026-10-04T14:06:00Z", "LEVEL_ANALYSIS", STATE=1.5),
]
START, END = "2026-10-01T00:00:00.000000+00:00", "2026-10-08T00:00:00.000000+00:00"


def test_typed_store_and_economy(tmp_path, used):
    kept, plain, game = setup(tmp_path, TYPED)
    a = systems.store(kept, game, START, END, {})
    b = systems.store(plain, game, START, END, {})
    assert used
    assert a == b
    a = systems.economy(kept, game, START, END, {}, view="powerups")
    b = systems.economy(plain, game, START, END, {}, view="powerups")
    assert a == b


@pytest.mark.parametrize(
    "kwargs",
    [
        {"group_by": ["param:STATE"]},
        {"group_by": ["param:REASON", "day"]},
        {"where": [{"param": "STATE", "op": "eq", "value": "1"}]},
        {"where": [{"param": "STATE", "op": "eq", "value": 1}]},
        {"where": [{"param": "STATE", "op": "ne", "value": "1"}]},
        {"where": [{"param": "STATE", "op": "contains", "value": "1"}]},
        {"where": [{"param": "STATE", "op": "gt", "value": 1}]},
        {"where": [{"param": "STATE", "op": "exists"}]},
        {"where": [{"param": "REASON", "op": "exists"}], "metric": "players"},
        {"where": [{"param": "POWERUPS_USED", "op": "gte", "value": 1}]},
    ],
)
def test_typed_count_events(tmp_path, used, kwargs):
    kept, plain, game = setup(tmp_path, TYPED)
    a = counting.count_events(kept, game, START, END, {}, "LEVEL_ANALYSIS", **kwargs)
    b = counting.count_events(plain, game, START, END, {}, "LEVEL_ANALYSIS", **kwargs)
    assert used
    assert a == b


# --- 2. midnight and range ends -------------------------------------------------------------

EDGES = [
    ev(f"m{n}", ts, "AD_ANALYSIS", STATE="Revenue", FORMAT="Banner", REVENUE=1.0)
    for n, ts in enumerate(
        [
            "2026-10-02T00:00:00Z",
            "2026-10-02T23:59:59.999999Z",
            "2026-10-03T00:00:00Z",
            "2026-10-04T18:29:59.999999Z",
            "2026-10-04T18:30:00Z",
            "2026-10-05T00:00:00Z",
            "2026-10-05T18:30:00Z",
            "2026-10-06T00:00:00Z",
            "2026-10-07T05:45:00Z",
            "2026-10-07T05:44:59.999999Z",
        ]
    )
]
WINDOWS = [
    ("2026-10-02T00:00:00.000000+00:00", "2026-10-05T00:00:00.000000+00:00"),
    ("2026-10-01T18:30:00.000000+00:00", "2026-10-05T18:30:00.000000+00:00"),  # UTC+5:30 viewer
    ("2026-10-02T00:00:00.000001+00:00", "2026-10-04T23:59:59.999999+00:00"),
    ("2026-10-04T18:30:00.000000+00:00", "2026-10-07T05:45:00.000000+00:00"),  # UTC-5:45 style end
    ("2026-10-03T00:00:00.000000+00:00", "2026-10-04T00:00:00.000000+00:00"),
]


@pytest.mark.parametrize("window", WINDOWS)
def test_midnights(tmp_path, used, window):
    kept, plain, game = setup(tmp_path, EDGES)
    for group in ("day", "format"):
        a = ads.revenue(kept, game, *window, {}, group, 15, None)
        b = ads.revenue(plain, game, *window, {}, group, 15, None)
        assert a == b, (window, group)
    for group in ("day",):
        a = counting.count_events(kept, game, *window, {}, "AD_ANALYSIS", group_by=[group])
        b = counting.count_events(plain, game, *window, {}, "AD_ANALYSIS", group_by=[group])
        assert a == b
    assert used


# --- 3. segments, environments, late events, long errors ------------------------------------

MIXED = [
    ev("a", "2026-10-02T10:00:00Z", "AD_ANALYSIS", STATE="Revenue", FORMAT="Rewarded", REVENUE=0.1),
    ev("a", "2026-10-02T10:00:01Z", "AD_ANALYSIS", STATE="Show", FORMAT="Rewarded", AD_ID="x"),
    ev("b", "2026-10-03T10:00:00Z", "AD_ANALYSIS", STATE="Revenue", FORMAT="Banner", REVENUE=0.2),
    ev("b", "2026-10-03T10:00:02Z", "PURCHASE", item="sword"),
    ev(
        "c",
        "2026-10-03T11:00:00Z",
        "AD_ANALYSIS",
        STATE="Revenue",
        FORMAT="Banner",
        REVENUE=0.3,
        env=None,
        session="dev-session",
    ),
    ev("c", "2026-10-03T11:00:01Z", "session_start", env="development", session="dev-session"),
    ev(
        "d",
        "2026-10-04T11:00:00Z",
        "AD_HEALTH_ANALYSIS",
        FORMAT="Banner",
        LAST_LOAD_ERROR="E" * 100 + "-one",
        REQUESTS=3,
        LOADED="2",
    ),
    ev(
        "d",
        "2026-10-04T11:00:01Z",
        "AD_HEALTH_ANALYSIS",
        FORMAT="Banner",
        LAST_LOAD_ERROR="E" * 100 + "-two",
        REQUESTS="4.7",
    ),
    ev(
        "e",
        "2026-10-04T11:00:01Z",
        "AD_HEALTH_ANALYSIS",
        FORMAT="Banner",
        LAST_LOAD_ERROR=404,
        REQUESTS=1,
    ),
    ev(
        "e",
        "2026-10-04T12:00:00Z",
        "APP_ANALYSIS",
        STATE="Launch",
        PREV_EXIT_REASON="",
        PREV_EXIT="Killed",
        PREV_EXIT_AD="None",
    ),
    ev(
        "e",
        "2026-10-04T12:00:01Z",
        "APP_ANALYSIS",
        STATE="Launch",
        PREV_EXIT_REASON="Anr",
        PREV_EXIT_AD="Rewarded",
        version="2.0",
    ),
]
SEGMENTS = [
    {"segments": [{"event": "PURCHASE"}]},
    {"segments": [{"event": "PURCHASE", "missing": True}]},
    {"segments": [{"event": "PURCHASE", "param": "item", "values": ["sword"]}]},
    {"segments": [{"aggregate": "count", "min": 2}]},
    {"segments": [{"players": ["a", "c"]}]},
    {"exclude_environments": ["development", "editor"]},
    {"environments": ["development"]},
    {"exclude_app_versions": ["2.0"]},
]


@pytest.mark.parametrize("filters", SEGMENTS)
def test_segments_and_environments(tmp_path, used, filters):
    kept, plain, game = setup(tmp_path, MIXED)
    for group in ads.REVENUE_GROUPS:
        a = ads.revenue(kept, game, START, END, filters, group, 15, None)
        b = ads.revenue(plain, game, START, END, filters, group, 15, None)
        assert a == b, group
    for group in ads.HEALTH_GROUPS:
        assert ads.health(kept, game, START, END, filters, group) == ads.health(
            plain, game, START, END, filters, group
        )
    for group in stability.GROUPS:
        assert stability.stability(kept, game, START, END, filters, group) == (
            stability.stability(plain, game, START, END, filters, group)
        )
    assert segment_performance.report(kept, game, START, END, filters) == (
        segment_performance.report(plain, game, START, END, filters)
    )
    assert used


def test_late_event_and_a_fix_after_the_rows_are_kept(tmp_path, used):
    kept, plain, game = setup(tmp_path, MIXED)
    kept.ingest(
        game,
        Batch.model_validate(
            {
                "events": [
                    ev(
                        "a",
                        "2026-10-02T10:30:00Z",
                        "AD_ANALYSIS",
                        STATE="Revenue",
                        FORMAT="Rewarded",
                        REVENUE=5.0,
                    )
                ]
            }
        ),
    )
    filters = {"exclude_environments": ["development"]}
    with kept.connect(kept.game_path(game)) as connection:
        connection.execute(
            "INSERT INTO environment_fixes (from_environment, to_environment, app_version,"
            " build, note, created_at) VALUES ('production', 'development', '2.0', NULL, '', ?)",
            ("2026-10-10T00:00:00.000000+00:00",),
        )
    for group in ads.REVENUE_GROUPS:
        assert ads.revenue(kept, game, START, END, filters, group, 15, None) == ads.revenue(
            plain, game, START, END, filters, group, 15, None
        )
    assert stability.stability(kept, game, START, END, filters, "app_version") == (
        stability.stability(plain, game, START, END, filters, "app_version")
    )
    assert used


def test_power_ups_sent_as_a_number_and_as_text_sort_together(tmp_path, used):
    """POWERUP 1 and "1" are two power-ups to the readers; sorting them must not compare an int
    with a str."""
    kept, plain, game = setup(tmp_path, TYPED)
    a = systems.economy(kept, game, START, END, {}, view="powerups")
    b = systems.economy(plain, game, START, END, {}, view="powerups")
    assert a == b
    names = [item["powerup"] for item in a["powerups"]]
    assert 1 in names and "1" in names
