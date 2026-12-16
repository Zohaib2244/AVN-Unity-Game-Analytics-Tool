"""Remote Config: the draft, publishing, what a game is served, roles and health."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_backend import ADMIN_EMAIL, AUTH, TOKEN, register
from test_backend import team as team  # noqa: F401 - the fixture

from avn_analytics import features, remote_config
from avn_analytics.api import create_app
from avn_analytics.config import Settings


@pytest.fixture
def apps(tmp_path, monkeypatch):
    # The two apps are separate processes on a server; don't wait for their caches here.
    monkeypatch.setattr(remote_config, "SNAPSHOT_CHECK_SECONDS", 0)
    monkeypatch.setattr(features, "CACHE_SECONDS", 0)
    settings = Settings(
        data_dir=tmp_path,
        admin_token=TOKEN,
        clickhouse_database=f"test_{uuid4().hex}",
    )
    with TestClient(create_app(settings, admin=True)) as admin:
        with TestClient(create_app(settings)) as ingest:
            yield admin, ingest


def setup(admin, *, on=True):
    game = register(admin)
    if on:
        url = f"/v1/games/{game['id']}/features/remote_config"
        assert admin.put(url, headers=AUTH, json={"enabled": True}).status_code == 200
    return game, f"/v1/games/{game['id']}/remote-config"


def variable(admin, base, key, kind, default, **extra):
    response = admin.put(
        f"{base}/variables/{key}",
        headers=AUTH,
        json={"key": key, "type": kind, "default": default, "description": f"Test {key}", **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def publish(admin, base, **body):
    response = admin.post(f"{base}/publish", headers=AUTH, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def fetch(ingest, game, *, headers=None, **body):
    request = {"device_id": "device-1", "platform": "android", **body}
    return ingest.post(
        "/v1/config",
        headers={"X-API-Key": game["key"]["api_key"], **(headers or {})},
        json=request,
    )


def values(ingest, game, **body):
    response = fetch(ingest, game, **body)
    assert response.status_code == 200, response.text
    return response.json()["values"]


def manifest(*keys):
    return {"hash": "x", "keys": [{"key": key, "type": kind} for key, kind in keys]}


def test_a_game_without_the_feature_is_told_to_drop_what_it_cached(apps):
    admin, ingest = apps
    game, base = setup(admin, on=False)
    closed = admin.get(base, headers=AUTH)
    assert closed.status_code == 404 and "turned off" in closed.json()["detail"]
    answer = fetch(ingest, game).json()
    assert answer["off"] is True and answer["values"] == {} and answer["config_version"] == 0
    assert answer["refresh_seconds"] == 3600
    assert ingest.app.state.config_stats.drain() == ([], 0)
    assert fetch(ingest, game, have={"etag": answer["etag"]}).status_code == 304
    listing = admin.get("/v1/experimental", headers=AUTH).json()
    assert [(g["features"], g["rollout"]) for g in listing["games"]] == [
        ({"remote_config": False}, None)
    ]
    url = f"/v1/games/{game['id']}/features/remote_config"
    assert admin.put(url, headers=AUTH, json={"enabled": True}).json()["enabled"] is True
    assert "off" not in fetch(ingest, game).json()
    assert admin.get("/v1/games", headers=AUTH).json()[0]["features"] == {"remote_config": True}
    overview = admin.get("/v1/overview", headers=AUTH).json()
    assert overview["games"][0]["features"] == {"remote_config": True}
    glance = admin.get("/v1/experimental", headers=AUTH).json()["games"][0]["rollout"]
    assert glance["published_version"] is None and glance["variables"] == 0
    assert admin.put(url, headers=AUTH, json={"enabled": False}).status_code == 200
    assert fetch(ingest, game).json()["off"] is True
    other = f"/v1/games/{game['id']}/features/nothing"
    assert admin.put(other, headers=AUTH, json={"enabled": True}).status_code == 404


def test_only_a_published_version_reaches_the_game(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "ad_interval", "int", 90, min=30, max=180, live=True)
    variable(admin, base, "shop", "json", {"price": "4.99"})
    assert values(ingest, game) == {}  # nothing published yet
    ingest.app.state.config_stats.flush(ingest.app.state.clickhouse)
    stats = admin.get(f"{base}/stats", headers=AUTH).json()
    assert stats["totals"]["missed"] == 1
    assert stats["missed_breakdown"]["server"] == {"no_config": 1}
    assert publish(admin, base, note="first")["version"] == 1
    answer = fetch(ingest, game).json()
    assert answer["config_version"] == 1 and answer["experiments"] == []
    assert answer["values"] == {"ad_interval": 90, "shop": {"price": "4.99"}}
    assert answer["live"] == ["ad_interval"] and answer["refresh_seconds"] == 900

    variable(admin, base, "ad_interval", "int", 60, min=30, max=180, live=True)
    assert values(ingest, game)["ad_interval"] == 90  # still the published one
    overview = admin.get(base, headers=AUTH).json()
    assert overview["published_version"] == 1 and len(overview["unpublished"]) == 1
    # A setting change makes a new version but never publishes the unfinished draft.
    admin.put(f"{base}/settings", headers=AUTH, json={"refresh_seconds": 120})
    answer = fetch(ingest, game).json()
    assert (answer["config_version"], answer["refresh_seconds"]) == (2, 120)
    assert answer["values"]["ad_interval"] == 90

    stale = admin.post(f"{base}/publish", headers=AUTH, json={"expected_version": 1})
    assert stale.status_code == 409
    assert publish(admin, base, expected_version=2)["version"] == 3
    assert values(ingest, game)["ad_interval"] == 60
    restored = admin.post(f"{base}/rollback", headers=AUTH, json={"version": 1}).json()
    assert restored == {"version": 4} and values(ingest, game)["ad_interval"] == 90
    history = admin.get(f"{base}/versions", headers=AUTH).json()
    assert [row["version"] for row in history] == [4, 3, 2, 1]
    assert history[0]["note"] == "Restored version 1"
    actions = [row["action"] for row in admin.get(f"{base}/audit", headers=AUTH).json()]
    assert actions[0] == "rollback" and "publish" in actions and "feature.on" in actions


def test_delivery_stats_count_per_variable_and_unique_players(apps):
    admin, ingest = apps
    game, base = setup(admin)
    # The holdout is picked by a random salt: without this, one run in five puts a player in it.
    admin.put(f"{base}/settings", headers=AUTH, json={"holdout_percent": 0})
    variable(admin, base, "speed", "int", 3)
    publish(admin, base)
    for player, app_version in (
        ("player-a", "1.4"),
        ("player-b", "1.4"),
        ("player-c", "1.4"),
    ):
        response = fetch(
            ingest,
            game,
            device_id=player,
            app_version=app_version,
        )
        assert response.status_code == 200
    override = admin.post(
        f"{base}/overrides", headers=AUTH, json={"key": "speed", "value": 5, "countries": ["br"]}
    ).json()
    publish(admin, base)
    assert fetch(
        ingest,
        game,
        device_id="player-d",
        app_version="1.5",
        headers={"CF-IPCountry": "BR"},
    ).json()["values"] == {"speed": 5}
    report = {
        "event_id": str(uuid4()),
        "name": remote_config.CONFIG_EVENT,
        "params": {"STATE": "FetchFailed", "REASON": "timeout"},
        "device_id": "player-d",
        "session_id": "session-d",
        "app_version": "1.5",
        "build": "1",
        "platform": "android",
        "client_ts": datetime.now(UTC).isoformat(),
    }
    assert (
        ingest.post(
            "/v1/events", headers={"X-API-Key": game["key"]["api_key"]}, json={"events": [report]}
        ).status_code
        == 200
    )
    ingest.app.state.config_stats.flush(ingest.app.state.clickhouse)

    response = admin.get(f"{base}/stats?days=7", headers=AUTH)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["totals"]["served"] == 4
    assert result["totals"]["players"] == 4
    assert result["summary"]
    variable_stat = result["variables"][0]
    assert (variable_stat["key"], variable_stat["type"]) == ("speed", "int")
    assert (variable_stat["fetches"], variable_stat["players"]) == (4, 4)
    assert variable_stat["value_mix"] == {"default": 3, f"override:{override['id']}": 1}
    assert variable_stat["last_published_change"]["version"] == 3  # 1 is the settings change
    assert {row["name"] for row in result["by_app_version"]} == {"1.4", "1.5"}
    assert result["trend"][-1]["failure_reasons"] == {"timeout": 1}


def test_delivery_stats_buffer_failure_does_not_fail_config_fetch(apps, monkeypatch):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "speed", "int", 3)
    publish(admin, base)

    def fail(*args, **kwargs):
        raise RuntimeError("telemetry unavailable")

    monkeypatch.setattr(ingest.app.state.config_stats, "record", fail)
    response = fetch(ingest, game)
    assert response.status_code == 200
    assert response.json()["values"] == {"speed": 3}

    admin.put(f"{base}/settings", headers=AUTH, json={"kill": True})
    assert values(ingest, game) == {}  # the kill switch: everyone uses what is built in


def test_unexpected_config_error_is_counted(apps, monkeypatch):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "speed", "int", 1)
    publish(admin, base)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic config failure")

    monkeypatch.setattr(remote_config, "answer", fail)
    with pytest.raises(RuntimeError, match="synthetic config failure"):
        fetch(ingest, game)
    rows, dropped = ingest.app.state.config_stats.drain()
    assert not dropped
    request_rows = [row for row in rows if row[5] == "request"]
    assert len(request_rows) == 1 and request_rows[0][6] == "error"


def test_the_first_matching_override_wins_and_bounds_hold(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "lives", "int", 3, min=1, max=10)

    def override(**body):
        return admin.post(f"{base}/overrides", headers=AUTH, json={"key": "lives", **body})

    brazil = override(value=5, countries=["br"]).json()
    newer = override(value=7, min_version="1.2", max_version="1.9").json()
    assert override(value=99).status_code == 400
    assert override(value=4, audience_id="some").status_code == 400
    publish(admin, base)

    def lives(country="US", **body):
        headers = {"CF-IPCountry": country}
        return fetch(ingest, game, headers=headers, **body).json()["values"]["lives"]

    assert lives() == 3
    assert lives("BR", app_version="1.3.0") == 5
    assert lives(app_version="1.3.0") == 7
    assert lives(app_version="2.0") == 3

    order = admin.put(
        f"{base}/override-order", headers=AUTH, json={"ids": [newer["id"], brazil["id"]]}
    )
    assert [row["id"] for row in order.json()] == [newer["id"], brazil["id"]]
    publish(admin, base)
    assert lives("BR", app_version="1.3.0") == 7

    # Tightening a variable's bounds is refused, and nothing changes, while an override is out.
    refused = admin.put(
        f"{base}/variables/lives",
        headers=AUTH,
        json={"key": "lives", "type": "int", "default": 3, "min": 1, "max": 6},
    )
    assert refused.status_code == 409
    assert admin.get(base, headers=AUTH).json()["variables"][0]["max"] == 10
    assert admin.delete(f"{base}/variables/lives", headers=AUTH).status_code == 409
    for row in (brazil, newer):
        assert admin.delete(f"{base}/overrides/{row['id']}", headers=AUTH).status_code == 204
    assert admin.delete(f"{base}/overrides/{newer['id']}", headers=AUTH).status_code == 404
    assert admin.delete(f"{base}/variables/lives", headers=AUTH).status_code == 204
    publish(admin, base)
    assert values(ingest, game) == {}


def test_a_build_only_gets_the_keys_it_knows_and_etags_save_the_download(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "speed", "float", 1.5)
    variable(admin, base, "title", "string", "hi")
    publish(admin, base)
    build = {"app_version": "1.0", "build": "7", "manifest": manifest(("speed", "float"))}
    first = fetch(ingest, game, **build)
    assert first.json()["values"] == {"speed": 1.5}
    etag = first.json()["etag"]
    assert first.headers["etag"] == etag
    assert fetch(ingest, game, have={"config_version": 1, "etag": etag}, **build).status_code == 304
    assert fetch(ingest, game, headers={"If-None-Match": etag}, **build).status_code == 304
    # A key the build reads as another type is left out, so it keeps its built-in value.
    assert values(ingest, game, manifest=manifest(("speed", "int"), ("title", "string"))) == {
        "title": "hi"
    }
    builds = admin.get(base, headers=AUTH).json()["builds"]
    assert sorted(row["keys"] for row in builds) == [["speed"], ["speed", "title"]]
    assert {row["app_version"] for row in builds} == {"1.0", None}


def test_bad_keys_missing_identity_and_loops_are_refused(apps, monkeypatch):
    admin, ingest = apps
    game, _ = setup(admin)
    assert ingest.post("/v1/config", json={"device_id": "d"}).status_code == 401
    wrong = ingest.post("/v1/config", headers={"X-API-Key": "nope"}, json={"device_id": "d"})
    assert wrong.status_code == 401
    missing = ingest.post("/v1/config", headers={"X-API-Key": game["key"]["api_key"]}, json={})
    assert missing.status_code == 400
    # Malformed optional parts are ignored rather than failing the fetch.
    assert fetch(ingest, game, device="?", manifest=[1], have=3).status_code == 200
    for _ in range(29):
        fetch(ingest, game)
    limited = fetch(ingest, game)
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
    assert fetch(ingest, game, device_id="device-2").status_code == 200


def test_a_requested_variable_goes_live_when_a_build_reads_it(apps):
    admin, ingest = apps
    game, base = setup(admin)
    wanted = {
        "key": "boss_health",
        "type": "int",
        "default": 100,
        "why": "Level 9 is too hard",
        "where_used": "Boss fight",
    }
    asked = admin.post(f"{base}/requests", headers=AUTH, json=wanted)
    assert asked.status_code == 201 and asked.json()["status"] == "requested"
    assert admin.post(f"{base}/requests", headers=AUTH, json=wanted).status_code == 409
    decided = admin.post(
        f"{base}/requests/{asked.json()['id']}/decision",
        headers=AUTH,
        json={"status": "accepted"},
    )
    assert decided.status_code == 200
    overview = admin.get(base, headers=AUTH).json()
    assert [row["key"] for row in overview["variables"]] == ["boss_health"]
    assert overview["requests"][0]["status"] == "accepted"
    fetch(ingest, game, manifest=manifest(("boss_health", "int")))
    assert admin.get(base, headers=AUTH).json()["requests"][0]["status"] == "live"


def test_a_build_never_creates_or_changes_a_variable(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "speed", "float", 1.0)
    publish(admin, base)
    reported = {
        "hash": "x",
        "keys": [
            {"key": "speed", "type": "float", "default": 99, "live": True},
            {"key": "from_the_game", "type": "int", "default": 5},
        ],
    }
    assert values(ingest, game, manifest=reported) == {"speed": 1.0}
    overview = admin.get(base, headers=AUTH).json()
    assert [(row["key"], row["default"], row["live"]) for row in overview["variables"]] == [
        ("speed", 1.0, False)
    ]
    assert overview["unpublished"] == [] and overview["requests"] == []
    assert overview["builds"][0]["keys"] == ["from_the_game", "speed"]


def test_health_counts_the_sdks_reports_only(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "speed", "float", 1.0)
    publish(admin, base)
    now = datetime.now(UTC).isoformat()

    def report(**params):
        return {
            "event_id": str(uuid4()),
            "name": remote_config.CONFIG_EVENT,
            "params": params,
            "device_id": "d1",
            "session_id": "s1",
            "app_version": "1.0",
            "build": "1",
            "platform": "android",
            "client_ts": now,
        }

    batch = [
        report(STATE="Applied", CONFIG_VERSION=1, SOURCE="fresh"),
        report(STATE="Applied", CONFIG_VERSION=1, SOURCE="cached"),
        report(STATE="Applied", SOURCE="Fetch"),  # the ads plugin's own report
        report(STATE="FetchFailed", REASON="timeout"),
        report(STATE="FetchFailed", ERROR="firebase"),
        report(STATE="Rejected", KEY="speed", REASON="type_mismatch"),
    ]
    sent = ingest.post(
        "/v1/events", headers={"X-API-Key": game["key"]["api_key"]}, json={"events": batch}
    )
    assert sent.status_code == 200, sent.text
    health = admin.get(f"{base}/health", headers=AUTH).json()
    assert (health["applied"], health["failed"], health["rejected_values"]) == (2, 1, 1)
    assert health["sources"] == {"fresh": 1, "cached": 1}
    assert health["failure_reasons"] == {"timeout": 1}
    assert health["on_config_version"] == {"1": 2}
    assert health["by_app_version"] == {"1.0": {"applied": 2, "failed": 1}}


def test_roles_decide_who_may_publish_and_switch_features(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]
    game = client.post(
        "/v1/games",
        headers=boss,
        json={
            "name": "Role Game",
            "bundle_id": "com.avn.roles",
            "platform": "android",
            "workspace_id": workspace["id"],
        },
    ).json()
    for email, role in (("lead2@example.com", "lead"), ("dev2@example.com", "member")):
        body = {
            "email": email,
            "role": role,
            "workspace_id": workspace["id"],
            "game_ids": [game["id"]],
        }
        assert client.post("/v1/team", headers=boss, json=body).status_code == 201
    lead, member = as_user("lead2@example.com"), as_user("dev2@example.com")
    switch = f"/v1/games/{game['id']}/features/remote_config"
    assert client.put(switch, headers=lead, json={"enabled": True}).status_code == 403
    assert client.get("/v1/experimental", headers=lead).status_code == 403
    assert client.put(switch, headers=boss, json={"enabled": True}).status_code == 200
    base = f"/v1/games/{game['id']}/remote-config"
    spec = {"key": "speed", "type": "int", "default": 1, "description": "Player speed"}
    assert client.put(f"{base}/variables/speed", headers=member, json=spec).status_code == 200
    assert client.post(f"{base}/publish", headers=member, json={}).status_code == 403
    assert client.put(f"{base}/settings", headers=member, json={"kill": True}).status_code == 403
    assert client.post(f"{base}/publish", headers=lead, json={}).status_code == 200
    assert client.put(f"{base}/settings", headers=lead, json={"kill": True}).status_code == 200
    ai = {"ai_mode": "propose"}
    assert client.put(f"{base}/settings", headers=lead, json=ai).status_code == 403
    assert client.put(f"{base}/settings", headers=boss, json=ai).status_code == 200


def test_compose_hands_the_switch_to_both_apps():
    compose = (Path(__file__).parents[1] / "compose.yaml").read_text()
    ingest, admin = compose.split("\n  ingest:\n")[1].split("\n  admin:\n")
    assert "AVN_REMOTE_CONFIG: ${AVN_REMOTE_CONFIG:-false}" in ingest
    assert "AVN_REMOTE_CONFIG: ${AVN_REMOTE_CONFIG:-false}" in admin


def test_a_second_test_starts_by_splitting_the_players_it_was_shown(apps):
    admin, ingest = apps
    game, base = setup(admin)
    variable(admin, base, "gap", "int", 45, live=True)
    publish(admin, base)
    fetch(ingest, game, manifest=manifest(("gap", "int")))
    tests = f"/v1/games/{game['id']}/experiments"

    def draft(name):
        body = {
            "name": name,
            "hypothesis": "Find out",
            "goal": "retention_d1",
            "variants": [
                {"id": "A", "name": "Now"},
                {"id": "B", "name": "New", "values": {"gap": 60}},
            ],
        }
        made = admin.post(tests, headers=AUTH, json=body)
        assert made.status_code == 201, made.text
        return made.json()["id"]

    first, second = draft("Ad delay"), draft("Level order")
    assert admin.get(f"{tests}/{first}/room", headers=AUTH).json()["fits"] is True
    assert admin.post(f"{tests}/{first}/start", headers=AUTH, json={}).status_code == 200
    room = admin.get(f"{tests}/{second}/room", headers=AUTH).json()
    split = {test["id"]: test["split_percent"] for test in room["tests"]}
    assert room["fits"] is False and split == {first: 50, second: 50}
    refused = admin.post(f"{tests}/{second}/start", headers=AUTH, json={})
    assert refused.status_code == 409 and "one test at a time" in refused.json()["detail"]
    begun = admin.post(f"{tests}/{second}/start", headers=AUTH, json={"split": split})
    assert begun.status_code == 200, begun.text
    listed = admin.get(tests, headers=AUTH).json()["experiments"]
    assert {test["status"]: test["share_percent"] for test in listed} == {"running": 50}
