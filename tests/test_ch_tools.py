"""NutBot event reads have the same answers from ClickHouse and SQLite."""

import pytest
from ch_pages import differences
from golden import golden

from avn_analytics import acquisition, counting, game_setup, stability, systems
from avn_analytics.ch.pages import acquisition as ch_acquisition
from avn_analytics.ch.pages import counting as ch_counting
from avn_analytics.ch.pages import game_setup as ch_setup
from avn_analytics.ch.pages import stability as ch_stability
from avn_analytics.ch.pages import systems as ch_systems

START, END = "2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00"


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize("metric", counting.METRICS)
def test_count(ch_games, game, metric):
    storage, gid = ch_games.storage, getattr(ch_games, game)
    event, param = ("LEVEL_ANALYSIS", "SECONDS") if game == "sdk" else ("level_start", "level")
    kwargs = {"metric": metric, "param": param, "group_by": ["country"]}
    expected = golden(lambda: counting.count_events(storage, gid, START, END, {}, event, **kwargs))
    actual = ch_counting.count_events(
        ch_games.clickhouse, storage, gid, START, END, {}, event, **kwargs
    )
    assert not differences(expected, actual)


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize("function", ["economy", "onboarding", "store"])
def test_systems(ch_games, game, function):
    storage, gid = ch_games.storage, getattr(ch_games, game)
    for filters in ({}, {"exclude_environments": ["editor", "development"]}):
        for extra in [(), ("powerups",)] if function == "economy" else [()]:
            expected = golden(
                lambda: getattr(systems, function)(storage, gid, START, END, filters, *extra)
            )
            actual = getattr(ch_systems, function)(
                ch_games.clickhouse, storage, gid, START, END, filters, *extra
            )
            assert not differences(expected, actual)


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize("group", stability.GROUPS)
def test_stability(ch_games, game, group):
    storage, gid = ch_games.storage, getattr(ch_games, game)
    expected = golden(lambda: stability.stability(storage, gid, START, END, {}, group))
    actual = ch_stability.stability(ch_games.clickhouse, storage, gid, START, END, {}, group)
    assert not differences(expected, actual)


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_acquisition(ch_games, game):
    storage, gid = ch_games.storage, getattr(ch_games, game)
    for function in ("acquisition", "ltv"):
        for group in acquisition.GROUPS:
            expected = golden(
                lambda: getattr(acquisition, function)(storage, gid, START, END, {}, group)
            )
            actual = getattr(ch_acquisition, function)(
                ch_games.clickhouse, storage, gid, START, END, {}, group
            )
            assert not differences(expected, actual)


def test_setup(ch_games):
    gid = ch_games.sdk
    expected = golden(lambda: game_setup.setup(ch_games.storage, gid, START, END))
    actual = ch_setup.setup(ch_games.clickhouse, ch_games.storage, gid, START, END)
    for answer in (expected, actual):
        for event in answer["events_sent"]:
            event["parameters"].sort()
            event["states"].sort()
    assert not differences(expected, actual)


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_impact(ch_games, game):
    from avn_analytics import ads
    from avn_analytics.ch.pages import ads as reads

    storage, gid = ch_games.storage, getattr(ch_games, game)
    assert not differences(
        golden(lambda: ads.impact(storage, gid, START, END, {})),
        reads.impact(ch_games.clickhouse, storage, gid, START, END, {}),
    )


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_version_comparison(ch_games, game):
    from avn_analytics import compare
    from avn_analytics.ch.pages import compare as reads

    storage, gid = ch_games.storage, getattr(ch_games, game)
    expected = golden(lambda: compare.versions(storage, gid, START, END, {}, "1.0", "1.1"))
    actual = reads.versions(ch_games.clickhouse, storage, gid, START, END, {}, "1.0", "1.1")
    assert not differences(expected, actual)


def _bot(ch_games, mode):
    from dataclasses import replace

    from avn_analytics.nutbot import NutBot

    bot = NutBot(replace(ch_games.storage.settings, reads=mode), ch_games.storage, None)
    bot.clickhouse = ch_games.clickhouse
    return bot


def _run(game_id):
    from avn_analytics.auth import Principal
    from avn_analytics.nutbot import Run

    return Run(
        token="test",
        game_id=game_id,
        workspace_id=None,
        can_write=False,
        principal=Principal(email="owner@example.com", name="", is_admin=True, source="local"),
        defaults={
            "start": "2026-09-01",
            "end": "2026-09-29",
            "hide_test": False,
            "filters": dict.fromkeys(
                ("environments", "app_versions", "builds", "countries", "platforms"), []
            ),
        },
    )


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize(
    "tool", ["get_behaviour", "compare_segments", "get_event_activity", "compare_cohorts"]
)
def test_tool_analysis(ch_games, game, tool):
    args = {"dimension": "country"} if tool == "compare_segments" else {"event": "session_start"}
    if tool == "compare_cohorts":
        args = {
            "a": {"name": "all"},
            "b": {"name": "again", "conditions": [{"event": "session_start", "min_times": 2}]},
        }
    gid = getattr(ch_games, game)
    expected = golden(
        lambda: getattr(_bot(ch_games, "sqlite"), f"tool_{tool}")(_run(gid), gid, args)
    )
    actual = getattr(_bot(ch_games, "clickhouse"), f"tool_{tool}")(_run(gid), gid, args)
    # SQL sorts ties by event/value, as the catalog and the other ClickHouse pages do.
    if tool == "get_behaviour":
        for answer in (expected, actual):
            for key in (
                "common_pairs",
                "common_triples",
                "loops",
                "dominant_parameters",
                "last_7_days_vs_the_7_before",
            ):
                answer[key].sort(key=str)
            for values in answer["events"].values():
                values.sort(key=str)
    assert not differences(expected, actual)


@pytest.mark.parametrize("kind", ["event_count", "parameter", "level_duration"])
def test_player_groups(ch_games, kind):
    from avn_analytics import player_groups
    from avn_analytics.ch.pages import player_groups as reads
    from avn_analytics.models import PlayerGroupsQuery

    behavior = {
        "kind": kind,
        "split": 3,
        "event": {"event": "session_start"},
        "parameter": "session_number",
        "level": 1,
    }
    query = PlayerGroupsQuery.model_validate(
        {
            "start": START[:10],
            "end": END[:10],
            "behavior": behavior,
            "outcome": {"kind": "event", "event": {"event": "session_end"}, "window_hours": 24},
            "entry_level": None,
        }
    ).model_dump(mode="json")
    gid = ch_games.sdk
    expected = golden(lambda: player_groups.compare(ch_games.storage, gid, START, END, query))
    actual = reads.compare(ch_games.clickhouse, ch_games.storage, gid, START, END, query)
    # As-of clock is read once by each call.
    actual["as_of"] = expected["as_of"]
    assert not differences(expected, actual)


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_find_players_values(ch_games, game, monkeypatch):
    """Money sorts and value columns: the same players and values from both stores, and the
    same cap on how many players a money sort ranks."""
    from avn_analytics import bounded

    event, param = ("LEVEL_ANALYSIS", "STATE") if game == "sdk" else ("level_start", "level")
    metrics = [
        {"event": event, "agg": agg, "of": param}
        for agg in ("value_last", "value_first", "value_common")
    ]
    gid = getattr(ch_games, game)
    asked = [
        *({"sort": sort, "limit": 10} for sort in bounded.VALUE_SORTS),
        {"metrics": metrics, "sort": "metric2"},
        {"metrics": metrics, "sort": "metric0", "order": "asc"},
    ]
    for args in asked:
        answers = [
            golden(lambda: _bot(ch_games, "sqlite")._answer_tool(_run(gid), "find_players", args)),
            _bot(ch_games, "clickhouse")._answer_tool(_run(gid), "find_players", args),
        ]
        assert not answers[0][1] and answers[0] == answers[1], args
    monkeypatch.setattr(bounded, "MAX_VALUE_SORT_PLAYERS", 1)
    text, error = _bot(ch_games, "clickhouse")._answer_tool(
        _run(gid), "find_players", {"sort": "earned"}
    )
    assert not error and '"available": false' in text


def test_questions_from_clickhouse(ch_games, tmp_path):
    """The script's raw-event questions run through ClickHouse tool dispatch, without allowance."""
    import importlib.util
    from collections import defaultdict
    from dataclasses import replace
    from pathlib import Path

    from ch_load import load_game

    from avn_analytics.nutbot import NutBot

    spec = importlib.util.spec_from_file_location(
        "nutbot_questions", Path("scripts/nutbot_questions.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    storage, accounts, settings, gid = module.build(tmp_path, 15000)
    load_game(ch_games.clickhouse, storage, gid)
    events = module.raw_events(storage, gid)
    by_player = defaultdict(list)
    for event in events:
        by_player[module.player_of(event)].append(event)

    def answer(mode):
        bot = NutBot(replace(settings, reads=mode), storage, accounts)
        bot.clickhouse = ch_games.clickhouse
        run = _run(gid)
        run.defaults["start"] = "2026-08-01"
        run.defaults["end"] = "2026-10-01"
        ask = module.Ask(bot, run)
        facts = {"events": events, "by_player": by_player}
        return list(module.questions(ask, facts))

    answers = {"sqlite": golden(lambda: answer("sqlite")), "clickhouse": answer("clickhouse")}
    assert answers["clickhouse"]
    # At this size one heuristic check (question 9) can miss on either store; the script's own
    # run (150 000 events) is the absolute check. Here each answer must match SQLite's.
    assert answers["clickhouse"] == answers["sqlite"]


def test_health(ch_games):
    from datetime import UTC, datetime
    from unittest.mock import patch

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 7, 20, tzinfo=UTC)

    with patch.object(game_setup, "datetime", Frozen):
        expected = golden(lambda: game_setup.data_health(ch_games.storage, ch_games.sdk))
        actual = ch_setup.data_health(ch_games.clickhouse, ch_games.storage, ch_games.sdk)
    assert not differences(expected, actual)


def test_tool_limits_do_not_clamp_clickhouse(ch_games):
    from dataclasses import replace
    from uuid import uuid4

    from avn_analytics import bounded
    from avn_analytics.ch import QueryStopped

    settings = replace(ch_games.storage.settings, freeform_max_days=1)
    args = {"start": "2026-01-01", "end": "2026-11-01"}
    result = bounded.answer(
        settings, "get_behaviour", args, {}, lambda chosen: chosen, clickhouse=object()
    )
    assert result == args

    def stopped(_):
        raise QueryStopped(uuid4(), "memory_limit")

    result = bounded.answer(settings, "count_events", args, {}, stopped, clickhouse=object())
    assert result["available"] is False and "memory_limit" in result["reason"] and result["hint"]


# SQLite tables that hold events or are derived from them (records tables are not listed).
EVENT_TABLES = (
    r"\b(events|sessions|flows|analytics_facts\w*|activity_\w+|event_name_\w+|event_param_stats"
    r"|player_(summary|days|values|day_events)|level_(attempts|attempt_starts|player_parts)"
    r"|retention_(events|packed_sessions|session_facts|part_players|parts))\b"
)


def test_tools_never_open_sqlite_events(ch_games, monkeypatch):
    """Metadata may still be SQLite during migration; event facts and summaries may not be."""
    import re
    from contextlib import contextmanager

    storage, gid = ch_games.storage, ch_games.sdk
    with storage.connect(storage.game_path(gid)) as connection:
        player = connection.execute(
            "SELECT player FROM analytics_facts WHERE player IS NOT NULL LIMIT 1"
        ).fetchone()[0]
    real = storage.connect

    class RecordsOnly:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args, **kwargs):
            assert not re.search(
                EVENT_TABLES,
                sql,
                re.I,
            ), sql
            return self.connection.execute(sql, *args, **kwargs)

        def __getattr__(self, key):
            return getattr(self.connection, key)

    @contextmanager
    def connect(path):
        with real(path) as connection:
            yield RecordsOnly(connection)

    monkeypatch.setattr(storage, "connect", connect)
    bot, run = _bot(ch_games, "clickhouse"), _run(gid)
    bot.accounts = type("Accounts", (), {"games_in": lambda self, *_: []})()
    steps = [{"event": "session_start"}, {"event": "session_end"}]
    asked = {
        "get_context": {},
        "list_events": {},
        "get_overview": {},
        "get_sessions": {},
        "get_retention": {},
        "get_behaviour": {},
        "compare_segments": {"dimension": "country"},
        "get_event_activity": {
            "event": "session_start",
            "param": "session_number",
            "op": "gt",
            "value": "1",
        },
        "find_players": {
            "conditions": [{"event": "session_start", "min_times": 2}],
            "sort": "events",
        },
        "compare_cohorts": {
            "a": {"name": "all"},
            "b": {"name": "again", "conditions": [{"event": "session_start", "min_times": 2}]},
        },
        "compare_player": {"player": player},
        "get_player_events": {"player": player},
        "get_player_levels": {"player": player},
        "get_player_profile": {"player": player},
        "get_player_raw_events": {"player": player},
        "get_level_progress": {},
        "get_level_detail": {"level": 1},
        "get_exits": {},
        "get_level_features": {},
        "get_player_story": {"player": player},
        "get_ad_revenue": {},
        "get_ad_health": {},
        "get_ad_serving": {},
        "get_ad_impact": {},
        "get_stability": {},
        "get_economy": {},
        "get_store": {},
        "get_onboarding": {},
        "get_acquisition": {},
        "get_ltv": {},
        "get_game_setup": {},
        "get_data_health": {},
        "get_analysis_guide": {},
        "count_events": {"event": "session_start"},
        "compare_versions": {"version_a": "1.0", "version_b": "1.1"},
        "get_level_attempts": {"level": 1},
        "get_level_designs": {},
        "get_level_outliers": {},
        "get_who_stays": {},
        "get_churn_risk": {},
        "get_where_it_breaks": {},
        "run_funnel": {"steps": steps},
        "get_journeys": {"steps": steps},
        "list_journey_players": {"steps": steps, "target": {"exit": "session_start"}},
        "compare_player_groups": {
            "behavior": {
                "kind": "event_count",
                "event": {"event": "session_start", "op": "exists"},
                "split": 2,
            },
            "outcome": {"kind": "event", "event": {"event": "session_end", "op": "exists"}},
        },
        "list_saved": {"kind": "funnels"},
        "list_saved_groups": {},
        "explain_conditions": {"conditions": [{"event": "session_start", "min_times": 2}]},
    }
    # Records only, or nothing read at all.
    records = {"get_report"}
    from avn_analytics.mcp_server import READ_ONLY_TOOLS
    from avn_analytics.nutbot import TOOLS, WRITING_TOOLS

    reads = {tool["name"] for tool in TOOLS} - WRITING_TOOLS
    assert set(READ_ONLY_TOOLS) <= reads
    assert reads == set(asked) | records, "list each read tool here"
    segmented = {tool["name"] for tool in TOOLS if "segment" in tool["inputSchema"]["properties"]}
    segment = {
        "event_param": {"event": "session_start", "param": "session_number", "values": ["1"]}
    }
    for name, args in asked.items():
        text, error = bot._answer_tool(run, name, args)
        assert not error, (name, text)
        if name in segmented:
            text, error = bot._answer_tool(run, name, {**args, "segment": segment})
            assert not error, (name, "segment", text)


def test_mcp_uses_clickhouse_reader(ch_games):
    import json

    from ch_pages import both_apps
    from test_mcp import call, make_key

    with both_apps(ch_games) as (_, reads):
        key = make_key(reads, game_ids=[ch_games.sdk])
        error, text = call(
            reads,
            key["secret"],
            "count_events",
            game_id=ch_games.sdk,
            event="session_start",
            start="2026-09-01",
            end="2026-09-29",
        )
        assert not error, text
        answer = json.loads(text)
        expected = ch_counting.count_events(
            ch_games.clickhouse,
            ch_games.storage,
            ch_games.sdk,
            "2026-09-01T00:00:00.000000+00:00",
            "2026-09-30T00:00:00.000000+00:00",
            {"exclude_environments": ["editor", "development"]},
            "session_start",
        )
        assert answer == expected
