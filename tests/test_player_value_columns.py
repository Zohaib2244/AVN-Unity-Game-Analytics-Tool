"""Players value columns: the value a parameter had on a player's latest / first / most common
matching event (PlayerMetric agg value_last / value_first / value_common), e.g. the ITEM of
SCREEN_ANALYSIS where SCREEN = rate_us."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from avn_analytics import rules
from avn_analytics.api import create_app
from avn_analytics.config import Settings

TOKEN = "test-admin-token-" + "v" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DAY = {"start": "2026-10-04", "end": "2026-10-04"}


@pytest.fixture(params=["facts", "legacy"])
def backend(tmp_path, request):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN)
    with TestClient(create_app(settings, admin=True)) as admin:
        with TestClient(create_app(settings)) as ingest:
            response = admin.post(
                "/v1/games",
                headers=AUTH,
                json={"name": "Sole", "bundle_id": "com.avn.sole", "platform": "android"},
            )
            assert response.status_code == 201, response.text
            yield admin, ingest, response.json()


def screen(player, at, **params):
    return {
        "event_id": str(uuid4()),
        "name": "SCREEN_ANALYSIS",
        "params": params,
        "device_id": player,
        "session_id": f"{player}-1",
        "app_version": "1.0",
        "build": "1",
        "platform": "android",
        "client_ts": f"2026-10-04T{at}:00Z",
    }


def send(ingest, game, events):
    response = ingest.post(
        "/v1/events", headers={"X-API-Key": game["key"]["api_key"]}, json={"events": events}
    )
    assert response.status_code == 200, response.text


def listing(admin, game, metrics, **params):
    response = admin.get(
        f"/v1/games/{game['id']}/insights/players",
        params={**DAY, "rules": json.dumps({"metrics": metrics}), **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


def values(data):
    return {row["player"]: row["metrics"][0] for row in data["players"]}


def order(data):
    return [row["player"] for row in data["players"]]


RATING = {"event": "SCREEN_ANALYSIS", "param": "SCREEN", "op": "eq", "value": "rate_us"}


def rated_game(ingest, game):
    send(
        ingest,
        game,
        [
            # rater rated 4, then 2, then 4 again, then 3 (sent as text): latest 3, first 4,
            # most common 4. Their later home screen has an ITEM too, which isn't a rating.
            screen("rater", "09:00", SCREEN="rate_us", ITEM=4),
            screen("rater", "09:10", SCREEN="rate_us", ITEM=2),
            screen("rater", "09:20", SCREEN="rate_us", ITEM=4),
            screen("rater", "09:30", SCREEN="rate_us", ITEM="3"),
            screen("rater", "09:40", SCREEN="home", ITEM=9),
            screen("fan", "09:05", SCREEN="rate_us", ITEM=5),
            # saw the rating screen but never chose: no ITEM, so no value
            screen("shy", "09:05", SCREEN="rate_us"),
            screen("browser", "09:50", SCREEN="home", ITEM=1),
        ],
    )


def test_value_of_another_parameter_latest_first_and_most_common(backend):
    admin, ingest, game = backend
    rated_game(ingest, game)
    latest = values(listing(admin, game, [{**RATING, "agg": "value_last", "of": "ITEM"}]))
    assert latest == {"rater": 3, "fan": 5, "shy": None, "browser": None}
    first = values(listing(admin, game, [{**RATING, "agg": "value_first", "of": "ITEM"}]))
    assert first == {"rater": 4, "fan": 5, "shy": None, "browser": None}
    common = values(listing(admin, game, [{**RATING, "agg": "value_common", "of": "ITEM"}]))
    assert common == {"rater": 4, "fan": 5, "shy": None, "browser": None}
    # without the condition on SCREEN, the latest ITEM is the home screen's
    anything = {"event": "SCREEN_ANALYSIS", "agg": "value_last", "of": "ITEM"}
    assert values(listing(admin, game, [anything]))["rater"] == 9


def test_value_columns_sort_numbers_as_numbers_with_no_value_last(backend):
    admin, ingest, game = backend
    send(
        ingest,
        game,
        [
            screen("nine", "09:00", SCREEN="rate_us", ITEM="9"),
            screen("ten", "09:00", SCREEN="rate_us", ITEM="10"),
            screen("two", "09:00", SCREEN="rate_us", ITEM=2.5),
            screen("none", "09:00", SCREEN="home"),
        ],
    )
    metric = [{**RATING, "agg": "value_last", "of": "ITEM"}]
    down = listing(admin, game, metric, sort="metric0", order="desc")
    assert order(down) == ["ten", "nine", "two", "none"]
    assert [row["metrics"][0] for row in down["players"]] == [10, 9, 2.5, None]
    up = listing(admin, game, metric, sort="metric0", order="asc")
    assert order(up) == ["two", "nine", "ten", "none"]
    paged = listing(admin, game, metric, sort="metric0", order="asc", offset=3)
    assert order(paged) == ["none"]


def test_value_columns_with_any_text_sort_as_text(backend):
    admin, ingest, game = backend
    send(
        ingest,
        game,
        [
            screen("ten", "09:00", SCREEN="rate_us", ITEM="10"),
            screen("nine", "09:00", SCREEN="rate_us", ITEM=9),
            screen("skip", "09:00", SCREEN="rate_us", ITEM="later"),
            screen("none", "09:00", SCREEN="home"),
        ],
    )
    metric = [{**RATING, "agg": "value_last", "of": "ITEM"}]
    up = listing(admin, game, metric, sort="metric0", order="asc")
    assert order(up) == ["ten", "nine", "skip", "none"]  # "10" < "9" < "later" as text
    assert [row["metrics"][0] for row in up["players"]] == ["10", "9", "later", None]
    down = listing(admin, game, metric, sort="metric0", order="desc")
    assert order(down) == ["skip", "nine", "ten", "none"]
    # text-only values sort alphabetically too
    words = [{"event": "SCREEN_ANALYSIS", "agg": "value_last", "of": "SCREEN"}]
    by_screen = listing(admin, game, words, sort="metric0", order="desc")
    assert {row["metrics"][0] for row in by_screen["players"]} == {"rate_us", "home"}
    assert by_screen["players"][-1]["metrics"][0] == "home"


def test_value_columns_take_more_parameter_tests(backend):
    admin, ingest, game = backend
    send(
        ingest,
        game,
        [
            screen("rater", "09:00", SCREEN="rate_us", SOURCE="popup", ITEM=5),
            screen("rater", "09:10", SCREEN="rate_us", SOURCE="settings", ITEM=1),
        ],
    )
    popup = {
        **RATING,
        "tests": [{"param": "SOURCE", "op": "eq", "value": "popup"}],
        "agg": "value_last",
        "of": "ITEM",
    }
    assert values(listing(admin, game, [popup])) == {"rater": 5}
    counted = {**popup, "agg": "count"}
    assert values(listing(admin, game, [counted])) == {"rater": 1}


def test_value_columns_need_a_parameter_to_show(backend):
    admin, _, game = backend
    response = admin.get(
        f"/v1/games/{game['id']}/insights/players",
        params={
            **DAY,
            "rules": json.dumps({"metrics": [{"event": "SCREEN_ANALYSIS", "agg": "value_last"}]}),
        },
    )
    assert response.status_code == 400 and "parameter to show" in response.text
    # the parameter tested is the one shown when `of` is left out
    from avn_analytics.ch.pages.players_list import _value_of

    assert _value_of({**RATING, "agg": "value_last"}) == "SCREEN"


def test_metric_value_reads_numbers_text_and_flags():
    mark = rules.VALUE_MARK
    assert rules.metric_value(None) is None
    assert rules.metric_value(f"t{mark}3") == 3
    assert rules.metric_value(f't{mark}"3"') == 3
    assert rules.metric_value(f't{mark}"2.5"') == 2.5
    assert rules.metric_value(f't{mark}" 3"') == " 3"
    assert rules.metric_value(f't{mark}"1_000"') == "1_000"
    assert rules.metric_value(f't{mark}"rate_us"') == "rate_us"
    assert rules.metric_value(f"t{mark}true") == "true"
    assert rules.metric_value(f't{mark}{{"a":1}}') == '{"a":1}'
    assert rules.sql_text(3) == "3" and rules.sql_text(2.5) == "2.5"
    assert rules.sql_text(3.0) == "3.0"
