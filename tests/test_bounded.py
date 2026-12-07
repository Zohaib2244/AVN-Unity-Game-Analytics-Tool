"""Tier 3 questions (bounded.py): capped ranges, honest "can't answer" results, stated samples."""

import json

import pytest
from fastapi.testclient import TestClient
from test_backend import event, send
from test_nutbot import bot, call, tools  # noqa: F401  (fixtures)

from avn_analytics import bounded, nutbot_tools, usage
from avn_analytics.api import create_app
from avn_analytics.ch.pages import players_list as player_reads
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
    listing = player_reads.players(
        nutbot.storage.clickhouse,
        nutbot.storage,
        game["id"],
        "2026-10-01T00:00:00Z",
        "2026-10-06T00:00:00Z",
        limit=100,
    )
    return [row["player"] for row in listing["players"]]


# ---- the range


def test_a_range_within_the_limit_is_untouched(tools):  # noqa: F811
    _, _, nutbot, make = tools
    error, data = answer(
        nutbot, make(), "run_funnel", **FUNNEL, start="2026-07-08", end="2026-10-05"
    )
    assert not error and "range_cut" not in data
    error, data = answer(nutbot, make(), "run_funnel", **FUNNEL)
    assert not error and "range_cut" not in data


# ---- when it can't finish


def test_every_tool_of_the_tier_exists_and_says_so_in_its_description():
    by_name = {tool["name"]: tool for tool in TOOLS}
    assert (bounded.ALWAYS | bounded.WHEN.keys()) <= by_name.keys()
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
    for sort in (*bounded.VALUE_SORTS, "level", "country"):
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
    expected = nutbot.storage.clickhouse.read(
        "SELECT count() FROM (SELECT DISTINCT player FROM events "
        "WHERE CRC32(player) < {below:UInt64})",
        {"below": below},
    ).first_row[0]
    assert cohort["players"] == 40 and cohort["sampled"] is True
    assert cohort["sample_size"] == expected and 0 < expected <= 20
    assert cohort["players_in_range"] == 40
    assert "random sample of about 1 in 4 players" in cohort["how_chosen"]
    assert "not the most active" in cohort["how_chosen"]  # says what it is not
    error, again = answer(nutbot, make(), "compare_cohorts", a={"name": "a"}, b={"name": "b"})
    assert again == first  # the same data gives the same sample


def test_compare_player_keeps_the_asked_players_own_row(crowd, monkeypatch):
    _, game, nutbot, make = crowd
    monkeypatch.setattr(nutbot_tools, "SAMPLE_PLAYERS", 10)
    error, data = answer(nutbot, make(), "compare_player", player="a")
    assert not error and data["sampled"] is True
    assert data["them"]["events"] == 8 and data["them"]["last_seen"]  # not lost to the sample
    assert 0 <= data["all_active_players"]["events"]["percentile"] <= 100
