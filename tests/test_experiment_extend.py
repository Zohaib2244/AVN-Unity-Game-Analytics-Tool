"""Extending a running test, planning around the first-day ramp, and letting the last players
finish."""

import json
from datetime import timedelta

import pytest
from fastapi import HTTPException
from test_experiments import ACTOR, NOW, _draft, _game, _play, _setup_config, serve
from test_experiments import storage as storage  # noqa: F401

from avn_analytics import experiments, mcp_manage, releases, remote_config
from avn_analytics.nutbot_base import ToolError

AGENT = "mcp:Agent"
RUN = {"can_run_tests": True}
DAY = timedelta(days=1)
# The fixture's events are received at NOW - 4 days, so a test they join starts before that.
T0 = NOW - 4 * DAY - timedelta(hours=6)


@pytest.fixture
def game(storage):  # noqa: F811
    game_id = _game(storage)
    _setup_config(storage, game_id)
    return game_id


def start(storage, game, at=NOW, **definition):  # noqa: F811
    body = {"goal": "retention_d1", "guardrails": [], "max_days": 4, **definition}
    draft = _draft(storage, game, **body)
    experiments.start(storage, game, draft["id"], ACTOR, now=at)
    return draft["id"]


def state(storage, game, test):  # noqa: F811
    """Everything extending a test must leave alone."""
    row = experiments.get(storage, game, test)
    definition = json.loads(row.pop("definition"))
    definition.pop("max_days")
    for changing in ("updated_at", "row_version"):
        row.pop(changing, None)
    return (
        row,
        definition,
        remote_config.latest(storage, game),
        experiments.enrolment_of(storage, game, f"{test}-A-0", [test]),
        storage.records.one("experiment_results", game_id=game, experiment_id=test)["result"],
    )


def extend(storage, game, test, max_days, why="It needs five days", perms=RUN):  # noqa: F811
    arguments = {"experiment_id": test, "max_days": max_days, "why": why}
    return mcp_manage.run(storage, game, "extend_experiment", arguments, AGENT, perms)


def test_extending_changes_only_the_length_and_the_test_ends_later(storage, game):  # noqa: F811
    test = start(storage, game, at=T0)
    _play(
        storage,
        game,
        test,
        40,
        revenue={"A": 0.02, "B": 0.02},
        comes_back={"A": True, "B": True},
        start=T0,
    )
    experiments.step(storage, game, T0 + DAY, force=True)
    before = state(storage, game, test)
    assert before[3] and json.loads(before[4])["players"] == 40

    answer = extend(storage, game, test, 5)

    assert (answer["old_max_days"], answer["max_days"]) == (4, 5)
    assert answer["ends_at"] == "2026-11-21T06:00:00.000000+00:00"
    assert answer["results_at"] == "2026-11-23T00:00:00.000000+00:00"
    assert state(storage, game, test) == before
    (row,) = [
        row
        for row in remote_config.audit_log(storage, game, target=test)
        if row["action"] == "experiment.extend"
    ]
    assert (row["before"], row["after"]) == ({"max_days": 4}, {"max_days": 5})
    assert (row["reason"], row["actor"], row["via"]) == ("It needs five days", AGENT, "ai")

    # the old end date passes, the new one closes the test
    experiments.step(storage, game, T0 + 4 * DAY, force=True)
    assert experiments.get(storage, game, test)["status"] == "running"
    experiments.step(storage, game, T0 + 5 * DAY, force=True)
    assert experiments.get(storage, game, test)["status"] == "finishing"


def test_extending_is_refused_and_changes_nothing(storage, game):  # noqa: F811
    test = start(storage, game)
    draft = _draft(storage, game, name="Not started")["id"]

    def unchanged():
        return (experiments.get(storage, game, test), remote_config.audit_log(storage, game))

    before = unchanged()
    for days in (4, 3):
        with pytest.raises(HTTPException, match="already runs up to 4 days"):
            extend(storage, game, test, days)
    for days in (181, None, "many"):
        with pytest.raises(ToolError, match="max_days"):
            extend(storage, game, test, days)
    with pytest.raises(ToolError, match="why"):
        extend(storage, game, test, 5, why="  ")
    for perms in ({"can_write": True}, {"can_edit_config": True}):
        with pytest.raises(ToolError, match="may not use extend_experiment"):
            extend(storage, game, test, 5, perms=perms)
    with pytest.raises(HTTPException, match="Edit the draft"):
        extend(storage, game, draft, 60)
    assert unchanged() == before

    experiments.stop(storage, game, test, ACTOR)
    before = unchanged()
    with pytest.raises(HTTPException, match="has ended"):
        extend(storage, game, test, 5)
    assert unchanged() == before


def test_the_last_players_finish_before_the_verdict(storage, game):  # noqa: F811
    test = start(storage, game, at=T0)
    _play(
        storage,
        game,
        test,
        40,
        revenue={"A": 0.02, "B": 0.02},
        comes_back={"A": True, "B": True},
        start=T0 + 3 * DAY + timedelta(hours=11),  # the last day of joining
    )
    closes = T0 + 4 * DAY
    experiments.step(storage, game, closes, force=True)

    row = experiments.get(storage, game, test)
    assert (row["status"], row["ended_at"]) == ("finishing", None)
    snapshot = remote_config.latest(storage, game)
    (served,) = snapshot["experiments"]
    assert served["enrol"] == "none"
    assert serve(snapshot, player="newcomer")["experiments"] == []
    assert serve(snapshot, player="old", enrolled={test: "B"})["values"]["ad_interval"] == 60
    result = experiments.read(storage, game, test)["results"]
    assert result["state"] == "finishing" and result["recommended"] is None
    names = [
        c["what"] for e in releases.config_entries(storage, game) for c in e.get("changes", [])
    ]
    assert "test finishing" in names and "test paused" not in names
    # it holds no place: another test starts beside it without a split
    second = _draft(storage, game, name="Next")["id"]
    assert experiments.room(storage, game, second)["fits"] is True
    experiments.start(storage, game, second, ACTOR, now=closes)
    with pytest.raises(HTTPException, match="running test"):
        experiments.pause(storage, game, test, ACTOR)
    with pytest.raises(HTTPException, match="no new players"):
        experiments.extend(storage, game, test, 9, ACTOR, "more")

    experiments.step(storage, game, T0 + 5 * DAY, force=True)
    assert experiments.get(storage, game, test)["status"] == "finishing"
    experiments.step(storage, game, T0 + 5 * DAY + timedelta(hours=18), force=True)
    item = experiments.read(storage, game, test)
    assert (item["status"], item["end_reason"]) == ("ended", "max_days")
    # everyone who joined on the last day counts
    assert item["results"]["metrics"]["retention_d1"]["players"] == {"A": 20, "B": 20}
    assert item["results"]["state"] in ("winner", "control_wins", "inconclusive")


def test_a_finishing_test_can_be_stopped_and_a_goal_without_a_window_ends_at_once(
    storage,
    game,  # noqa: F811
):
    test = start(storage, game)
    experiments.step(storage, game, NOW + 4 * DAY, force=True)
    assert experiments.stop(storage, game, test, ACTOR)["status"] == "ended"

    other = start(storage, game, at=NOW, goal="ads_per_day")
    experiments.step(storage, game, NOW + 4 * DAY, force=True)
    assert experiments.get(storage, game, other)["status"] == "ended"


def test_planning_counts_the_smaller_first_day():
    days = experiments._days_needed
    # 100 a day, 10% on day one: 10 players then, so 200 take 2.9 days of joining
    assert days("new", 200, 100, 0, 1.0, 1) == 4
    assert days("new", 250, 100, 0, 1.0, 1, 0.1) == 5
    assert experiments._joined("new", 4, 100, 0, 1.0, 0.1) == pytest.approx(310)
    expected = experiments._expected("new", "retention_d1", {"A": 1, "B": 1}, 100, 0, 1.0, 0.1, 4)
    assert expected["ramp_percent"] == 10
    assert expected["players_per_variant_by_end"] == {"A": 105, "B": 105}  # not the last day's
    assert expected["players_per_variant_at_verdict"] == {"A": 155, "B": 155}
