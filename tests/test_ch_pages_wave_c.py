"""Wave C pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Same method as tests/test_ch_pages_wave_a.py: each page's ClickHouse function and today's SQLite
function are asked the same question over the test games (tests/conftest.py ch_games, plus small
games made here for what those don't send), and the routes through two admin apps, one per
AVN_READS value. Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and
a test here pins it.
"""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from ch_pages import both_apps, differences, same_answer
from parity import FILTERS
from synthetic import ANCHOR
from test_ch_filters import _segment_filters
from test_ch_pages_wave_a import CASE_IDS, CASES, MONTH, SEGMENTED, _register

from avn_analytics import acquisition_report, costs, insights
from avn_analytics.ch.pages import acquisition as ch_acquisition
from avn_analytics.ch.pages import retention as ch_retention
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
    expected = insights.retention(storage, game_id, start, end, chosen, offset)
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
    expected = insights.retention(storage, mapped, start, end, chosen, offset)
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
    expected = insights.retention(storage, ch_games.sdk, *MONTH, chosen, 0)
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
    expected = acquisition_report.report(
        storage, game_id, start, end, chosen, *_days(start, end), group_by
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
    expected = acquisition_report.cohorts(
        storage, game_id, start, end, {}, *_days(start, end), campaign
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
    expected = acquisition_report.report(storage, ch_games.sdk, *MONTH, chosen, *days)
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
