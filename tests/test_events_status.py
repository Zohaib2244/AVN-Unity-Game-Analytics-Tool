"""GET /v1/events on the collection app: the editor plugin's "is my game sending data?" check."""

import time
from datetime import UTC, datetime, timedelta

import pytest
from test_connect import AUTH, event, make_stack  # noqa: F401 (fixtures and helpers)


@pytest.fixture
def stack(tmp_path, monkeypatch):
    yield from make_stack(tmp_path, monkeypatch)


def key_of(stack, platform="android"):
    answer = stack.call(stack.new_token()).json()
    return answer["platforms"][platform]["api_key"], answer


def now_event(**changes):
    """An event whose own clock is right (the check reads by client date, then receipt time)."""
    return event(client_ts=datetime.now(UTC).isoformat(), **changes)


def status(stack, key):
    """One status call, past the per-key limit and the answer cache (tests of those are apart)."""
    stack.ingest.app.state.status_calls.clear()
    stack.storage._status.clear()
    return stack.ingest.get("/v1/events", headers={"X-API-Key": key})


SHAPE = {
    "last_event_at",
    "last_event_name",
    "last_platform",
    "last_app_version",
    "events_last_hour",
}


def test_needs_a_working_key(stack):
    assert stack.ingest.get("/v1/events").status_code == 401
    bad = stack.ingest.get("/v1/events", headers={"X-API-Key": "avn_nope"})
    assert bad.status_code == 401 and bad.json()["detail"] == "Invalid API key"


def test_a_game_without_events_answers_nulls_and_zero(stack):
    key, _ = key_of(stack)  # a pending game's key works, as for POST
    response = status(stack, key)
    assert response.status_code == 200
    assert response.json() == {
        "last_event_at": None,
        "last_event_name": None,
        "last_platform": None,
        "last_app_version": None,
        "events_last_hour": 0,
    }


def test_answers_the_newest_event_and_the_hour_count(stack):
    key, _ = key_of(stack)
    first = stack.send(
        key, [now_event(name="first"), now_event(name="editor", environment="editor")]
    )
    assert first.status_code == 200
    time.sleep(0.05)
    sent = stack.send(
        key,
        [now_event(name="newest", platform="ios", app_version="2.0.0", environment="development")],
    )
    assert sent.status_code == 200
    response = status(stack, key)
    assert response.status_code == 200
    answer = response.json()
    assert set(answer) == SHAPE
    assert answer["last_event_name"] == "newest"
    assert answer["last_platform"] == "ios"
    assert answer["last_app_version"] == "2.0.0"
    assert answer["events_last_hour"] == 3  # editor and development events count too
    at = datetime.fromisoformat(answer["last_event_at"])
    assert at.tzinfo is not None and abs(datetime.now(UTC) - at) < timedelta(minutes=1)


def test_events_older_than_an_hour_are_not_counted(stack):
    key, answer = key_of(stack)
    game_id = answer["platforms"]["android"]["game_id"]
    stack.send(key, [now_event(name="now")])
    # Two events received long ago: 3 hours and 3 days. The newest is still the one just sent.
    for name, age in (("hours_ago", timedelta(hours=3)), ("days_ago", timedelta(days=3))):
        stack.storage.clickhouse.writer.command(
            "INSERT INTO events (game_id, event_id, name, client_time, server_time, session_id,"
            " app_version, build, platform, device_id, raw) SELECT %(g)s, %(e)s, %(n)s,"
            " now64(6) - %(a)s, now64(6) - %(a)s, 's', '1', '1', 'android', 'd', '{}'",
            parameters={"g": game_id, "e": name, "n": name, "a": int(age.total_seconds())},
        )
    result = status(stack, key).json()
    assert result["last_event_name"] == "now" and result["events_last_hour"] == 1


def test_only_the_last_seven_days_are_searched(stack):
    key, answer = key_of(stack)
    game_id = answer["platforms"]["android"]["game_id"]
    stack.storage.clickhouse.writer.command(
        "INSERT INTO events (game_id, event_id, name, client_time, server_time, session_id,"
        " app_version, build, platform, device_id, raw) SELECT %(g)s, 'old', 'old',"
        " now64(6) - INTERVAL 9 DAY, now64(6) - INTERVAL 9 DAY, 's', '1', '1', 'android', 'd',"
        " '{}'",
        parameters={"g": game_id},
    )
    result = status(stack, key).json()
    assert result["last_event_at"] is None and result["events_last_hour"] == 0


def test_another_games_events_are_not_seen(stack):
    key, _ = key_of(stack)
    other, _ = key_of(stack, "ios")  # same request: a different game for iOS
    stack.send(other, [now_event(name="elsewhere")])
    assert status(stack, key).json()["last_event_name"] is None


def test_a_denied_game_gets_the_same_401(stack):
    key, answer = key_of(stack)
    assert status(stack, key).status_code == 200
    stack.admin.post(f"/v1/connect/requests/{answer['request_id']}/deny", headers=AUTH)
    time.sleep(1.2)  # the ingest app learns of a decision within about a second
    response = status(stack, key)
    assert response.status_code == 401 and response.json()["detail"] == "Invalid API key"


def test_the_answer_is_kept_five_seconds_and_calls_are_limited_per_key(stack):
    key, _ = key_of(stack)
    headers = {"X-API-Key": key}
    assert status(stack, key).json()["events_last_hour"] == 0
    stack.send(key, [now_event()])
    stack.ingest.app.state.status_calls.clear()  # past the limit, still inside the cache
    assert stack.ingest.get("/v1/events", headers=headers).json()["events_last_hour"] == 0
    limited = stack.ingest.get("/v1/events", headers=headers)  # a second call in the same second
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
    # The check does not spend the key's budget for batches.
    for _ in range(3):
        assert stack.send(key, [event()]).status_code == 200


def test_the_admin_app_has_no_such_route(stack):
    response = stack.admin.get("/v1/events", headers={**AUTH, "X-API-Key": "avn_x"})
    assert response.status_code in (404, 405)
    assert "events_last_hour" not in response.text


def test_an_event_with_a_very_old_client_clock_is_not_seen(stack):
    """The read is bounded by client date (the table's order) as well as receipt time."""
    key, _ = key_of(stack)
    stack.send(key, [event(client_ts="2020-01-01T00:00:00Z")])
    assert status(stack, key).json()["last_event_at"] is None
