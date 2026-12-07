"""Wave C pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Same method as tests/test_ch_pages_wave_a.py: each page's ClickHouse function and today's SQLite
function are asked the same question over the test games (tests/conftest.py ch_games, plus small
games made here for what those don't send), and the routes through two admin apps, one per
AVN_READS value. Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and
a test here pins it.
"""

import json
import math
from dataclasses import replace
from datetime import date, timedelta

import fixed_clock
import pytest
from ch_pages import AUTH, both_apps, differences, same_answer
from golden import golden
from parity import FILTERS
from synthetic import ANCHOR
from test_ch_filters import _segment_filters
from test_ch_pages_wave_a import CASE_IDS, CASES, MONTH, SEGMENTED, _device_batches, _register

from avn_analytics import (
    acquisition_report,
    ad_report,
    ads,
    churn_risk,
    cleanup,
    costs,
    device_specs,
    insights,
    journeys,
    separators,
)
from avn_analytics.ch.pages import acquisition as ch_acquisition
from avn_analytics.ch.pages import ads as ch_ads
from avn_analytics.ch.pages import churn as ch_churn
from avn_analytics.ch.pages import device_specs as ch_device_specs
from avn_analytics.ch.pages import funnel as ch_funnel
from avn_analytics.ch.pages import journeys as ch_journeys
from avn_analytics.ch.pages import retention as ch_retention
from avn_analytics.ch.pages import separators as ch_separators
from avn_analytics.ch.pages import story as ch_story
from avn_analytics.ch.pages import versions as ch_versions
from avn_analytics.models import Batch, EventDefinition, GameCreate, timestamp


@pytest.fixture(scope="module")
def apps(ch_games):
    with both_apps(ch_games) as clients:
        yield clients


def _made_game(ch_games, name, batches, country="US", dictionary=None):
    """A small test game in both stores (its events ingested as `batches`)."""
    from ch_load import load_game

    storage = ch_games.storage
    game_id = _register(
        storage,
        GameCreate(name=name, bundle_id=f"com.avn.ch{name.lower()}", platform="android"),
    )
    if dictionary:
        with storage.connect(storage.game_path(game_id)) as connection:
            for event, definition in dictionary.items():
                storage.write_definition(
                    connection, event, EventDefinition.model_validate(definition)
                )
    for events in batches:
        storage.ingest(game_id, Batch.model_validate({"events": events}), country)
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id


def _event(counter, device, session, name, moment, params=None, version="5.0", **envelope):
    return {
        "event_id": f"00000000-0000-4000-d000-{next(counter):012d}",
        "device_id": device,
        "session_id": session,
        "app_version": version,
        "build": envelope.pop("build", "500"),
        "platform": envelope.pop("platform", "android"),
        "environment": envelope.pop("environment", "production"),
        "name": name,
        "params": params or {},
        "client_ts": timestamp(moment),
        **envelope,
    }


# --- Retention --------------------------------------------------------------------------------

MAPPED_DICTIONARY = {
    "GAME_ANALYSIS": {
        "description": "Game state",
        "canonical": [
            {"action": "session_start", "param": "STATE", "op": "eq", "value": "Open"},
            {
                "action": "session_start",
                "param": "STATE",
                "op": "eq",
                "value": "Resume",
                "app_version": "5.1",
            },
        ],
    }
}


@pytest.fixture(scope="module")
def mapped(ch_games):
    """Players who start sessions with session_start, GAME_ANALYSIS Open, or (on version 5.1
    only) GAME_ANALYSIS Resume, on the days retention looks at."""
    counter = iter(range(1, 100_000))
    batches = []
    for number in range(24):
        device = f"ret-{number:02d}"
        first = ANCHOR - timedelta(days=40 - number % 9, hours=number % 7)
        events = []
        for back in (0, 1, 3, 7, 14, 30):
            if (number + back) % 4 == 0 and back:
                continue
            moment = first + timedelta(days=back, minutes=number)
            version = "5.1" if number % 3 == 0 else "5.0"
            kind = (number + back) % 3
            name, params = (
                ("session_start", {})
                if kind == 0
                else ("GAME_ANALYSIS", {"STATE": "Open" if kind == 1 else "Resume"})
            )
            session = f"{device}-{back}"
            events.append(_event(counter, device, session, name, moment, params, version))
            events.append(_event(counter, device, session, "level_start", moment, {"level": 1}))
        batches.append(events)
    return _made_game(ch_games, "Mapped", batches, dictionary=MAPPED_DICTIONARY)


@pytest.mark.parametrize("offset", [0, 330, -480])
@pytest.mark.parametrize(("game", "window", "start", "end", "label"), CASES, ids=CASE_IDS)
def test_retention_matches(ch_games, game, window, start, end, label, offset):
    storage, game_id, chosen = ch_games.storage, getattr(ch_games, game), FILTERS[label]
    expected = golden(lambda: insights.retention(storage, game_id, start, end, chosen, offset))
    actual = ch_retention.retention(
        ch_games.clickhouse, storage, game_id, start, end, chosen, offset
    )
    assert not differences(expected, actual)
    if label == "none" and window != "week":
        assert expected["cohorts"]


@pytest.mark.parametrize("offset", [0, 90])
@pytest.mark.parametrize("chosen", [{}, {"app_versions": ["5.1"]}], ids=["all", "5.1"])
def test_retention_with_mapped_session_starts_matches(ch_games, mapped, chosen, offset):
    storage = ch_games.storage
    start, end = timestamp(ANCHOR - timedelta(days=45)), timestamp(ANCHOR)
    expected = golden(lambda: insights.retention(storage, mapped, start, end, chosen, offset))
    actual = ch_retention.retention(
        ch_games.clickhouse, storage, mapped, start, end, chosen, offset
    )
    assert not differences(expected, actual)
    assert expected["context"]["mapped_event_names"] == ["GAME_ANALYSIS"]
    assert sum(row["players"] for row in expected["cohorts"]) > (4 if chosen else 10)
    if not chosen:
        assert any(row["retained"]["7"]["players"] for row in expected["cohorts"])


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_retention_with_segments_matches(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    expected = golden(lambda: insights.retention(storage, ch_games.sdk, *MONTH, chosen, 0))
    actual = ch_retention.retention(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, 0)
    assert not differences(expected, actual)


def test_retention_route(ch_games, apps):
    for game in (ch_games.sdk, ch_games.parity):
        path = f"/v1/games/{game}/insights/retention"
        sqlite, reads = same_answer(apps, path, start="2026-08-20", end="2026-09-29", tz_offset=60)
        assert not differences(sqlite, reads)
        assert sqlite["cohorts"]


# --- Acquisition ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def acquired(ch_games):
    """The campaign-cost test game (tests/test_costs_acquisition.py): two campaigns, an organic
    player, one without an install record, one who updated rather than installed."""
    from test_costs_acquisition import events_of_the_game

    return _made_game(ch_games, "Acquired", [events_of_the_game()], country="DE")


@pytest.fixture
def with_costs(ch_games, monkeypatch):
    """Campaign costs served for the test games (the cost rows of test_costs_acquisition)."""
    from test_costs_acquisition import COST_ROWS, VERSION_ROWS

    def fetch(url, app_id, first_day, last_day):
        return (
            [{**row, "appId": app_id} for row in COST_ROWS if first_day <= row["date"] <= last_day],
            [
                {**row, "appId": app_id}
                for row in VERSION_ROWS
                if first_day <= row["date"] <= last_day
            ],
        )

    storage = ch_games.storage
    monkeypatch.setattr(costs, "fetch", fetch)
    monkeypatch.setattr(costs, "datetime", fixed_clock.datetime_at(fixed_clock.NOW))
    monkeypatch.setattr(
        storage, "settings", replace(storage.settings, cost_api_url="https://cost.example/api")
    )


ACQUISITION_RANGES = {
    "acquired": ("2026-10-01T00:00:00+00:00", "2026-10-11T00:00:00+00:00"),
    "sdk": MONTH,
    "parity": MONTH,
}


def _acquisition_game(ch_games, acquired, game):
    return acquired if game == "acquired" else getattr(ch_games, game)


def _days(start, end):
    return date.fromisoformat(start[:10]), date.fromisoformat(end[:10]) - timedelta(days=1)


@pytest.mark.parametrize("costed", [False, True], ids=["no-costs", "costs"])
@pytest.mark.parametrize("group_by", acquisition_report.GROUPS)
@pytest.mark.parametrize("chosen", [{}, {"countries": ["DE", "US"]}], ids=["all", "country"])
@pytest.mark.parametrize("game", ["acquired", "sdk", "parity"])
def test_acquisition_matches(ch_games, acquired, request, game, chosen, group_by, costed):
    if costed:
        request.getfixturevalue("with_costs")
    storage, game_id = ch_games.storage, _acquisition_game(ch_games, acquired, game)
    start, end = ACQUISITION_RANGES[game]
    expected = golden(
        lambda: acquisition_report.report(
            storage, game_id, start, end, chosen, *_days(start, end), group_by
        )
    )
    actual = ch_acquisition.report(
        ch_games.clickhouse, storage, game_id, start, end, chosen, *_days(start, end), group_by
    )
    assert not differences(expected, actual)
    if game != "parity" and not chosen:
        assert expected["available"] and expected["rows"]
    if game == "acquired" and costed and not chosen:
        assert expected["cost"]["state"] == "ok" and expected["all_paid"]["cost"]


@pytest.mark.parametrize("costed", [False, True], ids=["no-costs", "costs"])
@pytest.mark.parametrize("campaign", [None, "C1", "C2", "nothing"])
@pytest.mark.parametrize("game", ["acquired", "sdk"])
def test_acquisition_cohorts_match(ch_games, acquired, request, game, campaign, costed):
    if costed:
        request.getfixturevalue("with_costs")
    storage, game_id = ch_games.storage, _acquisition_game(ch_games, acquired, game)
    start, end = ACQUISITION_RANGES[game]
    expected = golden(
        lambda: acquisition_report.cohorts(
            storage, game_id, start, end, {}, *_days(start, end), campaign
        )
    )
    actual = ch_acquisition.cohorts(
        ch_games.clickhouse, storage, game_id, start, end, {}, *_days(start, end), campaign
    )
    assert not differences(expected, actual)
    if game == "acquired" and campaign in (None, "C1"):
        assert expected["days"] and expected["by_calendar_day"]


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_acquisition_with_segments_matches(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    days = _days(*MONTH)
    expected = golden(
        lambda: acquisition_report.report(storage, ch_games.sdk, *MONTH, chosen, *days)
    )
    actual = ch_acquisition.report(
        ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, *days
    )
    assert not differences(expected, actual)


def test_acquisition_routes(ch_games, acquired, apps):
    for path, params in (
        ("insights/acquisition", {"group_by": "media_source"}),
        ("insights/acquisition/cohorts", {"cohort": "C1"}),
    ):
        sqlite, reads = same_answer(
            apps, f"/v1/games/{acquired}/{path}", start="2026-10-01", end="2026-10-10", **params
        )
        assert not differences(sqlite, reads)
        assert sqlite["available"]


# --- Ads --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ad_game(ch_games):
    """An SDK-shaped game (tests/synthetic_sdk.py): every ad's lifecycle with its AD_ID, load
    times and failures, ad-health snapshots, banner money on level results."""
    from ch_load import load_game
    from synthetic_sdk import generate

    storage = ch_games.storage
    game_id = _register(
        storage, GameCreate(name="Ads", bundle_id="com.avn.chads", platform="android")
    )
    for country, batch in generate(6000, seed=3, days=20, lifecycle=True):
        storage.ingest(game_id, Batch.model_validate(batch), country)
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id


AD_WINDOWS = {
    "month": MONTH,
    "week": (timestamp(ANCHOR - timedelta(days=9)), timestamp(ANCHOR - timedelta(days=2))),
    "odd": (
        timestamp(ANCHOR - timedelta(days=6, hours=5, minutes=17)),
        timestamp(ANCHOR - timedelta(days=1, hours=3)),
    ),
}
AD_FILTERS = {
    "none": {},
    "hide_test": FILTERS["hide_test"],
    "country": {"countries": ["US", "IN", "unknown"]},
}


def _ad_cases():
    for game in ("ads", "sdk", "parity"):
        for window in AD_WINDOWS:
            for label in AD_FILTERS:
                yield game, window, label


AD_CASES = list(_ad_cases())
AD_IDS = [f"{game}-{window}-{label}" for game, window, label in AD_CASES]


def _ad_game_id(ch_games, ad_game, game):
    return ad_game if game == "ads" else getattr(ch_games, game)


@pytest.mark.parametrize(("game", "window", "label"), AD_CASES, ids=AD_IDS)
def test_ad_revenue_matches(ch_games, ad_game, game, window, label):
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    chosen = AD_FILTERS[label]
    for group_by, then_by in (
        ("format", None),
        ("placement", "network"),
        ("network", "format"),
        ("ad_unit", None),
        ("country", "platform"),
        ("platform", None),
        ("app_version", "format"),
        ("day", "network"),
    ):
        expected = golden(
            lambda: ads.revenue(storage, game_id, start, end, chosen, group_by, 40, then_by)
        )
        actual = ch_ads.revenue(
            ch_games.clickhouse, storage, game_id, start, end, chosen, group_by, 40, then_by
        )
        assert not differences(expected, actual), (group_by, then_by)
    if game == "ads" and window == "month":
        assert expected["full_screen"]["impressions"] and expected["banner"]["impressions"]


def _some_player(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        found = connection.execute(
            "SELECT coalesce(json_extract(payload, '$.user_id'), json_extract(payload, "
            "'$.device_id')) AS player, count(*) AS n FROM events WHERE name = 'AD_ANALYSIS'"
            " GROUP BY player ORDER BY n DESC, player LIMIT 1"
        ).fetchone()
    return found[0] if found else "nobody"


def _serving_settled(answer):
    """Delivery and placements with the serving groups wanted equally often ordered by value:
    SQLite returned them in no set order (DIFFERENCES.md, "Order of rows that tie (Ads)")."""
    answer = json.loads(json.dumps(answer))
    serving = answer.get("serving") or {}
    serving.get("groups", []).sort(key=lambda row: (-row["wanted"], str(row["value"])))
    return answer


FAILURE_GROUPS = ("ad_units", "countries", "versions", "placements", "top_players")


def _failure_settled(answer):
    """One failure's detail with the values that happened equally often ordered by value: SQLite
    returned them in no set order (DIFFERENCES.md, "Order of rows that tie (Ads)"). Every list
    here is shorter than its limit on the test games, so no tie is cut."""
    answer = json.loads(json.dumps(answer))
    for name in FAILURE_GROUPS:
        if name in answer:
            answer[name].sort(key=lambda row: (-row["times"], str(row["value"])))
    return answer


@pytest.mark.parametrize("one", [False, True], ids=["everyone", "one-player"])
@pytest.mark.parametrize(("game", "window", "label"), AD_CASES, ids=AD_IDS)
def test_ad_states_failures_and_revenue_of_a_player_match(
    ch_games, ad_game, game, window, label, one
):
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    chosen = AD_FILTERS[label]
    player = golden(lambda: _some_player(storage, game_id)) if one else None
    clickhouse = ch_games.clickhouse
    for sqlite_page, ch_page in (
        (ad_report.states, ch_ads.states),
        (ad_report.failures, ch_ads.failures),
    ):
        expected = golden(lambda: sqlite_page(storage, game_id, start, end, chosen, player))
        actual = ch_page(clickhouse, storage, game_id, start, end, chosen, player)
        assert not differences(expected, actual), sqlite_page.__name__
    if one:
        expected = golden(
            lambda: ads.revenue(storage, game_id, start, end, chosen, "network", 40, None, player)
        )
        actual = ch_ads.revenue(
            clickhouse, storage, game_id, start, end, chosen, "network", 40, None, player
        )
        assert not differences(expected, actual)
    failures = golden(lambda: ad_report.failures(storage, game_id, start, end, chosen, player))
    if game == "ads" and window == "month" and not one:
        assert failures["rows"]
    for row in failures["rows"][:6]:
        args = (row["format"], row["kind"], row["reason"], player)
        expected = golden(lambda: ad_report.failure(storage, game_id, start, end, chosen, *args))
        actual = ch_ads.failure(clickhouse, storage, game_id, start, end, chosen, *args)
        assert not differences(_failure_settled(expected), _failure_settled(actual)), args
        assert expected["available"]
    args = ("Interstitial", "blocked", "no such reason", player)
    assert ch_ads.failure(clickhouse, storage, game_id, start, end, chosen, *args) == (
        golden(lambda: ad_report.failure(storage, game_id, start, end, chosen, *args))
    )


@pytest.mark.parametrize("minimum", [ads.MIN_CREATIVE_SHOWS, 2])
@pytest.mark.parametrize(("game", "window", "label"), AD_CASES, ids=AD_IDS)
def test_ad_delivery_placements_and_creatives_match(
    ch_games, ad_game, monkeypatch, game, window, label, minimum
):
    monkeypatch.setattr(ads, "MIN_CREATIVE_SHOWS", minimum)
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    chosen = AD_FILTERS[label]
    for sqlite_page, ch_page, extra in (
        (ads.delivery, ch_ads.delivery, ()),
        (ads.placements, ch_ads.placements, ()),
        (ads.creatives, ch_ads.creatives, (40,)),
    ):
        expected = golden(lambda: sqlite_page(storage, game_id, start, end, chosen, *extra))
        actual = ch_page(ch_games.clickhouse, storage, game_id, start, end, chosen, *extra)
        assert not differences(_serving_settled(expected), _serving_settled(actual)), (
            sqlite_page.__name__
        )
    if game == "sdk" and window == "month" and minimum == 2:
        assert golden(lambda: ads.creatives(storage, game_id, start, end, chosen))["rows"]
    if game == "ads" and window == "month":
        delivered = golden(lambda: ads.delivery(storage, game_id, start, end, chosen))
        assert delivered["load_times"] and delivered["load_failures"]
        assert delivered["health"]["available"] and delivered["serving"]["pacing"]["sessions"]


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_ads_with_segments_match(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    clickhouse, game_id = ch_games.clickhouse, ch_games.sdk
    expected = golden(
        lambda: ads.revenue(storage, game_id, *MONTH, chosen, "placement", 40, "format")
    )
    actual = ch_ads.revenue(clickhouse, storage, game_id, *MONTH, chosen, "placement", 40, "format")
    assert not differences(expected, actual)
    for sqlite_page, ch_page in (
        (ads.delivery, ch_ads.delivery),
        (ad_report.states, ch_ads.states),
        (ad_report.failures, ch_ads.failures),
    ):
        expected = golden(lambda: sqlite_page(storage, game_id, *MONTH, chosen))
        actual = ch_page(clickhouse, storage, game_id, *MONTH, chosen)
        assert not differences(_serving_settled(expected), _serving_settled(actual)), (
            sqlite_page.__name__
        )


def test_ads_routes(ch_games, ad_game, apps):
    days = {"start": "2026-09-10", "end": "2026-09-29"}
    base = f"/v1/games/{ad_game}/insights/ads"
    failures = None
    for path, params in (
        ("revenue", {"group_by": "network", "then_by": "format"}),
        ("delivery", {}),
        ("placements", {}),
        ("creatives", {}),
        ("states", {}),
        ("failures", {}),
    ):
        sqlite, reads = same_answer(apps, f"{base}/{path}", **days, **params)
        assert not differences(_serving_settled(sqlite), _serving_settled(reads)), path
        if path == "failures":
            failures = sqlite
    row = failures["rows"][0]
    sqlite, reads = same_answer(
        apps,
        f"{base}/failure",
        **days,
        format=row["format"],
        kind=row["kind"],
        reason=row["reason"],
    )
    assert not differences(_failure_settled(sqlite), _failure_settled(reads))
    assert sqlite["available"]


# --- Version data, device specs ---------------------------------------------------------------


@pytest.mark.parametrize("game", ["ads", "sdk", "parity", "mapped"])
def test_version_data_matches(ch_games, ad_game, mapped, game):
    storage = ch_games.storage
    game_id = mapped if game == "mapped" else _ad_game_id(ch_games, ad_game, game)
    expected = golden(lambda: cleanup.versions(storage, game_id))
    actual = ch_versions.versions(ch_games.clickhouse, storage, game_id)
    if game == "parity":
        # The old row with "app_version": 7 (DIFFERENCES.md, "Envelope values that were
        # numbers"): SQLite read its text '7' here too, so only its place in the order differs.
        expected["versions"].sort(key=lambda row: row["app_version"])
    assert not differences(expected, actual)
    assert expected["versions"]


def _players_with_models(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT coalesce(json_extract(payload, '$.user_id'),"
                " json_extract(payload, '$.device_id')) FROM events ORDER BY 1 LIMIT 25"
            )
        ]


@pytest.fixture(scope="module")
def devices(ch_games):
    """Wave A's device game: models sent as text and as numbers, several session starts."""
    return _made_game(ch_games, "DeviceSpecs", _device_batches(), country="IN")


def _specs_or_refusal(storage, game_id, player):
    try:
        return device_specs.for_player(storage, game_id, player)
    except device_specs.DeviceSpecsNotFound as error:
        return {"refused": str(error)}


@pytest.mark.parametrize("game", ["ads", "sdk", "devices"])
def test_device_specs_match(ch_games, ad_game, devices, monkeypatch, game):
    monkeypatch.setattr(device_specs, "lookup", lambda model: {"looked_up": model.lower()})
    storage = ch_games.storage
    game_id = devices if game == "devices" else _ad_game_id(ch_games, ad_game, game)
    found = 0
    for player in [*golden(lambda: _players_with_models(storage, game_id)), "nobody"]:
        expected = golden(lambda: _specs_or_refusal(storage, game_id, player))
        if "refused" in expected:
            with pytest.raises(device_specs.DeviceSpecsNotFound, match=expected["refused"]):
                ch_device_specs.for_player(ch_games.clickhouse, storage, game_id, player)
            continue
        found += 1
        assert ch_device_specs.for_player(ch_games.clickhouse, storage, game_id, player) == (
            expected
        )
    assert found or game == "sdk"


def test_version_data_and_device_specs_routes(ch_games, ad_game, apps, monkeypatch):
    monkeypatch.setattr(device_specs, "lookup", lambda model: {"looked_up": model})
    sqlite, reads = same_answer(apps, f"/v1/games/{ad_game}/versions")
    assert not differences(sqlite, reads) and sqlite["versions"]
    player = golden(lambda: _players_with_models(ch_games.storage, ad_game))[0]
    path = f"/v1/games/{ad_game}/insights/device-specs"
    sqlite, reads = same_answer(apps, path, player=player)
    assert reads == sqlite
    for client in apps:
        assert client.get(path, params={"player": "nobody"}, headers=AUTH).status_code == 404


# --- Funnels ----------------------------------------------------------------------------------

FUNNELS = {
    "opens": {"steps": [{"event": "first_open"}, {"event": "level_start"}]},
    "levels": {
        "steps": [
            {"event": "session_start"},
            {"event": "level_start", "param": "level", "op": "gte", "value": "2"},
            {"event": "level_complete"},
            {"event": "session_end"},
        ],
    },
    "session-window": {
        "steps": [
            {"event": "session_start"},
            {"event": "level_start"},
            {"event": "ad_show", "param": "format", "op": "ne", "value": "banner"},
        ],
        "scope": "session",
        "window_hours": 0.25,
    },
    "sdk-levels": {
        "steps": [
            {"event": "LEVEL_ANALYSIS", "param": "STATE", "op": "eq", "value": "Started"},
            {"event": "LEVEL_ANALYSIS", "param": "STATE", "op": "eq", "value": "Completed"},
            {"event": "AD_ANALYSIS", "param": "STATE", "op": "contains", "value": "show"},
            {"event": "LEVEL_ANALYSIS", "param": "LEVEL_NUMBER", "op": "gt", "value": "3"},
        ],
        "window_hours": 2,
    },
    "sdk-sessions": {
        "steps": [
            {"event": "session_start"},
            {"event": "AD_ANALYSIS", "param": "FORMAT", "op": "exists"},
            {"event": "session_end"},
        ],
        "scope": "session",
    },
}
BREAKDOWNS = [None, "app_version", "country", "environment", "build", "platform"]


def _funnel_cases():
    for game in ("parity", "sdk", "ads"):
        for name in FUNNELS:
            if game != "parity" and name in ("levels", "session-window"):
                continue
            for window in ("month", "odd"):
                yield game, name, window


@pytest.mark.parametrize("label", ["none", "hide_test", "country"])
@pytest.mark.parametrize(("game", "name", "window"), list(_funnel_cases()), ids=str)
def test_funnel_matches(ch_games, ad_game, game, name, window, label):
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    for breakdown in BREAKDOWNS:
        query = {**FUNNELS[name], "breakdown": breakdown, "filters": AD_FILTERS[label]}
        expected = golden(lambda: insights.funnel(storage, game_id, start, end, query))
        actual = ch_funnel.funnel(ch_games.clickhouse, storage, game_id, start, end, query)
        assert not differences(expected, actual), breakdown
    meant_for = (game == "parity") == (not name.startswith("sdk"))
    if label == "none" and window == "month" and meant_for and name != "sdk-levels":
        assert expected["steps"][1]["players"]


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_funnel_with_segments_matches(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    query = {**FUNNELS["sdk-sessions"], "breakdown": "country", "filters": chosen}
    expected = golden(lambda: insights.funnel(storage, ch_games.sdk, *MONTH, query))
    actual = ch_funnel.funnel(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, query)
    assert not differences(expected, actual)


def test_funnel_route(ch_games, apps):
    body = {
        "start": "2026-09-01",
        "end": "2026-09-29",
        "steps": FUNNELS["opens"]["steps"],
        "breakdown": "app_version",
        "filters": {"exclude_environments": ["editor"]},
    }
    sqlite, reads = _posted(apps, f"/v1/games/{ch_games.parity}/insights/funnel", body)
    assert not differences(sqlite, reads) and sqlite["steps"][0]["players"]


# --- Story ------------------------------------------------------------------------------------


def _story_players(storage, game_id, count=4, start="", end="9999"):
    """The players with the most events in [start, end)."""
    with storage.connect(storage.game_path(game_id)) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT coalesce(json_extract(payload, '$.user_id'),"
                " json_extract(payload, '$.device_id')) AS player FROM events"
                " WHERE player IS NOT NULL AND client_ts >= ? AND client_ts < ?"
                " GROUP BY player ORDER BY count(*) DESC, player"
                f" LIMIT {count}",
                (start, end),
            )
        ]


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("window", ["month", "odd"])
@pytest.mark.parametrize("game", ["parity", "sdk", "ads", "devices"])
def test_story_matches(ch_games, ad_game, devices, game, window, hidden):
    storage = ch_games.storage
    game_id = devices if game == "devices" else _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    told = 0
    for player in [*golden(lambda: _story_players(storage, game_id, 4, start, end)), "nobody"]:
        expected = golden(
            lambda: journeys.player_story(storage, game_id, player, start, end, hidden)
        )
        actual = ch_story.player_story(
            ch_games.clickhouse, storage, game_id, player, start, end, hidden
        )
        assert not differences(expected, actual), player
        told += bool(expected["chapters"])
    assert told


def test_story_route(ch_games, apps):
    player = golden(lambda: _story_players(ch_games.storage, ch_games.parity, 1))[0]
    path = f"/v1/games/{ch_games.parity}/insights/story"
    sqlite, reads = same_answer(
        apps, path, player=player, start="2026-08-20", end="2026-09-29", hidden="true"
    )
    assert not differences(sqlite, reads) and sqlite["chapters"]


# --- Who stays ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def planted(ch_games):
    """tests/test_separators.py's game: a first-day fact planted to go with coming back and paying,
    an ad that changes nothing, three countries, and ten players whose day 7 is not over."""
    from ch_load import load_game
    from test_separators import COUNTRIES
    from test_separators import _events as planted_events

    storage = ch_games.storage
    game_id = _register(
        storage, GameCreate(name="Planted", bundle_id="com.avn.chplanted", platform="android")
    )
    everything = planted_events()
    for country in COUNTRIES:
        events = [e for c, e in everything if c == country]
        for first in range(0, len(events), 400):
            batch = Batch.model_validate({"events": events[first : first + 400]})
            storage.ingest(game_id, batch, country)
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id


SEPARATOR_WINDOWS = {
    **AD_WINDOWS,
    "planted": ("2026-10-01T00:00:00.000000Z", "2026-10-21T00:00:00.000000Z"),
    "all": ("2020-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000000Z"),
}
SEPARATOR_QUESTIONS = [
    ("day_7", 1),
    ("day_1", 1),
    ("day_3", 3),
    ("day_7", 2),
    ("pays", 1),
    ("pays", 3),
]


@pytest.mark.parametrize("window", ["month", "odd", "all"])
@pytest.mark.parametrize("label", ["none", "hide_test", "country"])
@pytest.mark.parametrize("game", ["parity", "sdk", "ads", "planted"])
def test_who_stays_matches(ch_games, ad_game, planted, game, window, label):
    storage = ch_games.storage
    game_id = planted if game == "planted" else _ad_game_id(ch_games, ad_game, game)
    start, end = SEPARATOR_WINDOWS["planted" if game == "planted" and window == "month" else window]
    chosen = AD_FILTERS[label]
    for outcome, window_days in SEPARATOR_QUESTIONS:
        expected = golden(
            lambda: separators.analyse(storage, game_id, start, end, chosen, outcome, window_days)
        )
        actual = ch_separators.analyse(
            ch_games.clickhouse, storage, game_id, start, end, chosen, outcome, window_days
        )
        assert not differences(expected, actual), (outcome, window_days)


@pytest.mark.parametrize("window", ["month", "week", "all"])
@pytest.mark.parametrize("label", ["none", "country"])
@pytest.mark.parametrize("game", ["parity", "sdk", "ads"])
def test_who_stays_matches_with_low_limits(ch_games, ad_game, monkeypatch, game, window, label):
    """The test games have too few new players for the real limits: with tiny ones every kind of
    fact (events, at least the usual count, sessions, each category) is reported or set aside as
    a duplicate, so both paths must agree on all of them."""
    monkeypatch.setattr(separators, "MIN_GROUP", 2)
    monkeypatch.setattr(separators, "MIN_POINTS", 0.5)
    monkeypatch.setattr(separators, "Z", 0.3)
    monkeypatch.setattr(separators, "MAX_SHOWN", 1000)
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = SEPARATOR_WINDOWS[window]
    found = 0
    for outcome, window_days in SEPARATOR_QUESTIONS:
        expected = golden(
            lambda: separators.analyse(
                storage, game_id, start, end, AD_FILTERS[label], outcome, window_days
            )
        )
        actual = ch_separators.analyse(
            ch_games.clickhouse,
            storage,
            game_id,
            start,
            end,
            AD_FILTERS[label],
            outcome,
            window_days,
        )
        assert not differences(expected, actual), (outcome, window_days)
        found += len(expected.get("more_likely", [])) + len(expected.get("less_likely", []))
    assert found or window == "week"


@pytest.mark.parametrize("game", ["sdk", "ads"])
def test_churn_early_facts_come_from_clickhouse(ch_games, ad_game, monkeypatch, game):
    """Churn risk's first-day notes rest on Who stays: with tiny limits it finds facts in the test
    games, and both paths name the same missing behaviour for the same players."""
    monkeypatch.setattr(separators, "MIN_GROUP", 2)
    monkeypatch.setattr(separators, "MIN_POINTS", 0.5)
    monkeypatch.setattr(separators, "Z", 0.3)
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    asked = []
    real = ch_separators.analyse

    def spied(*args):
        asked.append(args[2])
        return real(*args)

    monkeypatch.setattr(ch_separators, "analyse", spied)
    expected = golden(lambda: churn_risk.at_risk(storage, game_id, "any", 100))
    actual = ch_churn.at_risk(ch_games.clickhouse, storage, game_id, "any", 100)
    assert not differences(expected, actual)
    assert asked == [game_id]
    assert any(row.get("note") for row in expected["players"])


def test_who_stays_finds_the_planted_fact(ch_games, planted):
    start, end = SEPARATOR_WINDOWS["planted"]
    data = ch_separators.analyse(ch_games.clickhouse, ch_games.storage, planted, start, end, {})
    assert data["players"] == 400 and data["more_likely"]


def test_who_stays_route(ch_games, apps, planted):
    path = f"/v1/games/{planted}/insights/separators"
    for outcome in ("day_7", "pays"):
        sqlite, reads = same_answer(
            apps, path, start="2026-10-01", end="2026-10-20", outcome=outcome
        )
        assert not differences(sqlite, reads) and sqlite["available"]


# --- Journeys ----------------------------------------------------------------------------------


JOURNEY_VARIANTS = {
    "session": {},
    "all": {"span": "all"},
    "window": {"window_hours": 0.5, "span": "all"},
    "ignore": {"ignore": ["session_end", "AD_ANALYSIS", "ad_show"]},
    "middle": {"route_from": 2, "route_to": 3, "window_hours": 6},
}


def _journey_cases():
    for game, name, window in _funnel_cases():
        for variant in JOURNEY_VARIANTS:
            if variant == "middle" and len(FUNNELS[name]["steps"]) < 3:
                continue
            yield game, name, window, variant


def _drills(answer):
    """The drill-down targets of a Journeys answer: every journey and every exit listed."""
    for item in answer.get("journeys", []):
        yield {"steps": item["steps"], "status": item["status"]}
    for item in answer.get("exits", []):
        yield {"exit": item["label"]}
    yield {"exit": "nothing like this"}


def _same_journeys(ch_games, storage, game_id, start, end, query, every_flow=True):
    """Both Journeys answers, both drill-downs of the first target, and every player's flow (the
    drill-downs of every other target are journeys.players_answer over those same flows). Without
    `every_flow`, only the answers and the first drill-down."""
    expected = golden(lambda: journeys.journeys(storage, game_id, start, end, query))
    actual = ch_journeys.journeys_page(ch_games.clickhouse, storage, game_id, start, end, query)
    assert not differences(expected, actual)
    if not every_flow:
        drill = {**query, "target": next(_drills(expected))}
        assert not differences(
            golden(lambda: journeys.journey_players(storage, game_id, start, end, drill)),
            ch_journeys.journey_players(ch_games.clickhouse, storage, game_id, start, end, drill),
        )
        return expected
    flows = golden(lambda: journeys._player_flows(storage, game_id, start, end, query))[0]
    ch_flows = ch_journeys.player_flows(ch_games.clickhouse, storage, game_id, start, end, query)[0]
    assert not differences(
        [{**flow, "signature": list(flow["signature"])} for flow in flows],
        [{**flow, "signature": list(flow["signature"])} for flow in ch_flows],
    )
    for number, target in enumerate(_drills(expected)):
        if number:
            assert not differences(
                journeys.players_answer(flows, target), journeys.players_answer(ch_flows, target)
            )
            continue
        drill = {**query, "target": target}
        assert not differences(
            golden(lambda: journeys.journey_players(storage, game_id, start, end, drill)),
            ch_journeys.journey_players(ch_games.clickhouse, storage, game_id, start, end, drill),
        )
    return expected


@pytest.mark.parametrize("label", ["none", "country"])
@pytest.mark.parametrize(("game", "name", "window", "variant"), list(_journey_cases()), ids=str)
def test_journeys_match(ch_games, ad_game, game, name, window, variant, label):
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    start, end = AD_WINDOWS[window]
    query = {**FUNNELS[name], **JOURNEY_VARIANTS[variant], "filters": AD_FILTERS[label]}
    # Every player's flow once per case, without the label filter (the answers cover it).
    expected = _same_journeys(ch_games, storage, game_id, start, end, query, label == "none")
    meant_for = (game == "parity") == (not name.startswith("sdk"))
    if label == "none" and window == "month" and meant_for and variant == "session":
        assert expected["started"]


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_journeys_cut_long_walks_the_same(ch_games, ad_game, monkeypatch, game):
    """A walk ends `continued` after MAX_PLAYER_EVENTS events on both paths."""
    monkeypatch.setattr(journeys, "MAX_PLAYER_EVENTS", 3)
    storage, game_id = ch_games.storage, _ad_game_id(ch_games, ad_game, game)
    name = "opens" if game == "parity" else "sdk-levels"
    for variant in ("all", "window"):
        query = {**FUNNELS[name], **JOURNEY_VARIANTS[variant], "filters": {}}
        expected = _same_journeys(ch_games, storage, game_id, *MONTH, query)
        if variant == "all":
            assert expected["continued"]


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_journeys_with_segments_match(ch_games, kind, key):
    query = {**FUNNELS["sdk-sessions"], "span": "all", "filters": _segment_filters(kind, key)}
    _same_journeys(ch_games, ch_games.storage, ch_games.sdk, *MONTH, query)


def _posted(apps, path, body):
    def ask(client):
        response = client.post(path, json=body, headers=AUTH)
        assert response.status_code == 200, response.text
        return response.json()

    sqlite, reads = apps
    return [golden(lambda: ask(sqlite)), ask(reads)]


def test_journeys_routes(ch_games, apps):
    path = f"/v1/games/{ch_games.parity}/insights/journeys"
    body = {**FUNNELS["levels"], "start": "2026-08-20", "end": "2026-09-29", "span": "all"}
    sqlite, reads = _posted(apps, path, body)
    assert not differences(sqlite, reads) and sqlite["journeys"]
    route = sqlite["journeys"][0]
    drill = {**body, "target": {"steps": route["steps"], "status": route["status"]}}
    sqlite, reads = _posted(apps, f"{path}/players", drill)
    assert not differences(sqlite, reads) and sqlite["players"]


def test_no_size_refusal(ch_games, monkeypatch):
    """DIFFERENCES.md, "No size refusal" (Funnels, Journeys): past MAX_FUNNEL_EVENTS events SQLite
    refuses with a 400; ClickHouse answers."""
    from fastapi import HTTPException

    monkeypatch.setattr(insights, "MAX_FUNNEL_EVENTS", 5)
    monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", 5)
    storage, game_id, clickhouse = ch_games.storage, ch_games.parity, ch_games.clickhouse
    query = {**FUNNELS["levels"], "filters": {}}
    asked = [
        (insights.funnel, ch_funnel.funnel, (query,)),
        (journeys.journeys, ch_journeys.journeys_page, (query,)),
    ]
    for sqlite, reads, extra in asked:
        with pytest.raises(HTTPException) as refused:
            sqlite(storage, game_id, *MONTH, *extra)
        assert refused.value.status_code == 400
        assert reads(clickhouse, storage, game_id, *MONTH, *extra)


def test_ecpm_ignores_the_order_revenue_was_added_in():
    # 0.011445 summed in another order can come out one bit lower; unrounded, that was 11.44
    # on one path and 11.45 on the other.
    lower = math.nextafter(0.011445, 0)
    assert ads._ecpm(lower, 1) == ads._ecpm(0.011445, 1) == 11.45
    assert ads._ecpm(None, 3) == 0.0 and ads._ecpm(1.0, 0) is None
