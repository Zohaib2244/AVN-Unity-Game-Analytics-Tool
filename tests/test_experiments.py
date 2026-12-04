"""Remote Config, audiences, A/B tests and the AI planner: serving, assignment, results, safety,
proposals and learnings."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from parity import make_storage
from test_backend import ADMIN_EMAIL, AUTH, GAME, TOKEN, register
from test_backend import team as team  # noqa: F401 - the fixture

from avn_analytics import (
    audiences,
    experiment_ai,
    experiment_stats,
    experiments,
    player_lifetime,
    remote_config,
)
from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.experiment_models import (
    AudienceIn,
    ExperimentIn,
    GameProfileIn,
    OverrideIn,
    ProposalDecision,
    ShipDecision,
    VariableSpec,
)
from avn_analytics.models import Batch, GameCreate

ACTOR = "lead@example.com"
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


# ---- statistics


def test_comparisons_planner_and_sample_ratio():
    better = experiment_stats.compare(
        {"n": 2000, "hits": 700}, {"n": 2000, "hits": 820}, kind="rate"
    )
    assert better["chance_better"] > 0.99 and better["low"] > 0
    same = experiment_stats.compare({"n": 2000, "hits": 700}, {"n": 2000, "hits": 700}, kind="rate")
    assert abs(same["chance_better"] - 0.5) < 1e-9
    worse_is_good = experiment_stats.compare(
        {"n": 500, "hits": 50}, {"n": 500, "hits": 20}, kind="rate", higher_is_better=False
    )
    assert worse_is_good["chance_better"] > 0.99
    # 35% -> 40% retention needs ~1,430 players per variant (80% power, 95%).
    needed = experiment_stats.players_needed(
        kind="rate", baseline=0.35, change=0.05, relative=False
    )
    assert 1400 < needed < 1460
    assert experiment_stats.players_needed(kind="mean", baseline=1.0, change=0.1) is None
    # A 50/50 test that got 46/54 of 10,000 players is broken; 4,980/5,020 is fine.
    assert experiment_stats.sample_ratio([1, 1], [4600, 5400])[1] is True
    assert experiment_stats.sample_ratio([1, 1], [4980, 5020])[1] is False
    capped, limit = experiment_stats.cap([1.0] * 99 + [500.0])
    assert limit == 1.0 and max(capped) == 1.0
    shares = experiment_stats.thompson_weights(
        [{"n": 1000, "hits": 300}, {"n": 1000, "hits": 400}], seed=1
    )
    assert shares[1] > 0.8 and shares[0] >= 0.15 / 2 - 1e-9


def test_a_prior_pulls_small_tests_but_not_big_ones():
    small = experiment_stats.compare(
        {"n": 20, "sum": 20.0, "sumsq": 40.0}, {"n": 20, "sum": 20.0, "sumsq": 40.0}
    )
    pulled = experiment_stats.compare(
        {"n": 20, "sum": 20.0, "sumsq": 40.0},
        {"n": 20, "sum": 20.0, "sumsq": 40.0},
        prior={"mean": 0.2, "sd": 0.1},
    )
    assert small["difference"] == 0 and pulled["difference"] > 0.1


# ---- serving (pure)


def snapshot(**overrides):
    base = {
        "version": 3,
        "config": {
            "variables": {
                "ad_interval": {
                    "type": "int",
                    "default": 90,
                    "min": 30,
                    "max": 180,
                    "allowed": None,
                    "live": True,
                },
                "starter_price": {
                    "type": "string",
                    "default": "4.99",
                    "min": None,
                    "max": None,
                    "allowed": None,
                    "live": False,
                },
            },
            "overrides": [],
        },
        "settings": {
            "holdout_percent": 0,
            "holdout_salt": "h",
            "kill": False,
            "refresh_seconds": 900,
            "protect_countries": [],
        },
        "audiences": {},
        "experiments": [],
    }
    base.update(overrides)
    return base


def experiment(experiment_id="e1", share=(0, 10_000), **overrides):
    return {
        "id": experiment_id,
        "layer": "main",
        "layer_salt": "layer",
        "salt": experiment_id,
        "range": list(share),
        "ramp_until": None,
        "ramp_percent": 10,
        "audience_id": None,
        "enrol": "all",
        "variants": [
            {"id": "A", "weight": 1, "values": {}},
            {"id": "B", "weight": 1, "values": {"ad_interval": 60}},
        ],
        "keys": ["ad_interval"],
        "remove_when_protected": True,
        **overrides,
    }


def serve(snap, player="p", members=(), enrolled=None, days=0, request=None, keys=None):
    return remote_config.serve(
        snap,
        request or {"platform": "android", "country": "US"},
        player,
        set(members),
        enrolled or {},
        days,
        "2026-11-20T00:00:00.000000+00:00",
        keys,
    )


def test_overrides_match_in_order_and_filter_by_the_builds_manifest():
    snap = snapshot()
    snap["audiences"] = {
        "low": {"static": {"device_tiers": ["low"], "salt": "low"}, "behaviour": False}
    }
    snap["config"]["overrides"] = [
        {
            "id": "1",
            "key": "ad_interval",
            "value": 120,
            "audience_id": "low",
            "platforms": [],
            "countries": [],
            "min_version": None,
            "max_version": None,
        },
        {
            "id": "2",
            "key": "ad_interval",
            "value": 45,
            "audience_id": None,
            "platforms": [],
            "countries": ["BR"],
            "min_version": "1.2",
            "max_version": None,
        },
    ]
    assert serve(snap)["values"]["ad_interval"] == 90
    low = {
        "platform": "android",
        "country": "BR",
        "app_version": "1.3.0",
        "device": {"tier": "low"},
    }
    assert serve(snap, request=low)["values"]["ad_interval"] == 120  # first match wins
    brazil = {**low, "device": {"tier": "high"}}
    assert serve(snap, request=brazil)["values"]["ad_interval"] == 45
    assert serve(snap, request={**brazil, "app_version": "1.1.9"})["values"]["ad_interval"] == 90
    answer = serve(snap, keys={"ad_interval": "int"})
    assert answer["values"] == {"ad_interval": 90} and answer["live"] == ["ad_interval"]
    assert serve(snap, keys={"ad_interval": "string"})["values"] == {}  # type the build differs
    snap["settings"]["kill"] = True
    assert serve(snap)["values"] == {}


def test_assignment_is_stable_split_and_respects_holdout_protection_and_layers():
    snap = snapshot(experiments=[experiment(share=(0, 5000))])
    snap["settings"]["holdout_percent"] = 5
    picks = [serve(snap, player=f"p{i}")["experiments"] for i in range(4000)]
    enrolled = [pick[0]["variant"] for pick in picks if pick]
    assert 0.40 < len(enrolled) / 4000 < 0.52  # half the layer, minus the 5% holdout
    assert 0.45 < enrolled.count("B") / len(enrolled) < 0.55
    assert picks == [serve(snap, player=f"p{i}")["experiments"] for i in range(4000)]
    # protected players are never enrolled, but a sticky player keeps their variant
    assert serve(snap, player="p1", members=[remote_config.PROTECTED])["experiments"] == []
    stuck = serve(snap, player="nobody-in-range", enrolled={"e1": "B"})
    assert stuck["experiments"] == [{"id": "e1", "variant": "B"}]
    assert stuck["values"]["ad_interval"] == 60
    # two tests in one layer never share a player
    snap = snapshot(experiments=[experiment("e1", (0, 5000)), experiment("e2", (5000, 10_000))])
    for i in range(500):
        assert len(serve(snap, player=f"q{i}")["experiments"]) == 1
    # a build without the test's keys is left out; ramping enrols a tenth
    snap = snapshot(experiments=[experiment()])
    assert serve(snap, keys={"starter_price": "string"})["experiments"] == []
    ramped = snapshot(experiments=[experiment(ramp_until="2026-11-21T00:00:00.000000+00:00")])
    count = sum(bool(serve(ramped, player=f"r{i}")["experiments"]) for i in range(3000))
    assert 200 < count < 400
    new_only = snapshot(experiments=[experiment(enrol="new")])
    assert serve(new_only, days=3)["experiments"] == []
    assert serve(new_only, player="r1", days=0)["experiments"]


# ---- storage helpers


@pytest.fixture
def storage(tmp_path):
    return make_storage(tmp_path, read_cache_seconds=0, remote_config=True)


def _game(storage):
    return storage.register_game(
        GameCreate(name="Tests", bundle_id=f"com.avn.{uuid4().hex[:8]}", platform="android")
    )["id"]


def _setup_config(storage, game_id):
    remote_config.save_variable(
        storage,
        game_id,
        VariableSpec(key="ad_interval", type="int", default=90, min=30, max=180, live=True),
        ACTOR,
    )
    remote_config.publish(storage, game_id, ACTOR, "first")
    cache = remote_config.SnapshotCache()
    manifest = {"hash": "m1", "keys": [{"key": "ad_interval", "type": "int", "default": 90}]}
    remote_config.answer(
        storage,
        cache,
        game_id,
        {"device_id": "boot", "platform": "android", "app_version": "1.0", "manifest": manifest},
    )
    return cache


def _draft(storage, game_id, **overrides):
    body = {
        "name": "Shorter ad interval",
        "hypothesis": "More ads, same retention",
        "variants": [
            {"id": "A", "name": "Now", "values": {}},
            {"id": "B", "name": "60 s", "values": {"ad_interval": 60}},
        ],
        "goal": "revenue_d1",
        "guardrails": [{"metric": "retention_d1", "max_drop": 0.1}],
        "enrol": "all",
        "min_days": 1,
        **overrides,
    }
    return experiments.save(storage, game_id, ExperimentIn(**body), ACTOR)


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _send(storage, game_id, events):
    for start in range(0, len(events), 400):
        storage.ingest(game_id, Batch.model_validate({"events": events[start : start + 400]}))


def _event(player, name, moment, params=None):
    return {
        "event_id": str(uuid4()),
        "name": name,
        "params": params or {},
        "device_id": player,
        "session_id": f"{player}-{moment:%d}",
        "app_version": "1.0",
        "build": "1",
        "platform": "android",
        "environment": "production",
        "client_ts": _stamp(moment),
    }


def _keep(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        player_lifetime.SUMMARY.refresh(connection)


def _play(storage, game_id, experiment_id, players, *, revenue, comes_back, start):
    """Players who got the config on `start`, earned `revenue[variant]` that day and came back
    the next day when comes_back[variant]."""
    events = []
    for index in range(players):
        variant = "A" if index % 2 == 0 else "B"
        player = f"{experiment_id}-{variant}-{index}"
        events.append(_event(player, "session_start", start))
        events.append(
            _event(
                player,
                "REMOTE_CONFIG_ANALYSIS",
                start + timedelta(seconds=1),
                {
                    "STATE": "Applied",
                    "SOURCE": "fresh",
                    "CONFIG_VERSION": 2,
                    "EXPERIMENTS": f"{experiment_id}:{variant}",
                },
            )
        )
        events.append(
            _event(
                player,
                "AD_ANALYSIS",
                start + timedelta(seconds=30),
                {"STATE": "Revenue", "REVENUE": revenue[variant] * (1 + (index % 5) / 10)},
            )
        )
        if comes_back[variant]:
            events.append(_event(player, "session_start", start + timedelta(days=1)))
    _send(storage, game_id, events)


# ---- the whole lifecycle


def test_a_test_runs_from_draft_to_shipped_with_results_and_a_learning(storage):
    game_id = _game(storage)
    cache = _setup_config(storage, game_id)
    draft = _draft(storage, game_id)
    assert draft["status"] == "draft"
    started = experiments.start(storage, game_id, draft["id"], ACTOR, now=NOW - timedelta(days=5))
    assert started["experiment"]["status"] == "running"
    # the game now gets the test from the published snapshot
    answers = [
        remote_config.answer(
            storage,
            cache,
            game_id,
            {"device_id": f"x{i}", "platform": "android", "manifest": {"hash": "m1"}},
        )
        for i in range(400)
    ]
    assert any(answer["experiments"] for answer in answers)
    assert {a["values"].get("ad_interval") for a in answers if a["experiments"]} <= {90, 60}
    _play(
        storage,
        game_id,
        draft["id"],
        240,
        revenue={"A": 0.02, "B": 0.05},
        comes_back={"A": True, "B": True},
        start=NOW - timedelta(days=4),
    )
    _keep(storage, game_id)
    result = experiments.refresh_results(storage, game_id, draft["id"], now=NOW)
    assert result["by_variant"] == {"A": 120, "B": 120}
    revenue = result["metrics"]["revenue_d1"]
    assert revenue["vs_control"]["B"]["chance_better"] > 0.99
    assert result["state"] == "winner" and result["recommended"] == "B"
    assert not result["sample_ratio"]["mismatch"]
    decided = experiments.decide(
        storage, game_id, draft["id"], ShipDecision(variant="B", note="ship it"), ACTOR
    )
    assert decided["status"] == "decided" and decided["decision"]["outcome"] == "shipped"
    with storage.connect(storage.game_path(game_id)) as connection:
        published = remote_config.latest(connection)
        assert published["config"]["variables"]["ad_interval"]["default"] == 60
        assert published["experiments"] == []
        assert remote_config.variables(connection)["ad_interval"]["default"] == 60
    learned = experiment_ai.learnings(storage, game_id, lambda _g: True, variable="ad_interval")
    assert learned and learned[0]["status"] == "shipped" and learned[0]["effects"]["revenue_d1"] > 0
    actions = [row["action"] for row in remote_config.audit_log(storage, game_id)]
    assert {"experiment.start", "experiment.decide", "publish"} <= set(actions)


def test_a_safety_check_stops_a_test_and_returns_players_to_control(storage, monkeypatch):
    game_id = _game(storage)
    _setup_config(storage, game_id)
    draft = _draft(storage, game_id)
    experiments.start(storage, game_id, draft["id"], ACTOR, now=NOW - timedelta(days=5))
    _play(
        storage,
        game_id,
        draft["id"],
        300,
        revenue={"A": 0.02, "B": 0.02},
        comes_back={"A": True, "B": False},
        start=NOW - timedelta(days=4),
    )
    _keep(storage, game_id)
    queued = []
    monkeypatch.setattr(experiment_ai, "trigger", lambda *args, **kw: queued.append(args[2]))
    assert experiments.step(storage, game_id, NOW, force=True)
    with storage.connect(storage.game_path(game_id)) as connection:
        row = experiments.get(connection, draft["id"])
        assert (row["status"], row["end_reason"]) == ("ended", "safety")
        assert remote_config.latest(connection)["experiments"] == []
        assert experiments.alerts_list(connection)[0]["kind"] == "safety"
    assert queued == ["safety"]


def test_a_start_is_refused_until_it_can_really_run(storage):
    game_id = _game(storage)
    remote_config.save_variable(
        storage, game_id, VariableSpec(key="ad_interval", type="int", default=90), ACTOR
    )
    draft = _draft(storage, game_id)
    with pytest.raises(HTTPException, match="Publish the config first"):
        experiments.start(storage, game_id, draft["id"], ACTOR)
    remote_config.publish(storage, game_id, ACTOR)
    with pytest.raises(HTTPException, match="No build of the game reads"):
        experiments.start(storage, game_id, draft["id"], ACTOR)
    _setup_config(storage, game_id)
    experiments.start(storage, game_id, draft["id"], ACTOR)
    other = _draft(storage, game_id, layer="ads")
    with pytest.raises(HTTPException, match="put this test in that layer"):
        experiments.start(storage, game_id, other["id"], ACTOR)
    full = _draft(storage, game_id, name="Second")
    with pytest.raises(HTTPException, match="has no room"):
        experiments.start(storage, game_id, full["id"], ACTOR)
    with pytest.raises(HTTPException, match="Only a draft can be edited"):
        experiments.save(
            storage,
            game_id,
            ExperimentIn(
                **{
                    "name": "x",
                    "goal": "revenue_d1",
                    "variants": [
                        {"id": "A", "name": "A"},
                        {"id": "B", "name": "B", "values": {"ad_interval": 50}},
                    ],
                }
            ),
            ACTOR,
            experiment_id=draft["id"],
        )


def test_values_out_of_bounds_and_unpublished_drafts_never_reach_players(storage):
    game_id = _game(storage)
    cache = _setup_config(storage, game_id)
    with pytest.raises(HTTPException, match="above the maximum"):
        remote_config.save_override(
            storage, game_id, OverrideIn(key="ad_interval", value=500), ACTOR
        )
    remote_config.save_override(
        storage, game_id, OverrideIn(key="ad_interval", value=45, countries=["BR"]), ACTOR
    )
    request = {"device_id": "d", "platform": "android", "manifest": {"hash": "m1"}}
    assert remote_config.answer(storage, cache, game_id, request, "BR")["values"] == {
        "ad_interval": 90
    }  # the override is a draft until published
    remote_config.publish(storage, game_id, ACTOR)
    assert remote_config.answer(storage, cache, game_id, request, "BR")["values"] == {
        "ad_interval": 45
    }
    remote_config.rollback(storage, game_id, 1, ACTOR)
    assert remote_config.answer(storage, cache, game_id, request, "BR")["values"] == {
        "ad_interval": 90
    }
    with pytest.raises(HTTPException, match="Someone published"):
        remote_config.publish(storage, game_id, ACTOR, expected_version=1)


# ---- audiences


def test_behaviour_audiences_and_protected_players_are_worked_out_by_the_worker(storage):
    game_id = _game(storage)
    start = NOW - timedelta(days=3)
    events = []
    for index in range(6):
        player = f"payer-{index}" if index < 2 else f"free-{index}"
        events.append(_event(player, "session_start", start))
        if index < 2:
            events.append(
                _event(
                    player,
                    "IAP_ANALYSIS",
                    start + timedelta(minutes=1),
                    {"STATE": "Purchased", "PRICE": 1.99},
                )
            )
    _send(storage, game_id, events)
    _keep(storage, game_id)
    payers = audiences.save(
        storage, game_id, AudienceIn(name="Payers", rules={"payer": True}), ACTOR, manages=True
    )
    preview = audiences.preview(
        storage, game_id, AudienceIn(name="x", rules={"payer": False}).rules, now=NOW
    )
    assert preview["players_30d"] == 4 and preview["payers"] == 0
    with storage.connect(storage.game_path(game_id)) as connection:
        assert audiences.refresh_step(storage, connection, NOW, force=True)
        members = {
            row[0]
            for row in connection.execute(
                "SELECT player FROM audience_members WHERE audience_id=?", (payers["id"],)
            )
        }
        protected = {
            row[0]
            for row in connection.execute(
                "SELECT player FROM audience_members WHERE audience_id=?",
                (remote_config.PROTECTED,),
            )
        }
    assert members == {"payer-0", "payer-1"} == protected
    with pytest.raises(HTTPException):
        audiences.save(storage, game_id, AudienceIn(name="payers", rules={}), ACTOR, manages=True)


# ---- the AI side


def test_proposals_wait_for_a_lead_and_rejections_become_learnings(storage):
    game_id = _game(storage)
    _setup_config(storage, game_id)
    draft = experiments.save(
        storage,
        game_id,
        ExperimentIn(
            name="AI idea",
            goal="revenue_d1",
            variants=[
                {"id": "A", "name": "Now"},
                {"id": "B", "name": "60", "values": {"ad_interval": 60}},
            ],
        ),
        "nutbot-planner",
        via="ai",
    )
    proposal = experiment_ai.propose(
        storage,
        game_id,
        "experiment",
        "Start the 60 s test",
        {"experiment_id": draft["id"]},
        "Ad revenue per player is low",
        ["revenue_d1 0.02"],
        "nutbot-planner",
    )
    with storage.connect(storage.game_path(game_id)) as connection:
        assert experiments.get(connection, draft["id"])["status"] == "draft"  # nothing ran
    approved = experiment_ai.decide_proposal(
        storage, game_id, proposal["id"], ProposalDecision(approve=True), ACTOR
    )
    assert approved["status"] == "approved"
    with storage.connect(storage.game_path(game_id)) as connection:
        assert experiments.get(connection, draft["id"])["status"] == "running"
    rejected = experiment_ai.propose(
        storage,
        game_id,
        "config",
        "Ads every 30 s",
        {"key": "ad_interval", "value": 30},
        "More ads",
        [],
        "nutbot-planner",
    )
    experiment_ai.decide_proposal(
        storage,
        game_id,
        rejected["id"],
        ProposalDecision(approve=False, note="Too aggressive for new players"),
        ACTOR,
    )
    notes = experiment_ai.learnings(storage, game_id, lambda _g: True, search="aggressive")
    assert notes and notes[0]["status"] == "rejected"
    with pytest.raises(HTTPException):
        experiment_ai.propose(
            storage, game_id, "config", "Bad", {"key": "ad_interval", "value": 999}, "", [], "x"
        )
    for index in range(experiment_ai.MAX_PENDING_AI):
        try:
            experiment_ai.propose(
                storage,
                game_id,
                "config",
                f"p{index}",
                {"key": "ad_interval", "value": 60},
                "",
                [],
                "nutbot-planner",
            )
        except HTTPException:
            break
    with pytest.raises(HTTPException, match="already"):
        experiment_ai.propose(
            storage,
            game_id,
            "config",
            "one more",
            {"key": "ad_interval", "value": 60},
            "",
            [],
            "nutbot-planner",
        )


def test_learnings_follow_game_similarity_and_estimates_explain_themselves(storage):
    puzzle, twin, shooter = _game(storage), _game(storage), _game(storage)
    experiment_ai.save_profile(
        storage,
        puzzle,
        GameProfileIn(genre="puzzle", monetisation="ads", core_loop="sort colour rings"),
        ACTOR,
    )
    experiment_ai.save_profile(
        storage,
        twin,
        GameProfileIn(genre="puzzle", monetisation="ads", core_loop="sort fruit rings"),
        ACTOR,
    )
    experiment_ai.save_profile(
        storage,
        shooter,
        GameProfileIn(genre="shooter", monetisation="purchases", different=[puzzle]),
        ACTOR,
    )
    for game, effect in ((twin, 0.12), (shooter, -0.3)):
        experiment_ai.add_learning(
            storage,
            game,
            {
                "summary": "Ads every 60 s",
                "variable": "ad_interval",
                "change": "90 → 60",
                "effects": {"revenue_d7": effect},
                "evidence": "strong",
                "status": "shipped",
            },
            ACTOR,
        )
    found = experiment_ai.learnings(storage, puzzle, lambda _g: True, variable="ad_interval")
    assert [item["game_id"] for item in found] == [twin]  # the shooter is marked different
    assert found[0]["similarity"] >= 0.6
    hidden = experiment_ai.learnings(storage, puzzle, lambda g: g == puzzle, variable="ad_interval")
    assert hidden == []  # only games the person may see
    guess = experiment_ai.estimate(
        storage, puzzle, lambda _g: True, variable="ad_interval", metric="revenue_d7"
    )
    assert guess["available"] and guess["low"] < 0.12 < guess["high"]
    assert guess["explain"]["evidence"][0]["game_id"] == twin
    assert guess["label"] == "Estimate, not a result"
    nothing = experiment_ai.estimate(
        storage, puzzle, lambda _g: True, variable="other", metric="revenue_d7"
    )
    assert not nothing["available"] and "No earlier result" in nothing["reason"]


def test_the_planner_only_queues_when_the_game_allows_it(storage):
    game_id = _game(storage)
    assert experiment_ai.trigger(storage, game_id, "manual", "x") is None  # game's AI is off
    remote_config.save_settings(
        storage, game_id, {"ai_mode": "propose", "agent_runs_per_day": 1}, ACTOR
    )
    first = experiment_ai.trigger(storage, game_id, "manual", "x")
    assert first and experiment_ai.trigger(storage, game_id, "manual", "x") is None  # deduped
    task = experiment_ai.next_task(storage, NOW)
    assert task["id"] == first
    experiment_ai.finish_task(storage, first, "done")
    experiment_ai.trigger(storage, game_id, "decision", "y")
    assert experiment_ai.next_task(storage, NOW) is None  # today's one run is used
    assert experiment_ai.next_task(storage, NOW + timedelta(days=1)) is not None


# ---- the API: roles, the public endpoint, NutBot


@pytest.fixture
def apps(tmp_path):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN, remote_config=True)
    with TestClient(create_app(settings, admin=True)) as admin:
        with TestClient(create_app(settings)) as ingest:
            yield admin, ingest, settings


def test_the_public_endpoint_answers_with_etags_and_can_be_turned_off(apps, tmp_path):
    admin, ingest, settings = apps
    game = register(admin)
    base = f"/v1/games/{game['id']}/remote-config"
    variable = {"key": "ad_interval", "type": "int", "default": 90, "min": 30, "max": 180}
    assert (
        admin.put(f"{base}/variables/ad_interval", headers=AUTH, json=variable).status_code == 200
    )
    bad = {**variable, "default": 999}
    assert admin.put(f"{base}/variables/ad_interval", headers=AUTH, json=bad).status_code == 400
    assert admin.post(f"{base}/publish", headers=AUTH, json={}).json()["version"] == 1
    body = {
        "device_id": "d1",
        "platform": "android",
        "manifest": {"hash": "h", "keys": [{"key": "ad_interval", "type": "int"}]},
    }
    key = {"X-API-Key": game["key"]["api_key"]}
    first = ingest.post("/v1/config", headers=key, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["values"] == {"ad_interval": 90} and first.json()["config_version"] == 1
    tag = first.headers["ETag"]
    again = ingest.post("/v1/config", headers={**key, "If-None-Match": tag}, json=body)
    assert again.status_code == 304
    assert ingest.post("/v1/config", headers={"X-API-Key": "nope"}, json=body).status_code == 401
    assert ingest.post("/v1/config", headers=key, json={"platform": "x"}).status_code == 400
    overview = admin.get(base, headers=AUTH).json()
    assert overview["builds"][0]["keys"] == ["ad_interval"]
    off = replace(settings, remote_config=False)
    with TestClient(create_app(off)) as closed:
        assert closed.post("/v1/config", headers=key, json=body).status_code == 404
    health = admin.get(f"{base}/health", headers=AUTH).json()
    assert "summary" in health


def test_roles_decide_who_may_publish_start_and_set_the_ai(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]
    game = client.post(
        "/v1/games", headers=boss, json={**GAME, "workspace_id": workspace["id"]}
    ).json()
    for email, role in (("lead@example.com", "lead"), ("dev@example.com", "member")):
        body = {
            "email": email,
            "role": role,
            "workspace_id": workspace["id"],
            "game_ids": [game["id"]],
        }
        assert client.post("/v1/team", headers=boss, json=body).status_code == 201
    lead, dev = as_user("lead@example.com"), as_user("dev@example.com")
    switch = f"/v1/games/{game['id']}/features/remote_config"
    assert client.put(switch, headers=boss, json={"enabled": True}).status_code == 200
    base = f"/v1/games/{game['id']}/remote-config"
    variable = {"key": "coins", "type": "int", "default": 5}
    assert client.put(f"{base}/variables/coins", headers=dev, json=variable).status_code == 200
    assert client.post(f"{base}/publish", headers=dev, json={}).status_code == 403
    assert client.post(f"{base}/publish", headers=lead, json={}).status_code == 200
    ai = {"ai_mode": "propose"}
    assert client.put(f"{base}/settings", headers=lead, json=ai).status_code == 403
    assert client.put(f"{base}/settings", headers=boss, json=ai).json()["ai_mode"] == "propose"
    protect = {"protect_payers": False}
    assert client.put(f"{base}/settings", headers=dev, json=protect).status_code == 403
    assert client.put(f"{base}/settings", headers=lead, json=protect).status_code == 200


def test_nutbot_tools_refuse_while_the_games_ai_is_off(storage):
    from avn_analytics.nutbot_base import ToolError
    from avn_analytics.nutbot_experiments import ExperimentTools

    game_id = _game(storage)

    class Tools(ExperimentTools):
        def __init__(self):
            self.storage = storage

    class Run:
        principal = type("P", (), {"email": "someone@example.com"})()
        workspace_id = None

    tools = Tools()
    with pytest.raises(ToolError, match="off for this game"):
        tools.tool_get_config(Run(), game_id, {})
    remote_config.save_settings(storage, game_id, {"ai_mode": "advise"}, ACTOR)
    assert tools.tool_get_config(Run(), game_id, {})["variables"] == []
    request = tools.tool_request_variable(
        Run(),
        game_id,
        {
            "key": "ad_interval",
            "type": "int",
            "default": 90,
            "where_used": "between levels",
            "why": "To test ad frequency",
        },
    )
    assert request["via"] == "ai" and request["status"] == "requested"
    with pytest.raises(ToolError):
        tools.tool_draft_experiment(
            Run(), game_id, {"name": "x", "hypothesis": "y", "variants": [], "goal": "revenue_d1"}
        )


# ---- experimental features: Remote Config is switched on per game


def test_remote_config_is_off_until_an_admin_turns_it_on_for_a_game(tmp_path):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN)  # AVN_REMOTE_CONFIG stays off
    with TestClient(create_app(settings, admin=True)) as admin:
        with TestClient(create_app(settings)) as ingest:
            game, other = register(admin), register(admin, bundle="com.avn.other")
            key = {"X-API-Key": game["key"]["api_key"]}
            body = {"device_id": "d1", "platform": "android"}
            base = f"/v1/games/{game['id']}"
            assert ingest.post("/v1/config", headers=key, json=body).status_code == 404
            closed = admin.get(f"{base}/remote-config", headers=AUTH)
            assert closed.status_code == 404 and "turned off" in closed.json()["detail"]
            assert admin.get(f"{base}/experiments", headers=AUTH).status_code == 404
            listing = admin.get("/v1/experimental", headers=AUTH).json()
            assert {g["id"]: g["features"] for g in listing["games"]} == {
                game["id"]: {"remote_config": False},
                other["id"]: {"remote_config": False},
            }
            on = admin.put(f"{base}/features/remote_config", headers=AUTH, json={"enabled": True})
            assert on.json() == {"feature": "remote_config", "enabled": True}
            assert admin.get(f"{base}/remote-config", headers=AUTH).status_code == 200
            assert ingest.post("/v1/config", headers=key, json=body).status_code == 200
            # only that game
            other_key = {"X-API-Key": other["key"]["api_key"]}
            assert ingest.post("/v1/config", headers=other_key, json=body).status_code == 404
            games = {g["id"]: g for g in admin.get("/v1/games", headers=AUTH).json()}
            assert games[game["id"]]["features"]["remote_config"] is True
            assert games[other["id"]]["features"]["remote_config"] is False
            glance = {
                g["id"]: g["rollout"]
                for g in admin.get("/v1/experimental", headers=AUTH).json()["games"]
            }
            assert glance[other["id"]] is None and glance[game["id"]]["published_version"] is None
            off = admin.put(f"{base}/features/remote_config", headers=AUTH, json={"enabled": False})
            assert off.json()["enabled"] is False
            assert ingest.post("/v1/config", headers=key, json=body).status_code == 404
            assert (
                admin.put(
                    f"{base}/features/nothing", headers=AUTH, json={"enabled": True}
                ).status_code
                == 404
            )


def test_only_the_admin_switches_features_and_the_worker_skips_games_without_it(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]
    game = client.post(
        "/v1/games", headers=boss, json={**GAME, "workspace_id": workspace["id"]}
    ).json()
    body = {
        "email": "lead2@example.com",
        "role": "lead",
        "workspace_id": workspace["id"],
        "game_ids": [game["id"]],
    }
    assert client.post("/v1/team", headers=boss, json=body).status_code == 201
    lead = as_user("lead2@example.com")
    url = f"/v1/games/{game['id']}/features/remote_config"
    assert client.put(url, headers=lead, json={"enabled": True}).status_code == 403
    assert client.get("/v1/experimental", headers=lead).status_code == 403
    assert client.put(url, headers=boss, json={"enabled": True}).status_code == 200
    assert client.get(f"/v1/games/{game['id']}/remote-config", headers=lead).status_code == 200


def test_numbers_in_sentences_read_evenly():
    assert experiments.figure(1234.5) == "1,235"
    assert experiments.figure(12.345) == "12.3"
    assert experiments.figure(0.1234) == "0.123"
    assert experiments.figure(0.0213) == "0.0213"
    assert experiments.figure(90.0) == "90"
    assert experiments.figure(None) == "n/a"
