"""The admin and read-only tool views of a game's all-time About data."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from test_backend import ADMIN_EMAIL, AUTH, event, register, send
from test_backend import team as team
from test_history import apps as apps
from test_mcp import call, make_key

from avn_analytics.nutbot import MAX_TOOL_RESULT


def about(admin, game):
    response = admin.get(f"/v1/games/{game['id']}/about", headers=AUTH)
    assert response.is_success, response.text
    return response.json()


def put_definition(admin, game, name, **definition):
    response = admin.put(f"/v1/games/{game['id']}/dictionary/{name}", headers=AUTH, json=definition)
    assert response.is_success, response.text


def test_about_combines_production_events_dictionary_and_current_build(apps):
    admin, ingest = apps
    game = register(admin)
    assert about(admin, game) == {
        "game": {key: game[key] for key in ("id", "name", "bundle_id", "platform", "notes")},
        "first_event_at": None,
        "last_event_at": None,
        "builds": 0,
        "current": None,
        "config": {"on": False},
        "events": [],
        "more_events": 0,
    }
    assert admin.get(f"/v1/games/{uuid4()}/about", headers=AUTH).status_code == 404

    first = event(name="LEVEL_ANALYSIS", params={"STATE": "Start"}, app_version="9.0", build="A")
    second = event(
        name="LEVEL_ANALYSIS", params={"STATE": "Complete"}, app_version="1.0", build="B"
    )
    late = event(name="old_only", params={"level": 3}, app_version="9.0", build="A")
    assert send(ingest, game, [first]).is_success
    assert ingest.post(
        "/v1/events",
        headers={"X-API-Key": game["key"]["api_key"]},
        json={"events": [second], "context": {"sdk_version": "2.1.0", "plugin_version": "1.0.0"}},
    ).is_success
    assert send(
        ingest,
        game,
        [
            late,
            event(name="LEVEL_ANALYSIS", params={"STATE": "Debug"}, environment="Development"),
            event(name="editor_only", platform="UnityEditor"),
        ],
    ).is_success
    put_definition(
        admin,
        game,
        "LEVEL_ANALYSIS",
        description="The level lifecycle",
        hidden=True,
        params={"STATE": "The step", "FUTURE": "For a future version"},
    )
    put_definition(admin, game, "future_event", description=" \t", params={"p": "Planned"})
    found = about(admin, game)
    assert found["builds"] == 2
    assert found["config"] == {"on": False}
    assert found["more_events"] == 0
    level, old, future = found["events"]
    assert found["first_event_at"] == level["first_seen"]
    assert found["last_event_at"] == old["last_seen"]
    assert datetime.fromisoformat(found["first_event_at"]) < datetime.fromisoformat(
        found["last_event_at"]
    )
    assert found["current"] == {
        "app_version": "1.0",
        "build": "B",
        "first_seen": level["last_seen"],
        "sdk_version": "2.1.0",
        "plugin_version": "1.0.0",
    }
    assert level == {
        "name": "LEVEL_ANALYSIS",
        "description": "The level lifecycle",
        "documented": True,
        "hidden": True,
        "count": 2,
        "players": 1,
        "first_seen": found["first_event_at"],
        "last_seen": found["current"]["first_seen"],
        "first_version": "9.0",
        "last_version": "1.0",
        "in_current": True,
        "params": [
            {"key": "FUTURE", "description": "For a future version", "values": []},
            {"key": "STATE", "description": "The step", "values": ["Complete", "Start"]},
        ],
    }
    assert old["name"] == "old_only" and not old["in_current"]
    assert old["params"] == [{"key": "level", "description": "", "values": ["3"]}]
    assert future == {
        "name": "future_event",
        "description": " \t",
        "documented": False,
        "hidden": False,
        "count": 0,
        "players": 0,
        "first_seen": None,
        "last_seen": None,
        "first_version": None,
        "last_version": None,
        "in_current": False,
        "params": [{"key": "p", "description": "Planned", "values": []}],
    }


def test_about_checks_game_access_even_after_the_admin_caches_it(team):
    admin, as_user, _ = team
    game = register(admin)
    other = register(admin, "com.avn.other")
    boss = as_user(ADMIN_EMAIL)
    workspace = admin.get("/v1/workspaces", headers=boss).json()[0]
    member = "member@example.test"
    added = admin.post(
        "/v1/team",
        headers=boss,
        json={
            "email": member,
            "role": "member",
            "workspace_id": workspace["id"],
            "game_ids": [game["id"]],
        },
    )
    assert added.status_code == 201, added.text
    allowed = f"/v1/games/{game['id']}/about"
    denied = f"/v1/games/{other['id']}/about"
    assert admin.get(denied, headers=boss).is_success
    assert admin.get(denied, headers=as_user(member)).status_code == 404
    assert admin.get(allowed).status_code == 401
    assert admin.get(allowed, headers=as_user(member)).json()["game"]["id"] == game["id"]


def test_about_uses_the_published_settings_and_values_only(apps):
    admin, _ = apps
    game = register(admin)
    base = f"/v1/games/{game['id']}"
    switch = f"{base}/features/remote_config"
    config = f"{base}/remote-config"
    assert admin.put(switch, headers=AUTH, json={"enabled": True}).is_success
    spec = {
        "key": "ad_gap",
        "type": "int",
        "default": 60,
        "description": "Seconds between ads",
        "live": True,
    }
    assert admin.put(f"{config}/variables/ad_gap", headers=AUTH, json=spec).is_success
    assert about(admin, game)["config"] == {
        "on": True,
        "version": None,
        "published_at": None,
        "actor": None,
        "paused": False,
        "values": [],
    }
    for value, enabled in [(30, True), (40, True), (50, False)]:
        assert admin.post(
            f"{config}/overrides",
            headers=AUTH,
            json={"key": "ad_gap", "value": value, "enabled": enabled},
        ).is_success
    before_publish = datetime.now(UTC)
    assert admin.post(f"{config}/publish", headers=AUTH, json={}).json()["version"] == 1
    after_publish = datetime.now(UTC)
    published = about(admin, game)["config"]
    assert published == {
        "on": True,
        "version": 1,
        "published_at": published["published_at"],
        "actor": published["actor"],
        "paused": False,
        "values": [{**spec, "allowed": None, "overrides": 2}],
    }
    assert before_publish <= datetime.fromisoformat(published["published_at"]) <= after_publish
    assert published["actor"]
    assert admin.put(
        f"{config}/variables/ad_gap",
        headers=AUTH,
        json={**spec, "default": 80, "description": "Changed in the draft"},
    ).is_success
    assert admin.put(f"{config}/settings", headers=AUTH, json={"kill": True}).is_success
    paused = about(admin, game)["config"]
    assert paused["paused"] is True and paused["version"] == 2
    assert paused["values"] == published["values"]
    assert admin.put(switch, headers=AUTH, json={"enabled": False}).is_success
    assert about(admin, game)["config"] == {"on": False}


def test_about_reports_catalog_caps_and_mcp_keeps_a_valid_read_only_answer(apps):
    admin, ingest = apps
    game = register(admin)
    other = register(admin, "com.avn.other")
    names = [f"name_{n:03}" for n in range(201)]
    sent = [event(name=name) for name in names]
    sent += [
        event(
            name="LEVEL_ANALYSIS",
            params={
                "STATE": str(n),
                "LEVEL_NUMBER": 1,
                **{f"p{i:02}": "x" * 900 for i in range(31)},
            },
        )
        for n in range(10)
    ]
    assert send(ingest, game, sent).is_success
    put_definition(admin, game, names[-1], description="Observed but outside the cap")
    put_definition(admin, game, "future", description="Dictionary only")
    result = about(admin, game)
    assert result["more_events"] == 3
    assert len(result["events"]) == 200
    level, *events = result["events"]
    assert level["name"] == "LEVEL_ANALYSIS"
    assert [entry["name"] for entry in events] == names[:199]
    assert len(level["params"]) == 30
    state_param = next(param for param in level["params"] if param["key"] == "STATE")
    assert len(state_param["values"]) == len(set(state_param["values"])) == 8

    storage = admin.app.state.storage
    secret = make_key(admin, game_ids=[game["id"]])["secret"]
    error, answer = call(admin, secret, "get_about_game", game_id=game["id"])
    assert not error and len(answer) < MAX_TOOL_RESULT
    tool = json.loads(answer)
    assert tool["current"] == result["current"]
    assert tool["more_events"] + len(tool["events"]) == 203
    assert tool["cuts"]["params"] == 24
    assert tool["cuts"]["sample_values"] == 5
    assert tool["cuts"]["text_fields"] > 0
    assert not storage.dictionary_definitions(game["id"]).get("LEVEL_ANALYSIS")
    assert storage.records.one("standard_setup", game_id=game["id"], step="level_mappings") is None
    assert call(admin, secret, "get_about_game", game_id=other["id"])[0]


def test_one_test_run_of_a_later_build_is_not_the_current_version(apps):
    admin, ingest = apps
    game = register(admin)
    played = [event(app_version="1.0", build="1", user_id=f"player-{n}") for n in range(3)]
    assert send(ingest, game, played).is_success
    assert send(ingest, game, [event(app_version="2.0", build="2", user_id="dev")]).is_success
    found = about(admin, game)
    assert (found["current"]["app_version"], found["builds"]) == ("1.0", 1)
