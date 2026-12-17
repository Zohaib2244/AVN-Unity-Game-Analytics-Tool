"""An agent key that may run the A/B pipeline and edit Remote Config (mcp_manage.py)."""

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_backend import AUTH, TOKEN, register
from test_backend import team as team  # noqa: F401
from test_experiments import ACTOR, _draft, _game, _setup_config
from test_experiments import storage as storage  # noqa: F401
from test_mcp import make_key, rpc

from avn_analytics import (
    audiences,
    experiment_queue,
    experiments,
    features,
    mcp_manage,
    remote_config,
)
from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.experiment_models import AudienceIn
from avn_analytics.nutbot_base import ToolError

AGENT = "mcp:Agent"
BOTH = {"can_run_tests": True, "can_edit_config": True}


def run(storage, game, tool, perms=BOTH, /, **arguments):  # noqa: F811
    return mcp_manage.run(storage, game, tool, arguments, AGENT, perms)


@pytest.fixture
def game(storage):  # noqa: F811
    game_id = _game(storage)
    _setup_config(storage, game_id)
    for key in ("lives", "coins"):
        spec = {"key": key, "type": "int", "default": 3, "min": 1, "max": 99}
        run(storage, game_id, "update_variable", **spec, description=key, why="needed")
    run(storage, game_id, "publish_config", why="first")
    build = {"platform": "android", "app_version": "9.0", "build": "90"}
    keys = [{"key": key, "type": "int"} for key in ("ad_interval", "lives", "coins")]
    remote_config.register_build(
        storage, game_id, {**build, "manifest": {"hash": "all", "keys": keys}}
    )
    return game_id


def variants(key, value=60):
    return [
        {"id": "A", "name": "Now", "values": {}},
        {"id": "B", "name": "New", "values": {key: value}},
    ]


def draft(storage, game, name, key):  # noqa: F811
    return _draft(storage, game, name=name, variants=variants(key))["id"]


# ---- permissions


def test_each_tool_needs_its_own_permission(storage, game):  # noqa: F811
    tests_only, config_only = {"can_run_tests": True}, {"can_edit_config": True}
    assert set(mcp_manage.names_for(tests_only)) == set(mcp_manage.TEST_NAMES)
    assert set(mcp_manage.names_for(config_only)) == set(mcp_manage.CONFIG_NAMES)
    assert mcp_manage.names_for({"can_write": True}) == ()
    with pytest.raises(ToolError, match="may not use publish_config"):
        run(storage, game, "publish_config", tests_only, why="x")
    with pytest.raises(ToolError, match="may not use start_experiment"):
        run(storage, game, "start_experiment", config_only, experiment_id="e1", why="x")
    with pytest.raises(ToolError, match="may not use"):
        run(storage, game, "start_experiment", {"can_write": True}, experiment_id="e", why="x")


def test_a_change_that_reaches_players_needs_a_reason(storage, game):  # noqa: F811
    test = draft(storage, game, "One", "lives")
    for name, arguments in (
        ("start_experiment", {"experiment_id": test}),
        ("stop_experiment", {"experiment_id": test}),
        ("ship_experiment", {"experiment_id": test, "variant": "B"}),
        ("publish_config", {}),
        ("rollback_config", {"version": 1}),
        ("archive_variable", {"key": "lives"}),
        ("save_override", {"key": "lives", "value": 5}),
        ("update_game_settings", {"kill": True}),
    ):
        with pytest.raises(ToolError, match="why"):
            run(storage, game, name, **arguments)
    assert experiments.get(storage, game, test)["status"] == "draft"


# ---- tests


def test_an_agent_runs_a_test_from_draft_to_stop(storage, game):  # noqa: F811
    test = draft(storage, game, "One", "lives")
    changed = run(
        storage,
        game,
        "update_experiment",
        experiment_id=test,
        name="One, renamed",
        hypothesis="More lives, more play",
        variants=variants("lives", 5),
        goal="retention_d1",
    )
    assert changed["name"] == "One, renamed" and changed["status"] == "draft"
    assert run(storage, game, "get_experiment_room", experiment_id=test)["fits"] is True

    started = run(storage, game, "start_experiment", experiment_id=test, why="Ads hurt day 1")
    assert started["experiment"]["status"] == "running"
    paused = run(storage, game, "pause_experiment", experiment_id=test, why="Checking a crash")
    assert paused["status"] == "paused"
    resumed = run(storage, game, "start_experiment", experiment_id=test, why="Crash was unrelated")
    assert resumed["experiment"]["status"] == "running"
    stopped = run(storage, game, "stop_experiment", experiment_id=test, why="Out of time")
    assert stopped["status"] == "ended"

    log = remote_config.audit_log(storage, game)
    mine = [row for row in log if row["actor"] == AGENT]
    assert {"experiment.start", "experiment.pause", "experiment.resume", "experiment.end"} <= {
        row["action"] for row in mine
    }
    assert {row["via"] for row in mine} == {"ai"}  # an agent key always shows as the AI
    assert "Checking a crash" in [row["reason"] for row in mine]


def test_a_drafts_can_be_deleted_but_a_run_test_is_kept(storage, game):  # noqa: F811
    gone, kept = draft(storage, game, "Gone", "lives"), draft(storage, game, "Kept", "coins")
    run(storage, game, "delete_experiment", experiment_id=gone)
    assert [item["id"] for item in experiments.list_experiments(storage, game)["experiments"]] == [
        kept
    ]
    run(storage, game, "start_experiment", experiment_id=kept, why="go")
    with pytest.raises(HTTPException):
        run(storage, game, "delete_experiment", experiment_id=kept)


def test_an_agent_manages_the_queue(storage, game):  # noqa: F811
    one, two, three = (
        draft(storage, game, name, key)
        for name, key in (
            ("One", "lives"),
            ("Two", "coins"),
            ("Three", "ad_interval"),
        )
    )
    for item in (one, two, three):
        run(storage, game, "queue_experiment", experiment_id=item)
    run(storage, game, "order_queue", ids=[three, one, two])
    assert [item["id"] for item in experiment_queue.state(storage, game)["items"]] == [
        three,
        one,
        two,
    ]
    run(storage, game, "unqueue_experiment", experiment_id=one)
    with pytest.raises(HTTPException, match="queue changed"):
        run(storage, game, "order_queue", ids=[three, one])
    assert run(storage, game, "set_test_queue", tests_at_once=2, queue_on=False) is not None
    saved = remote_config.settings(storage, game)
    assert (saved["tests_at_once"], saved["queue_on"]) == (2, False)
    with pytest.raises(ToolError, match="Send tests_at_once"):
        run(storage, game, "set_test_queue")


def test_an_agent_ships_a_winner_and_players_get_it(storage, game):  # noqa: F811
    test = draft(storage, game, "One", "lives")
    run(storage, game, "start_experiment", experiment_id=test, why="go")
    before = remote_config.overview(storage, game)["published_version"]
    shipped = run(
        storage, game, "ship_experiment", experiment_id=test, variant="B", why="B won clearly"
    )
    assert shipped is not None
    after = remote_config.overview(storage, game)
    assert after["published_version"] > before
    assert {v["key"]: v["default"] for v in after["variables"]}["lives"] == 60
    assert experiments.get(storage, game, test)["status"] == "decided"


def test_audiences_goals_and_the_inbox(storage, game):  # noqa: F811
    made = audiences.save(
        storage,
        game,
        AudienceIn(name="Android", description="x", rules={"platforms": ["android"]}),
        ACTOR,
        manages=True,
    )
    audience = run(
        storage,
        game,
        "update_audience",
        audience_id=made["id"],
        name="Android players",
        description="Everyone on Android",
        rules={"platforms": ["android"]},
    )
    assert audience["name"] == "Android players"
    run(storage, game, "delete_audience", audience_id=audience["id"])

    goal = run(storage, game, "save_goal", name="Day 1", metric="retention_d1", target=0.4)
    run(
        storage,
        game,
        "save_goal",
        goal_id=goal["id"],
        name="Day 1",
        metric="retention_d1",
        target=0.5,
    )
    run(storage, game, "delete_goal", goal_id=goal["id"])

    with pytest.raises(ToolError, match="approve"):
        run(storage, game, "decide_proposal", proposal_id="x")


# ---- config


def test_an_agent_edits_publishes_and_rolls_back_config(storage, game):  # noqa: F811
    version = remote_config.overview(storage, game)["published_version"]
    run(
        storage,
        game,
        "update_variable",
        key="lives",
        type="int",
        default=5,
        min=1,
        max=99,
        description="Lives",
        why="Easier early levels",
    )
    override = run(
        storage, game, "save_override", key="lives", value=7, platforms=["ios"], why="iOS quits"
    )
    run(storage, game, "order_overrides", ids=[override["id"]])
    published = run(storage, game, "publish_config", why="Ship it", expected_version=version)
    assert published["version"] == version + 1
    with pytest.raises(HTTPException):  # someone published in between
        run(storage, game, "publish_config", why="again", expected_version=version)

    run(storage, game, "delete_override", override_id=override["id"], why="Not needed")
    run(storage, game, "archive_variable", key="coins", why="Unused")
    run(storage, game, "publish_config", why="Tidy")
    rolled = run(storage, game, "rollback_config", version=version, why="Players hurt")
    assert rolled["version"] > version + 1
    live = remote_config.latest(storage, game)["config"]["variables"]
    assert live["lives"]["default"] == 3 and "coins" in live  # the first version, back again


def test_settings_that_decide_what_the_ai_may_do_stay_with_an_admin(storage, game):  # noqa: F811
    for field, value in (("ai_mode", "propose"), ("agent_runs_per_day", 9)):
        with pytest.raises(ToolError, match="an admin sets"):
            run(storage, game, "update_game_settings", **{field: value}, why="x")
    with pytest.raises(ToolError, match="set_test_queue"):
        run(storage, game, "update_game_settings", tests_at_once=3, why="x")
    saved = run(storage, game, "update_game_settings", ramp_percent=50, why="Go faster")
    assert saved["ramp_percent"] == 50 and saved["ai_mode"] == "off"


def test_bad_arguments_are_explained_not_crashes(storage, game):  # noqa: F811
    with pytest.raises(ToolError, match="Bad arguments|variants|default"):
        run(storage, game, "update_variable", key="lives", type="int", default="x", why="y")
    with pytest.raises(ToolError, match="experiment_id"):
        run(storage, game, "delete_experiment")


# ---- keys and tools over MCP


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_config, "SNAPSHOT_CHECK_SECONDS", 0)
    monkeypatch.setattr(features, "CACHE_SECONDS", 0)
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN)
    with TestClient(create_app(settings, admin=True)) as admin:
        game = register(admin, "com.avn.manage")
        on = admin.put(
            f"/v1/games/{game['id']}/features/remote_config", headers=AUTH, json={"enabled": True}
        )
        assert on.status_code == 200, on.text
        yield admin, game["id"]


def tool_names(admin, secret):
    listed = rpc(admin, secret, "tools/list").json()["result"]["tools"]
    return {tool["name"]: tool for tool in listed}


def call(admin, secret, tool, /, **arguments):
    result = rpc(admin, secret, "tools/call", {"name": tool, "arguments": arguments}).json()[
        "result"
    ]
    return result["isError"], result["content"][0]["text"]


def test_keys_carry_the_permissions_and_tools_follow_them(world):
    admin, game = world
    plain = make_key(admin, game_ids=[game])
    assert (plain["can_write"], plain["can_run_tests"], plain["can_edit_config"]) == (
        False,
        False,
        False,
    )
    runner = make_key(admin, game_ids=[game], can_run_tests=True)
    assert runner["can_write"] is True  # running tests includes saving drafts
    editor = make_key(admin, game_ids=[game], can_edit_config=True)

    assert not set(mcp_manage.MANAGE_NAMES) & set(tool_names(admin, plain["secret"]))
    seen = tool_names(admin, runner["secret"])
    assert set(mcp_manage.TEST_NAMES) <= set(seen) and not set(mcp_manage.CONFIG_NAMES) & set(seen)
    seen = tool_names(admin, editor["secret"])
    assert set(mcp_manage.CONFIG_NAMES) <= set(seen) and not set(mcp_manage.TEST_NAMES) & set(seen)
    assert seen["publish_config"]["annotations"]["readOnlyHint"] is False

    error, text = call(admin, runner["secret"], "publish_config", why="x")
    assert error and "no tool called publish_config" in text

    # A key may be a link (ChatGPT) and change things too: nothing switches the permissions off.
    link = admin.post(
        "/v1/mcp-keys",
        headers=AUTH,
        json={"name": "Link", "game_ids": [game], "url_access": True, "can_run_tests": True},
    )
    assert link.status_code == 201
    assert link.json()["url_access"] and link.json()["can_run_tests"]
    allowed = admin.patch(
        f"/v1/mcp-keys/{runner['id']}", headers=AUTH, json={"url_access": True}
    ).json()
    assert allowed["url_access"] and allowed["can_run_tests"] and allowed["can_write"]

    lowered = admin.patch(
        f"/v1/mcp-keys/{runner['id']}", headers=AUTH, json={"can_run_tests": False}
    ).json()
    assert lowered["can_run_tests"] is False
    assert not set(mcp_manage.TEST_NAMES) & set(tool_names(admin, runner["secret"]))


def test_an_agent_changes_config_over_mcp_with_the_game_ai_switch_off(world):
    admin, game = world
    key = make_key(admin, game_ids=[game], can_edit_config=True, can_run_tests=True)["secret"]
    base = f"/v1/games/{game}/remote-config"
    assert admin.get(base, headers=AUTH).json()["settings"]["ai_mode"] == "off"

    error, text = call(
        admin,
        key,
        "update_variable",
        game_id=game,
        key="ad_cooldown",
        type="int",
        default=90,
        min=30,
        max=600,
        description="Seconds between ads",
        why="Players leave after the first ad",
    )
    assert not error, text
    error, text = call(admin, key, "publish_config", game_id=game, why="First version")
    assert not error, text
    page = admin.get(base, headers=AUTH).json()  # the website's cached copy was refreshed
    assert page["published_version"] == 1
    assert [variable["key"] for variable in page["variables"]] == ["ad_cooldown"]

    for reader in ("get_queue_plan", "list_config_versions", "get_config_audit"):
        error, text = call(admin, key, reader, game_id=game)
        assert not error, text
    audit = json.loads(call(admin, key, "get_config_audit", game_id=game)[1])
    mine = [row for row in audit if row["actor"].startswith("mcp:")]
    assert {row["actor"] for row in mine} == {"mcp:Partner"} and len(mine) >= 2
    assert {row["via"] for row in mine} == {"ai"}


def test_a_game_without_remote_config_refuses_the_tools(world):
    admin, game = world
    admin.put(f"/v1/games/{game}/features/remote_config", headers=AUTH, json={"enabled": False})
    key = make_key(admin, game_ids=[game], can_edit_config=True)["secret"]
    error, text = call(admin, key, "publish_config", game_id=game, why="x")
    assert error and "turned off" in text
