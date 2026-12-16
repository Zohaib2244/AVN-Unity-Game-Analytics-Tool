"""The test queue: order, what may start, and tests that make way for the next one."""

import json
from datetime import timedelta

import pytest
from fastapi import HTTPException
from test_backend import ADMIN_EMAIL, GAME
from test_backend import team as team
from test_experiments import ACTOR, NOW, _draft, _game, _play, _setup_config
from test_experiments import storage as storage

from avn_analytics import experiment_ai, experiment_queue, experiments, remote_config
from avn_analytics.experiment_models import ProposalDecision, ShipDecision, VariableSpec


@pytest.fixture
def game(storage):  # noqa: F811
    """A game with `ad_interval` and three more variables published and read by a build."""
    game_id = _game(storage)
    _setup_config(storage, game_id)
    keys = {"ad_interval": "int"}
    for key in ("lives", "coins", "hints"):
        spec = VariableSpec(key=key, type="int", default=3, min=1, max=99, description=key)
        remote_config.save_variable(storage, game_id, spec, ACTOR)
        keys[key] = "int"
    remote_config.publish(storage, game_id, ACTOR)
    build = {"platform": "android", "app_version": "9.0", "build": "90"}
    manifest = {"hash": "all", "keys": [{"key": key, "type": kind} for key, kind in keys.items()]}
    remote_config.register_build(storage, game_id, {**build, "manifest": manifest})
    return game_id


def _test(storage, game_id, name, key, **overrides):
    return _draft(
        storage,
        game_id,
        name=name,
        variants=[
            {"id": "A", "name": "Now", "values": {}},
            {"id": "B", "name": "New", "values": {key: 60}},
        ],
        **overrides,
    )["id"]


def _status(storage, game_id, *ids):
    return [experiments.get(storage, game_id, item)["status"] for item in ids]


def _order(storage, game_id):
    return [item["id"] for item in experiment_queue.state(storage, game_id)["items"]]


def test_the_queue_is_added_to_reordered_and_emptied(storage, game):  # noqa: F811
    first, second, third = (
        _test(storage, game, name, key)
        for name, key in (("One", "lives"), ("Two", "coins"), ("Three", "hints"))
    )
    for item in (first, second, third):
        experiment_queue.add(storage, game, item, ACTOR)
    assert _order(storage, game) == [first, second, third]
    with pytest.raises(HTTPException, match="already in the queue"):
        experiment_queue.add(storage, game, first, ACTOR)

    experiment_queue.reorder(storage, game, [third, first, second], ACTOR)
    assert _order(storage, game) == [third, first, second]
    for wrong in ([first, second], [first, second, second], [first, second, "gone"]):
        with pytest.raises(HTTPException, match="The queue changed"):
            experiment_queue.reorder(storage, game, wrong, ACTOR)

    experiment_queue.remove(storage, game, first, ACTOR)
    with pytest.raises(HTTPException, match="isn't in the queue"):
        experiment_queue.remove(storage, game, first, ACTOR)
    assert _status(storage, game, first) == ["draft"]
    # Deleting a queued draft, or starting it by hand, takes it out too.
    experiments.delete_draft(storage, game, second, ACTOR)
    experiments.start(storage, game, third, ACTOR)
    assert _order(storage, game) == []
    assert experiment_queue._saved(storage, game) == []
    with pytest.raises(HTTPException, match="Only a draft"):
        experiment_queue.add(storage, game, third, ACTOR)
    actions = [row["action"] for row in remote_config.audit_log(storage, game)]
    assert {"experiment.queue", "experiment.unqueue", "experiment.order"} <= set(actions)


def test_tests_start_one_by_one_in_order(storage, game):  # noqa: F811
    first, second = _test(storage, game, "One", "lives"), _test(storage, game, "Two", "coins")
    experiment_queue.add(storage, game, first, "someone@example.com")
    experiment_queue.add(storage, game, second, ACTOR)
    assert experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, first, second) == ["running", "draft"]
    assert _order(storage, game) == [second]
    assert experiments.get(storage, game, first)["started_by"] == "someone@example.com"
    started = next(
        row for row in remote_config.audit_log(storage, game) if row["action"] == "experiment.start"
    )
    assert (started["via"], started["reason"]) == ("system", "Started from the queue")

    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, second) == ["draft"]  # still only one at a time
    experiments.pause(storage, game, first, ACTOR)  # a paused test keeps its place
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, second) == ["draft"]
    experiments.stop(storage, game, first, ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, first, second) == ["ended", "running"]
    served = remote_config.latest(storage, game)["experiments"]
    assert [test["id"] for test in served] == [second]


def test_an_answered_test_makes_way_only_for_a_test_that_can_start(storage, game):  # noqa: F811
    def answered(name, key):
        item = _test(storage, game, name, key, guardrails=[])
        experiments.start(storage, game, item, ACTOR, now=NOW - timedelta(days=5))
        _play(
            storage,
            game,
            item,
            300,
            revenue={"A": 0.02, "B": 0.05},
            comes_back={"A": True, "B": True},
            start=NOW - timedelta(days=4),
        )
        experiments.enrol_step(storage, game, NOW)
        return item

    first = answered("One", "lives")
    experiments.step(storage, game, NOW, force=True)
    assert experiments.read(storage, game, first)["results"]["state"] == "winner"
    assert _status(storage, game, first) == ["running"]  # nothing waits: the lead decides when

    # The only waiting test changes the same variable, so ending the first would start nothing.
    same = _test(storage, game, "Same variable", "lives")
    experiment_queue.add(storage, game, same, ACTOR)
    reason = experiment_queue.state(storage, game)["items"][0]["reason"]
    assert reason == "After “One” has ended and is decided: same variable."
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, first, same) == ["running", "draft"]

    # A paused queue changes nothing either.
    other = _test(storage, game, "Two", "coins")
    experiment_queue.add(storage, game, other, ACTOR)
    remote_config.save_settings(storage, game, {"queue_on": False}, ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, first, other) == ["running", "draft"]

    remote_config.save_settings(storage, game, {"queue_on": True}, ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, first, same, other) == ["ended", "draft", "running"]
    assert experiments.read(storage, game, same)["queue"] == {
        "position": 1,
        "reason": "Decide “One” first: same variable.",
        "on": True,
        "config_paused": False,
    }
    ended = experiments.read(storage, game, first)
    assert ended["end_reason"] == "answered" and ended["decision"] is None
    # The winner isn't shipped: players are back on the published value until a lead decides.
    config = remote_config.latest(storage, game)["config"]["variables"]
    assert config["lives"]["default"] == 3
    # Once decided, the test on the same variable only waits for a free place.
    experiments.decide(storage, game, first, ShipDecision(variant="B"), ACTOR)
    assert experiment_queue.state(storage, game)["items"][0]["reason"] is None


def test_a_test_that_cannot_start_is_passed_over_with_its_reason(storage, game):  # noqa: F811
    spec = VariableSpec(key="unread", type="int", default=1, description="Not in any build")
    remote_config.save_variable(storage, game, spec, ACTOR)
    blocked = _draft(
        storage,
        game,
        name="Blocked",
        variants=[
            {"id": "A", "name": "Now", "values": {}},
            {"id": "B", "name": "New", "values": {"unread": 2}},
        ],
    )["id"]
    fine = _test(storage, game, "Fine", "coins")
    experiment_queue.add(storage, game, blocked, ACTOR)
    experiment_queue.add(storage, game, fine, ACTOR)
    reasons = [item["reason"] for item in experiment_queue.state(storage, game)["items"]]
    assert "Publish the config first" in reasons[0] and reasons[1] is None
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, blocked, fine) == ["draft", "running"]
    assert _order(storage, game) == [blocked]


def test_the_kill_switch_holds_the_queue(storage, game):  # noqa: F811
    item = _test(storage, game, "One", "lives")
    experiment_queue.add(storage, game, item, ACTOR)
    remote_config.save_settings(storage, game, {"kill": True}, ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, item) == ["draft"]
    assert experiment_queue.state(storage, game)["config_paused"] is True
    assert experiment_queue.plan(storage, game, NOW)["items"][0]["starts_in"] is None


def test_the_plan_gives_no_date_to_a_test_behind_one_on_its_variable(storage, game):  # noqa: F811
    for name, key in (("One", "lives"), ("Again", "lives"), ("Two", "coins")):
        experiment_queue.add(storage, game, _test(storage, game, name, key), ACTOR)
    items = experiment_queue.plan(storage, game, NOW)["items"]
    assert [item["after"] for item in items] == [None, "One", None]
    assert [item["starts_in"] and item["starts_in"]["days"] for item in items] == [0, None, 42]


def test_two_at_once_share_the_players_equally(storage, game):  # noqa: F811
    ids = [
        _test(storage, game, name, key)
        for name, key in (("One", "lives"), ("Two", "coins"), ("Three", "hints"))
    ]
    for item in ids:
        experiment_queue.add(storage, game, item, ACTOR)
    remote_config.save_settings(storage, game, {"tests_at_once": 2}, ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, *ids) == ["running", "running", "draft"]
    shares = [experiments.read(storage, game, item)["share_percent"] for item in ids[:2]]
    assert shares == [50, 50]
    experiments.stop(storage, game, ids[0], ACTOR)
    experiments.step(storage, game, NOW, force=True)
    assert _status(storage, game, *ids) == ["ended", "running", "running"]
    rows = sorted(
        (row["layer_lo"], row["layer_hi"]) for row in experiments._rows(storage, game, active=True)
    )
    assert rows == [(0, 5000), (5000, 10_000)]


def test_the_plan_lines_tests_up_behind_the_running_ones(storage, game, monkeypatch):  # noqa: F811
    days = {"Running": 10, "One": 20, "Two": None, "Three": 5}
    monkeypatch.setattr(
        experiments,
        "_days_left",
        lambda storage, game_id, row, now, plans: lambda share: days[row["name"]],
    )
    running = _test(storage, game, "Running", "ad_interval")
    experiments.start(storage, game, running, ACTOR, now=NOW)
    for name, key in (("One", "lives"), ("Two", "coins"), ("Three", "hints")):
        experiment_queue.add(storage, game, _test(storage, game, name, key), ACTOR)

    def plan():
        items = experiment_queue.plan(storage, game, NOW)["items"]
        return [
            (item["days"], item["most"], item["starts_in"] and tuple(item["starts_in"].values()))
            for item in items
        ]

    # Two can't be estimated: it counts as its longest length, and what follows is "at most".
    assert plan() == [(20, False, (10, False)), (42, True, (30, False)), (5, False, (72, True))]
    remote_config.save_settings(storage, game, {"tests_at_once": 2}, ACTOR)
    assert [item[2] for item in plan()] == [(0, False), (10, False), (20, False)]
    remote_config.save_settings(storage, game, {"queue_on": False}, ACTOR)
    assert [item[2] for item in plan()] == [None, None, None]


def test_an_approved_proposal_waits_its_turn(storage, game):  # noqa: F811
    remote_config.save_settings(storage, game, {"ai_mode": "propose"}, ACTOR)
    running = _test(storage, game, "Running", "ad_interval")
    experiments.start(storage, game, running, ACTOR)
    idea = _test(storage, game, "Idea", "lives")
    proposal = experiment_ai.propose(
        storage, game, "experiment", "Try it", {"experiment_id": idea}, "Why", [], "agent"
    )
    approved = experiment_ai.decide_proposal(
        storage, game, proposal["id"], ProposalDecision(approve=True), ACTOR
    )
    assert approved["status"] == "approved" and approved["result"]["queued"] is True
    assert _order(storage, game) == [idea]
    assert _status(storage, game, idea) == ["draft"]


def test_only_a_lead_changes_the_queue_or_a_test_in_it(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]["id"]
    game = client.post("/v1/games", headers=boss, json={**GAME, "workspace_id": workspace}).json()
    email = ADMIN_EMAIL.replace("boss", "member")
    client.post(
        "/v1/team",
        headers=boss,
        json={
            "email": email,
            "role": "member",
            "workspace_id": workspace,
            "game_ids": [game["id"]],
        },
    )
    member = as_user(email)
    base = f"/v1/games/{game['id']}"
    client.put(f"{base}/features/remote_config", headers=boss, json={"enabled": True})
    variable = {"key": "coins", "type": "int", "default": 5, "description": "Starting coins"}
    client.put(f"{base}/remote-config/variables/coins", headers=boss, json=variable)
    audience = client.post(
        f"{base}/audiences",
        headers=member,
        json={"name": "Android", "description": "Android", "rules": {"platforms": ["android"]}},
    ).json()
    draft = {
        "name": "Coins",
        "hypothesis": "More coins keep players",
        "goal": "retention_d1",
        "audience_id": audience["id"],
        "variants": [
            {"id": "A", "name": "Control"},
            {"id": "B", "name": "More", "values": {"coins": 8}},
        ],
    }
    test = client.post(f"{base}/experiments", headers=member, json=draft).json()["id"]
    one = f"{base}/experiments/{test}"
    assert client.post(f"{one}/queue", headers=member).status_code == 403
    queued = client.post(f"{one}/queue", headers=boss)
    assert queued.status_code == 200, queued.text
    assert [item["id"] for item in queued.json()["items"]] == [test]

    listed = client.get(f"{base}/experiments", headers=member).json()["queue"]
    assert listed["on"] is True and listed["at_once"] == 1
    assert "Publish the config first" in listed["items"][0]["reason"]
    assert client.get(f"{base}/experiments/queue/plan", headers=member).status_code == 200
    # It starts by itself, so a member can't change what will reach players.
    assert client.put(one, headers=member, json=draft).status_code == 403
    assert client.delete(one, headers=member).status_code == 403
    changed = {"name": "Android", "description": "Android", "rules": {"platforms": ["ios"]}}
    assert (
        client.put(f"{base}/audiences/{audience['id']}", headers=member, json=changed).status_code
        == 403
    )
    assert client.put(one, headers=boss, json={**draft, "name": "Renamed"}).status_code == 200
    order = client.put(f"{base}/experiments/queue", headers=boss, json={"ids": [test]})
    assert order.status_code == 200
    assert (
        client.put(f"{base}/experiments/queue", headers=member, json={"ids": [test]}).status_code
        == 403
    )
    assert client.delete(f"{one}/queue", headers=member).status_code == 403
    assert client.delete(f"{one}/queue", headers=boss).json()["items"] == []
    assert client.delete(one, headers=member).status_code == 204


def test_agents_see_the_queue(storage, game):  # noqa: F811
    item = _test(storage, game, "One", "lives")
    experiment_queue.add(storage, game, item, ACTOR)
    listed = experiments.list_experiments(storage, game)
    assert [entry["id"] for entry in listed["queue"]["items"]] == [item]
    assert json.dumps(listed["queue"])
