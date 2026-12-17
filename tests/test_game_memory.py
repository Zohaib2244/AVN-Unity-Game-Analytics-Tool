"""The next-build list, findings on the timeline, and the MCP keys that may write."""

import json

import pytest
from fastapi.testclient import TestClient
from test_backend import AUTH, TOKEN, register
from test_mcp import make_key, rpc

from avn_analytics import features, remote_config
from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.mcp_write import WRITE_NAMES


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_config, "SNAPSHOT_CHECK_SECONDS", 0)
    monkeypatch.setattr(features, "CACHE_SECONDS", 0)
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN)
    with TestClient(create_app(settings, admin=True)) as admin:
        game = register(admin, "com.avn.memory")
        yield admin, game["id"]


def call(admin, secret, tool, /, **arguments):
    """Like test_mcp's, but a tool may itself take an argument called `key`."""
    response = rpc(admin, secret, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result["isError"], result["content"][0]["text"]


def answer(admin, secret, tool, /, **arguments):
    error, text = call(admin, secret, tool, **arguments)
    assert not error, text
    return json.loads(text)


def refused(admin, secret, tool, /, **arguments):
    error, text = call(admin, secret, tool, **arguments)
    assert error, text
    return text


def test_the_next_build_list_is_kept_until_done_or_dropped(world):
    admin, game = world
    path = f"/v1/games/{game}/next-build"
    first = admin.post(path, headers=AUTH, json={"title": "Easier level 9", "why": "Many quit"})
    assert first.status_code == 201, first.text
    second = admin.post(path, headers=AUTH, json={"title": "  Shorter tutorial  "}).json()
    listed = admin.get(path, headers=AUTH).json()
    assert [item["title"] for item in listed["open"]] == ["Easier level 9", "Shorter tutorial"]

    done = admin.patch(
        f"{path}/{first.json()['id']}", headers=AUTH, json={"status": "done", "version": "1.2"}
    )
    assert done.status_code == 200, done.text
    assert admin.delete(f"{path}/{second['id']}", headers=AUTH).status_code == 204
    listed = admin.get(path, headers=AUTH).json()
    assert listed["open"] == []
    assert [(item["status"], item["version"], item["why"]) for item in listed["closed"]] == [
        ("done", "1.2", "Many quit")
    ]


def test_an_empty_title_is_refused(world):
    admin, game = world
    sent = admin.post(f"/v1/games/{game}/next-build", headers=AUTH, json={"title": "   "})
    assert sent.status_code in (400, 422), sent.text


def test_a_read_key_neither_sees_nor_calls_the_writing_tools(world):
    admin, game = world
    key = make_key(admin, game_ids=[game])
    assert key["can_write"] is False
    listed = rpc(admin, key["secret"], "tools/list").json()["result"]["tools"]
    assert not {tool["name"] for tool in listed} & set(WRITE_NAMES)
    for name in WRITE_NAMES:
        assert "no tool" in refused(admin, key["secret"], name, title="x", kind="finding")
    assert admin.get(f"/v1/games/{game}/next-build", headers=AUTH).json()["open"] == []
    # It can still read the list.
    assert answer(admin, key["secret"], "get_next_build")["open"] == []


def test_a_writing_key_saves_memory_and_the_next_build_list(world):
    admin, game = world
    key = make_key(admin, game_ids=[game], can_write=True)
    listed = rpc(admin, key["secret"], "tools/list").json()["result"]["tools"]
    by_name = {tool["name"]: tool for tool in listed}
    assert set(WRITE_NAMES) <= set(by_name)
    assert by_name["record_finding"]["annotations"]["readOnlyHint"] is False
    assert by_name["get_config"]["annotations"]["readOnlyHint"] is True

    # The website's copy is cached; an agent's write has to show up in it.
    history = f"/v1/games/{game}/history"
    assert admin.get(history, headers=AUTH).json()["entries"] == []
    answer(
        admin,
        key["secret"],
        "record_finding",
        kind="finding",
        title="Players leave after the first ad",
        details="120s cooldown from 1.2",
    )
    entries = admin.get(history, headers=AUTH).json()["entries"]
    assert [(entry["kind"], entry["actor"]) for entry in entries] == [("finding", "mcp:Partner")]

    item = answer(admin, key["secret"], "add_to_next_build", title="Easier level 9", why="quits")
    answer(
        admin,
        key["secret"],
        "update_next_build",
        item_id=item["id"],
        status="done",
        version="1.3",
    )
    found = answer(admin, key["secret"], "get_next_build")
    assert [(row["status"], row["version"]) for row in found["closed"]] == [("done", "1.3")]
    assert "kind is one of" in refused(
        admin, key["secret"], "record_finding", kind="ads", title="x"
    )
    assert "Bad arguments" in refused(admin, key["secret"], "add_to_next_build", title="")


def test_a_writing_key_only_drafts_and_proposes(world):
    admin, game = world
    key = make_key(admin, game_ids=[game], can_write=True)["secret"]
    assert "turned off" in refused(admin, key, "get_config")
    on = admin.put(f"/v1/games/{game}/features/remote_config", headers=AUTH, json={"enabled": True})
    assert on.status_code == 200, on.text
    base = f"/v1/games/{game}/remote-config"
    spec = {
        "key": "ad_cooldown",
        "type": "int",
        "default": 90,
        "min": 30,
        "max": 600,
        "description": "Seconds between ads",
    }
    assert admin.put(f"{base}/variables/ad_cooldown", headers=AUTH, json=spec).status_code == 200
    published = admin.post(f"{base}/publish", headers=AUTH, json={"note": "first"})
    assert published.status_code == 200, published.text

    # A key's own permission is what lets it in: the game's NutBot/planner switch (Tests → AI)
    # stays off, and the key still reads and drafts.
    assert admin.get(base, headers=AUTH).json()["settings"]["ai_mode"] == "off"
    assert answer(admin, key, "get_config")["published_version"] == 1

    test = answer(
        admin,
        key,
        "draft_experiment",
        name="Longer ad wait",
        hypothesis="Players leave after early ads",
        variants=[
            {"id": "control", "name": "Now", "values": {}},
            {"id": "longer", "name": "120s", "values": {"ad_cooldown": 120}},
        ],
        goal="retention_d1",
    )
    assert test["status"] == "draft"
    proposed = answer(
        admin,
        key,
        "propose_change",
        kind="config",
        title="Wait longer between ads",
        reasoning="Day-1 players leave after the first ad",
        key="ad_cooldown",
        value=120,
    )
    assert proposed["status"] == "pending"
    page = admin.get(base, headers=AUTH).json()
    assert page["published_version"] == 1
    assert [variable["default"] for variable in page["variables"]] == [90]
    tests = admin.get(f"/v1/games/{game}/experiments", headers=AUTH)
    assert tests.status_code == 200, tests.text
    assert "Longer ad wait" in tests.text


def test_a_writing_key_stays_inside_its_games(world):
    admin, game = world
    other = register(admin, "com.avn.other")["id"]
    key = make_key(admin, game_ids=[game], can_write=True)
    assert "can't look at that game" in refused(
        admin, key["secret"], "add_to_next_build", game_id=other, title="x"
    )
    assert admin.get(f"/v1/games/{other}/next-build", headers=AUTH).json()["open"] == []


def test_a_link_key_keeps_what_it_may_change(world):
    admin, game = world
    both = admin.post(
        "/v1/mcp-keys",
        headers=AUTH,
        json={"name": "Link", "game_ids": [game], "url_access": True, "can_write": True},
    )
    assert both.status_code == 201, both.text
    assert both.json()["url_access"] and both.json()["can_write"]
    key = make_key(admin, game_ids=[game], can_write=True)
    changed = admin.patch(f"/v1/mcp-keys/{key['id']}", headers=AUTH, json={"url_access": True})
    assert changed.status_code == 200, changed.text
    assert changed.json()["can_write"] is True
    listed = rpc(admin, key["secret"], "tools/list").json()["result"]["tools"]
    assert set(WRITE_NAMES) <= {tool["name"] for tool in listed}
    off = admin.patch(f"/v1/mcp-keys/{key['id']}", headers=AUTH, json={"can_write": False})
    assert off.json()["can_write"] is False
    listed = rpc(admin, key["secret"], "tools/list").json()["result"]["tools"]
    assert not {tool["name"] for tool in listed} & set(WRITE_NAMES)
