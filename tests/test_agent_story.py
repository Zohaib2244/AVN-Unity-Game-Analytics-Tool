"""What agents (and a lead's own Claude) can read about why things exist, with no chat to ask."""

from datetime import timedelta

import pytest
from fastapi import HTTPException
from stores import make_storage
from test_backend import team as team  # noqa: F401
from test_experiments import ACTOR, NOW, _draft, _game, _setup_config
from test_remote_config import apps as apps  # noqa: F401

from avn_analytics import agent_story, audiences, experiment_ai, experiments, remote_config
from avn_analytics import storage as storage_module
from avn_analytics.experiment_models import (
    AudienceIn,
    ExperimentIn,
    ProposalDecision,
    VariableRequestIn,
    VariableSpec,
)
from avn_analytics.game_setup import SKILLS, TOPICS
from avn_analytics.models import timestamp


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(
        storage_module, "timestamp", lambda now=None: timestamp(now or NOW - timedelta(days=4))
    )
    monkeypatch.setattr(remote_config, "SNAPSHOT_CHECK_SECONDS", 0)
    return make_storage(tmp_path, read_cache_seconds=0, remote_config=True)


def test_a_variable_needs_its_reason_and_keeps_its_story(storage):
    game_id = _game(storage)
    with pytest.raises(HTTPException, match="what this variable"):
        remote_config.save_variable(
            storage, game_id, VariableSpec(key="lives", type="int", default=3), ACTOR
        )
    spec = VariableSpec(key="lives", type="int", default=3, description="Lives per level")
    remote_config.save_variable(storage, game_id, spec, ACTOR)
    # an edit keeps the story; nothing new is demanded
    remote_config.save_variable(storage, game_id, spec.model_copy(update={"default": 5}), ACTOR)
    told = agent_story.story(storage, game_id, "variable", "lives")
    assert told["what"]["description"] == "Lives per level"
    assert [step["action"] for step in told["timeline"]][0].startswith("variable")
    assert told["timeline"][0]["reason"] == "Lives per level"
    assert told["tests"] == [] and told["learnings"] == []
    with pytest.raises(HTTPException, match="no variable"):
        agent_story.story(storage, game_id, "variable", "nope")
    with pytest.raises(HTTPException):
        agent_story.story(storage, game_id, "thing", "x")


def test_a_variable_request_says_why_and_where(storage):
    game_id = _game(storage)
    with pytest.raises(HTTPException, match="why"):
        remote_config.request_variable(
            storage,
            game_id,
            VariableRequestIn(key="gap", type="int", default=60, where_used="Ad manager"),
            ACTOR,
        )
    remote_config.request_variable(
        storage,
        game_id,
        VariableRequestIn(
            key="gap", type="int", default=60, why="Test ad spacing", where_used="Ad manager"
        ),
        ACTOR,
    )
    asked = experiment_ai.inbox(storage, game_id)["variable_requests"]
    assert [item["key"] for item in asked] == ["gap"]
    told = agent_story.story(storage, game_id, "variable", "gap")
    assert told["what"] is None and told["requests"][0]["why"] == "Test ad spacing"


def test_a_test_needs_its_idea_and_ending_it_writes_a_learning(storage):
    game_id = _game(storage)
    _setup_config(storage, game_id)
    with pytest.raises(HTTPException, match="what you expect"):
        experiments.save(
            storage,
            game_id,
            ExperimentIn(
                name="No idea",
                goal="revenue_d1",
                variants=[
                    {"id": "A", "name": "Now"},
                    {"id": "B", "name": "60", "values": {"ad_interval": 60}},
                ],
            ),
            ACTOR,
        )
    draft = _draft(storage, game_id)
    experiments.start(storage, game_id, draft["id"], ACTOR, now=NOW)
    experiments.stop(storage, game_id, draft["id"], ACTOR, note="Build 1.2 changes the ad flow")
    told = agent_story.story(storage, game_id, "experiment", draft["id"])
    assert told["what"]["hypothesis"] == "More ads, same retention"
    assert [note["status"] for note in told["learnings"]] == ["inconclusive"]
    assert "More ads, same retention" in told["learnings"][0]["notes"]
    assert "Build 1.2" in told["learnings"][0]["notes"]
    assert {step["action"] for step in told["timeline"]} >= {"experiment.start", "experiment.end"}
    # the same learning is found by variable
    found = experiment_ai.learnings(storage, game_id, lambda _g: True, variable="ad_interval")
    assert len(found) == 1


def test_an_audience_needs_to_say_what_it_is_for(storage):
    game_id = _game(storage)
    with pytest.raises(HTTPException, match="what this audience is for"):
        audiences.save(
            storage, game_id, AudienceIn(name="Payers", rules={"payer": True}), ACTOR, manages=True
        )
    made = audiences.save(
        storage,
        game_id,
        AudienceIn(name="Payers", description="Everyone who ever paid", rules={"payer": True}),
        ACTOR,
        manages=True,
    )
    told = agent_story.story(storage, game_id, "audience", made["id"])
    assert told["what"]["description"] == "Everyone who ever paid"
    assert told["timeline"][0]["who"] == ACTOR


def test_decided_proposals_stay_readable(storage):
    game_id = _game(storage)
    _setup_config(storage, game_id)
    remote_config.save_settings(storage, game_id, {"ai_mode": "propose"}, ACTOR)
    proposal = experiment_ai.propose(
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
        storage, game_id, proposal["id"], ProposalDecision(approve=False, note="Too many"), ACTOR
    )
    assert experiment_ai.inbox(storage, game_id)["proposals"] == []
    done = experiment_ai.inbox(storage, game_id, include_decided=True)["proposals"]
    assert [item["status"] for item in done] == ["rejected"]
    told = agent_story.story(storage, game_id, "variable", "ad_interval")
    assert [item["title"] for item in told["proposals"]] == ["Ads every 30 s"]
    assert told["learnings"] and told["learnings"][0]["status"] == "rejected"


def test_the_guides_for_agents_exist():
    for topic in ("remote-config", "experiments"):
        assert topic in TOPICS
        assert (SKILLS / f"{topic}.md").read_text().strip()
