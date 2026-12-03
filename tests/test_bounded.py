"""Tier 3 questions (bounded.py): capped ranges, honest "can't answer" results, stated samples."""

import json
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_backend import event, register, send
from test_mcp import call as mcp_call
from test_mcp import make_key, make_settings
from test_nutbot import bot, call, tools  # noqa: F401  (fixtures)

from avn_analytics import bounded, insights, nutbot_tools, readbudget, usage
from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.nutbot import TOOLS

FUNNEL = {"steps": [{"event": "first_open"}, {"event": "done"}]}


def answer(nutbot, run, tool, **arguments):
    error, text = call(nutbot, run, tool, **arguments)
    return error, json.loads(text)


@pytest.fixture
def crowd(tools, bot):  # noqa: F811
    """The two-player game of `tools` plus 38 more players (40 in all), each with a few events."""
    admin, game, nutbot, make = tools
    _, _, settings = bot
    events = []
    for number in range(38):
        device = f"p{number:02d}"
        for index in range(3 + number % 4):
            events.append(
                event(
                    name="LEVEL_ANALYSIS" if index else "first_open",
                    params={"Started": str(index)} if index else {},
                    device_id=device,
                    session_id=f"s-{device}",
                    client_ts=f"2026-10-04T11:{index:02d}:00Z",
                )
            )
    with TestClient(create_app(settings)) as ingest:
        assert send(ingest, game, events).status_code == 200
    return admin, game, nutbot, make


def players_in_range(nutbot, game):
    listing = insights.players(
        nutbot.storage, game["id"], "2026-10-01T00:00:00Z", "2026-10-06T00:00:00Z", limit=100
    )
    return [row["player"] for row in listing["players"]]


# ---- the range


def test_a_long_range_is_cut_and_says_so(tools):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(
        nutbot, make(), "run_funnel", **FUNNEL, start="2026-01-01", end="2026-10-05"
    )
    assert not error
    cut = data["range_cut"]
    assert cut["used"] == {"start": "2026-07-08", "end": "2026-10-05", "days": 90}
    assert cut["asked"]["days"] == 278 and "AVN_FREEFORM_MAX_DAYS" in cut["why"]
    assert [step["players"] for step in data["steps"]] == [2, 2]  # the newest days are kept


def test_a_range_within_the_limit_is_untouched(tools):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(
        nutbot, make(), "run_funnel", **FUNNEL, start="2026-07-08", end="2026-10-05"
    )
    assert not error and "range_cut" not in data
    error, data = answer(nutbot, make(), "run_funnel", **FUNNEL)
    assert not error and "range_cut" not in data


def test_the_limit_is_a_setting(tools, bot):  # noqa: F811
    _, _, nutbot, make = tools
    _, _, settings = bot
    object.__setattr__(settings, "freeform_max_days", 10)
    error, data = answer(
        nutbot, make(), "run_funnel", **FUNNEL, start="2026-09-01", end="2026-10-05"
    )
    assert data["range_cut"]["used"] == {"start": "2026-09-26", "end": "2026-10-05", "days": 10}
    with pytest.raises(ValueError, match="AVN_FREEFORM_MAX_DAYS"):
        Settings(data_dir=settings.data_dir, admin_token="x", freeform_max_days=0)


def test_only_free_form_calls_are_cut(tools):  # noqa: F811
    _, _, nutbot, make = tools
    long = {"start": "2026-01-01", "end": "2026-10-05"}
    # Players without conditions or a heavy sort read the kept player table: no cut.
    error, data = answer(nutbot, make(), "find_players", **long)
    assert not error and "range_cut" not in data
    # With a condition (or one of the sorts that read every player's history) they are cut.
    error, data = answer(nutbot, make(), "find_players", **long, conditions=[{"event": "done"}])
    assert not error and data["range_cut"]["used"]["days"] == 90
    error, data = answer(nutbot, make(), "find_players", **long, sort="earned")
    assert not error and data["range_cut"]["used"]["days"] == 90
    # level and country read the kept player table: not cut
    for sort in ("level", "country"):
        error, data = answer(nutbot, make(), "find_players", **long, sort=sort)
        assert not error and "range_cut" not in data
    # count_events: a parameter test is the unusual case.
    error, data = answer(nutbot, make(), "count_events", event="done", **long)
    assert not error and "range_cut" not in data
    error, data = answer(
        nutbot,
        make(),
        "count_events",
        event="LEVEL_ANALYSIS",
        where=[{"param": "Started", "op": "eq", "value": "1"}],
        **long,
    )
    assert not error and data["range_cut"]["used"]["days"] == 90
    # ... unless the kept per-player-day rows answer it exactly (a kept parameter, counted).
    error, data = answer(
        nutbot,
        make(),
        "count_events",
        event="LEVEL_ANALYSIS",
        where=[{"param": "STATE", "op": "eq", "value": "Completed"}],
        group_by=["param:REASON"],
        **long,
    )
    assert not error and "range_cut" not in data
    assert bounded.freeform(
        "count_events",
        {
            "event": "LEVEL_ANALYSIS",
            "where": [{"param": "STATE", "op": "eq", "value": "x"}],
            "metric": "sum",
            "param": "SCORE",
        },
    )


def test_a_too_long_range_is_not_a_hard_error_for_these_tools(tools):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(nutbot, make(), "get_behaviour", start="2024-01-01", end="2026-10-05")
    assert not error and data["range_cut"]["used"]["days"] == 90
    # tools outside the tier keep their own limit
    error, text = call(nutbot, make(), "get_level_progress", start="2024-01-01", end="2026-10-05")
    assert error and "366" in text


# ---- when it can't finish


def test_a_spent_budget_is_an_honest_answer_not_an_error(tools, monkeypatch):  # noqa: F811
    _, _, nutbot, make = tools
    monkeypatch.setattr(bounded, "seconds", lambda settings: 1e-9)
    error, data = answer(nutbot, make(), "run_funnel", **FUNNEL)
    assert not error and data["available"] is False
    assert "did not finish" in data["reason"]
    assert "Narrow the date range" in data["hint"] and "filter" in data["hint"]
    # the other tools of the tier answer the same way
    error, data = answer(nutbot, make(), "get_behaviour")
    assert not error and data["available"] is False
    # a tool outside the tier keeps its own behaviour
    error, text = call(nutbot, make(), "list_events")
    assert not error and "available" not in json.loads(text)


def test_size_caps_become_honest_answers_and_other_errors_stay(tools, monkeypatch):  # noqa: F811
    _, _, nutbot, make = tools

    def too_big(*args, **kwargs):
        raise HTTPException(400, "Too many events in this range for a funnel. Pick fewer days.")

    monkeypatch.setattr(insights, "funnel", too_big)
    error, data = answer(
        nutbot, make(), "run_funnel", **FUNNEL, start="2026-09-01", end="2026-10-05"
    )
    assert not error and data["available"] is False
    assert data["reason"].startswith("Too many events")
    assert data["hint"].startswith("Narrow the date range to 17 days")

    def bad(*args, **kwargs):
        raise HTTPException(400, "Unknown step.")

    monkeypatch.setattr(insights, "funnel", bad)
    error, text = call(nutbot, make(), "run_funnel", **FUNNEL)
    assert error and "Unknown step" in text


def test_the_honest_answer_arrives_while_the_callers_budget_is_unspent(tools, monkeypatch):  # noqa: F811
    _, _, nutbot, make = tools
    outer = readbudget.Budget(0, deadline=time.monotonic() + 100)
    monkeypatch.setattr(bounded, "seconds", lambda settings: 1e-9)  # the work's own is spent
    with readbudget.use(outer):
        error, data = answer(nutbot, make(), "run_funnel", **FUNNEL)
        assert not outer.spent()  # so the caller's own check after the tool does not fail
        readbudget.check()
    assert not error and data["available"] is False


def test_the_work_budget_ends_a_margin_before_the_callers(monkeypatch):
    class Settings:
        read_deadline_seconds = 120

    outer = readbudget.Budget(0, deadline=time.monotonic() + 100)
    with readbudget.use(outer), bounded.budget(Settings) as inner:
        assert readbudget.current() is inner and inner is not outer
        assert inner.abandoned is outer.abandoned
        margin = outer.deadline - inner.deadline
        assert bounded.MARGIN_SECONDS - 0.01 <= margin <= bounded.MARGIN_SECONDS + 0.01
        inner.steps = 300_000
    assert outer.steps == 300_000 and readbudget.current() is None  # counted for the caller
    short = readbudget.Budget(0, deadline=time.monotonic() + 1)
    with readbudget.use(short), bounded.budget(Settings) as inner:
        assert 0.05 <= short.deadline - inner.deadline <= 0.11  # a tenth of what is left
    outer.abandoned.set()
    with readbudget.use(outer), bounded.budget(Settings) as inner:
        assert inner.spent()  # nobody is waiting any more


def test_over_mcp_a_slow_tool_is_an_honest_answer_not_a_timeout_error(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, read_deadline_seconds=2)
    with TestClient(create_app(settings, admin=True)) as admin:
        game = register(admin)
        key = make_key(admin, game_ids=[game["id"]])["secret"]
        nutbot = admin.app.state.nutbot

        def slow_funnel(run, game_id, arguments):
            time.sleep(1.85)  # past the work's budget (1.8 s), inside the request's (2 s)
            return {"steps": []}

        monkeypatch.setattr(nutbot, "tool_run_funnel", slow_funnel)
        error, text = mcp_call(admin, key, "run_funnel", **FUNNEL)
        assert not error, text
        data = json.loads(text)
        assert data["available"] is False and "did not finish" in data["reason"]


def test_every_tool_of_the_tier_exists_and_says_so_in_its_description():
    by_name = {tool["name"]: tool for tool in TOOLS}
    assert bounded.TOOLS <= by_name.keys()
    for name in bounded.ALWAYS:
        assert "available=false" in by_name[name]["description"]
        assert "When it uses" not in by_name[name]["description"]
    for name, when in bounded.WHEN.items():  # only sometimes bounded: says when
        assert f"When it uses {when}" in by_name[name]["description"]
    for name in ("get_overview", "compare_player"):
        assert "available=false" not in by_name[name]["description"]


# ---- find_players sorts


def test_the_heavy_sorts_are_declared(tools):  # noqa: F811
    description = next(tool for tool in TOOLS if tool["name"] == "find_players")["inputSchema"][
        "properties"
    ]["sort"]["description"]
    for sort in (*bounded.HEAVY_SORTS, "level", "country"):
        assert sort in description


def test_sorting_by_what_a_player_earned_is_bounded(tools, monkeypatch):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(nutbot, make(), "find_players", sort="earned")
    assert not error and len(data["players"]) == 2  # a few players: it just works
    monkeypatch.setattr(bounded, "MAX_VALUE_SORT_PLAYERS", 1)
    seen = []
    real = usage.note
    monkeypatch.setattr(usage, "note", lambda **kw: seen.append(kw.get("outcome")) or real(**kw))
    error, data = answer(nutbot, make(), "find_players", sort="paid_back")
    assert not error and data["available"] is False
    assert "2 players match" in data["reason"] and "last_seen" in data["hint"]
    assert "too_many" in seen  # the usage log shows it was refused, not answered


# ---- stated, repeatable samples


def test_small_answers_are_exactly_what_they_were(tools):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(nutbot, make(), "compare_cohorts", a={"name": "a"}, b={"name": "b"})
    assert not error and data["a"]["sampled"] is False and "how_chosen" not in data["a"]
    error, data = answer(nutbot, make(), "compare_player", player="a")
    assert data["sampled"] is False and "how_chosen" not in data
    error, data = answer(nutbot, make(), "get_behaviour")
    assert "sequences_sample" not in data


def test_a_cohort_sample_is_random_stated_and_repeatable(crowd, monkeypatch):
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "SAMPLE_PLAYERS", 10)
    everyone = players_in_range(nutbot, game)
    assert len(everyone) == 40
    error, first = answer(nutbot, make(), "compare_cohorts", a={"name": "a"}, b={"name": "b"})
    assert not error
    cohort = first["a"]
    below = bounded.sample_threshold(40, 10)
    expected = sum(1 for player in everyone if bounded.player_hash(player) < below)
    assert cohort["players"] == 40 and cohort["sampled"] is True
    assert cohort["sample_size"] == expected and 0 < expected <= 20
    assert cohort["players_in_range"] == 40
    assert "random sample of about 1 in 4 players" in cohort["how_chosen"]
    assert "not the most active" in cohort["how_chosen"]  # says what it is not
    error, again = answer(nutbot, make(), "compare_cohorts", a={"name": "a"}, b={"name": "b"})
    assert again == first  # the same data gives the same sample


def test_a_sample_nests_as_the_crowd_grows():
    ids = [f"player-{n}" for n in range(5000)]

    def sample(total):
        below = bounded.sample_threshold(total, 500)
        return {pid for pid in ids if bounded.player_hash(pid) < below}

    # One more player on the edge of the limit changes the sample by a handful of players, and
    # growing keeps the players that stay (a smaller sample is part of the earlier one).
    first, second = sample(1000), sample(1001)
    assert second <= first and len(first - second) <= 5
    assert sample(2000) <= first
    assert bounded.sample_threshold(500, 500) is None  # nobody is left out


def test_a_sample_does_not_change_the_kept_table_path(crowd, monkeypatch):
    """The sampled re-read keeps reading the kept player table (no all-facts GROUP BY)."""
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "SAMPLE_PLAYERS", 10)
    calls = []
    real = insights.player_table
    monkeypatch.setattr(insights, "player_table", lambda *a, **k: calls.append(1) or real(*a, **k))
    error, data = answer(nutbot, make(), "compare_player", player="a")
    assert not error and data["sampled"] is True
    assert len(calls) == 2, calls  # the plain read and the sampled one
    below = bounded.sample_threshold(40, 10)
    kept = insights.players(
        nutbot.storage, game["id"], "2026-10-01T00:00:00Z", "2026-10-06T00:00:00Z",
        limit=100, sample_below=below,
    )  # fmt: skip
    assert data["sample_size"] == len(kept["players"]) > 0
    # the same players as the facts read (which the tool uses with conditions or search)
    searched = insights.players(
        nutbot.storage, game["id"], "2026-10-01T00:00:00Z", "2026-10-06T00:00:00Z",
        limit=100, sample_below=below, search="p",
    )  # fmt: skip
    assert {row["player"] for row in searched["players"]} == {
        row["player"] for row in kept["players"] if "p" in row["player"]
    }


def test_compare_player_keeps_the_asked_players_own_row(crowd, monkeypatch):
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "SAMPLE_PLAYERS", 10)
    below = bounded.sample_threshold(40, 10)
    assert bounded.player_hash("a") >= below  # the player is not in the sample
    error, data = answer(nutbot, make(), "compare_player", player="a")
    assert not error and data["sampled"] is True
    assert data["them"]["events"] == 8 and data["them"]["last_seen"]  # not lost to the sample
    assert 0 <= data["all_active_players"]["events"]["percentile"] <= 100


def test_a_long_range_compare_player_is_budgeted_not_cut(crowd, monkeypatch):
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "SAMPLE_PLAYERS", 10)
    error, data = answer(
        nutbot, make(), "compare_player", player="a", start="2025-10-06", end="2026-10-05"
    )
    assert not error and data["sampled"] is True and "range_cut" not in data
    monkeypatch.setattr(bounded, "seconds", lambda settings: 1e-9)
    error, data = answer(
        nutbot, make(), "compare_player", player="a", start="2025-10-06", end="2026-10-05"
    )
    assert not error and data["available"] is False  # an honest answer, not a 504 error


def test_group_by_as_a_string_is_free_form():
    assert bounded.freeform("count_events", {"group_by": ["param:LEVEL_ID"]})
    assert bounded.freeform("count_events", {"group_by": "param:LEVEL_ID"})
    assert not bounded.freeform("count_events", {"group_by": "day"})
    cohort = json.dumps({"conditions": [{"event": "done"}]})  # sent as JSON text
    assert bounded.freeform("compare_cohorts", {"a": cohort, "b": {"name": "b"}})
    assert not bounded.freeform("compare_cohorts", {"a": "nonsense", "b": {"name": "b"}})


def test_behaviour_samples_players_not_the_first_by_id(crowd, monkeypatch):
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "MAX_SEQUENCE_ROWS", 100)
    error, data = answer(nutbot, make(), "get_behaviour")
    assert not error and data["players"] == 40  # the other numbers still count everyone
    sample = data["sequences_sample"]
    assert sample["sampled"] is True and sample["players_in_range"] == 40
    assert 0 < sample["sample_size"] < 40 and "random sample" in sample["how_chosen"]
    error, again = answer(nutbot, make(), "get_behaviour")
    assert again == data


def test_the_replay_loops_stop_when_the_budget_is_spent():
    from fastapi import HTTPException

    rows = [{"player": f"p{n}", "name": "x"} for n in range(2000)]
    spent = readbudget.Budget(0, deadline=time.monotonic() - 1)
    with readbudget.use(spent), pytest.raises(HTTPException) as stopped:
        nutbot_tools._sequences(rows, 5)
    assert stopped.value.status_code == 504
    assert nutbot_tools._sequences(rows, 5)["common_pairs"] == []  # no budget: runs as before
