"""The level summary and its live tail give the original page and tool answers."""

import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from parity import HIDE_TEST, make_storage
from summary_parity import assert_summary_parity
from synthetic import ANCHOR, DICTIONARY, generate
from synthetic_sdk import generate as generate_sdk

from avn_analytics import cleanup, journeys, level_rows
from avn_analytics.models import Batch, EventDefinition, GameCreate, timestamp
from avn_analytics.nutbot import NutBot, Run
from avn_analytics.nutbot_base import ToolError

LEVEL_TOOLS = (
    "get_level_progress",
    "get_level_detail",
    "get_exits",
    "get_level_features",
    "get_level_attempts",
    "get_level_designs",
    "get_level_outliers",
    "get_where_it_breaks",
)


def _game(storage):
    return storage.register_game(
        GameCreate(name="Levels", bundle_id="com.avn.levels", platform="android")
    )["id"]


PAGE_READS = (
    # (days, offset in minutes, filters, scope)
    (23, 0, HIDE_TEST, "all"),
    (7, 330, {"platforms": ["android"], "exclude_app_versions": ["1.5"]}, "all"),
    (14, -420, {"exclude_returners": [True], **HIDE_TEST}, "first_session"),
    (18, 0, {"segments": [{"event": "first_open"}]}, "all"),
    (9, 60, {"countries": ["US"], **HIDE_TEST}, "first_session"),
    (40, 0, {}, "all"),
    (12, 0, {"environments": ["it's staging"]}, "all"),
)
DETAIL_LEVELS = (1, 2, 4)
TOOL_ARGS = (
    {"level": 1, "min_attempts": 1},
    {
        "level": 3,
        "min_attempts": 1,
        "start": (ANCHOR - timedelta(days=9)).date().isoformat(),
        "filters": {"platforms": ["android"]},
    },
)


def _answers(storage, game_id, sdk):
    answers = {}
    for days, offset, filters, scope in PAGE_READS:
        end = ANCHOR - timedelta(minutes=offset)
        span = (timestamp(end - timedelta(days=days)), timestamp(end))
        key = ("page", days, offset)
        answers[key] = journeys.level_progress(storage, game_id, *span, filters, scope)
        answers[(*key, "features")] = journeys.level_features(
            storage, game_id, *span, filters, scope
        )
        for level in DETAIL_LEVELS:
            # Every group of the level, as each player list reads it (the scan is not cached).
            scan = journeys._level_scan(storage, game_id, *span, filters, scope, level=level)
            groups = scan["transitions"].get(level, {}).get("groups") or {}
            # A level nobody started: no entry, or every group empty (level_players reads both
            # as empty groups).
            answers[(*key, level)] = {group: rows for group, rows in groups.items() if rows}
        for group in ("left", "came_back_later", "returning"):
            answers[(*key, group)] = journeys.level_players(
                storage, game_id, *span, filters, 1, group, scope=scope
            )
    bot = NutBot(storage.settings, storage, None)
    run = Run(
        "",
        None,
        game_id,
        None,
        False,
        bot._defaults(
            {
                "range": {
                    "from": (ANCHOR - timedelta(days=24)).date().isoformat(),
                    "to": (ANCHOR - timedelta(days=1)).date().isoformat(),
                }
            }
        ),
    )
    for index, args in enumerate(TOOL_ARGS):
        for name in LEVEL_TOOLS:
            tool = getattr(bot, f"tool_{name}")
            chosen = args
            if sdk and name in LEVEL_TOOLS[4:]:
                chosen = {**args, "segment": {"event_param": {"event": "LEVEL_ANALYSIS"}}}
            try:
                answers[(name, index)] = tool(run, game_id, chosen)
            except ToolError as error:
                answers[(name, index)] = str(error)
    return answers


def _late(storage, game_id, sdk):
    """Late facts: before a player's first level event, inside a kept block, and a new player."""
    level_name = "LEVEL_ANALYSIS" if sdk else "LEVEL_EVENT"
    columns = """client_ts, user_id, device_id, session_id, country, platform,
                 app_version, build, environment, params"""
    with storage.connect(storage.game_path(game_id)) as connection:
        first = connection.execute(
            f"""SELECT {columns} FROM analytics_facts WHERE name=? AND player IS NOT NULL
                ORDER BY client_us LIMIT 1""",
            (level_name,),
        ).fetchone()
        # A level start between two kept events of one session, days before the newest fact.
        middle = connection.execute(
            f"""SELECT {columns} FROM analytics_facts WHERE name=? AND player IS NOT NULL
                AND client_us < (SELECT max(client_us) FROM analytics_facts) - 5 * 86400000000
                ORDER BY client_us DESC LIMIT 1""",
            (level_name,),
        ).fetchone()
    events, countries = [], []
    for old, change, shift, player in (
        (first, {"STATE": "Failed"} if sdk else {"ACTION": "Lose"}, 0, None),
        (middle, {"STATE": "Started"} if sdk else {"ACTION": "Begin"}, 0.25, None),
        (middle, {"STATE": "Started"} if sdk else {"ACTION": "Begin"}, 1, "late-new-player"),
    ):
        event = dict(old)
        countries.append(event.pop("country"))
        params = json.loads(event.pop("params"))
        if shift:
            moment = datetime.fromisoformat(event["client_ts"].replace("Z", "+00:00"))
            event["client_ts"] = timestamp(moment + timedelta(seconds=shift))
        if player:
            event.update(user_id=player, device_id=player, session_id=player)
        events.append(
            {**event, "name": level_name, "event_id": str(uuid4()), "params": {**params, **change}}
        )
    for country, event in zip(countries, events, strict=True):
        storage.ingest(game_id, Batch.model_validate({"events": [event]}), country=country)


def test_count_reads_splice_late_facts_and_probe_earlier_starts(tmp_path, monkeypatch):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, level_rollup=False
    )
    game_id = _game(kept)
    start, end = timestamp(ANCHOR), timestamp(ANCHOR + timedelta(minutes=1))
    filters = {"environments": ["production"], "app_versions": ["2"], "countries": ["US"]}
    reads = (
        (filters, "all"),
        (filters, "first_session"),
        ({**filters, "exclude_returners": [True]}, "all"),
    )

    def ingest(version, player, entries):
        kept.ingest(
            game_id,
            Batch.model_validate(
                {
                    "context": {
                        "device_id": player,
                        "session_id": f"{player}-{version}",
                        "app_version": version,
                        "build": version,
                        "platform": "android",
                        "environment": "production",
                    },
                    "events": [
                        {
                            "event_id": str(UUID(int=key)),
                            "client_ts": timestamp(ANCHOR + timedelta(seconds=seconds)),
                            "name": name,
                            "params": params,
                        }
                        for key, seconds, name, params in entries
                    ],
                }
            ),
            country="US",
        )

    def level(key, seconds, state, number):
        return key, seconds, "LEVEL_ANALYSIS", {"STATE": state, "LEVEL_NUMBER": number}

    ingest("1", "player", [level(1, -120, "Started", 2)])
    ingest("1", "outside-cohort", [level(2, -60, "Started", 3)])
    ingest(
        "2",
        "player",
        [
            level(10, 10, "Started", 1),
            (12, 15, "POWERUP_HINT", {"LEVEL_NUMBER": 1}),
            (15, 20, "POWERUP_ANALYSIS", {"STATE": "Used", "POWERUP": "Hint", "LEVEL_NUMBER": 1}),
            level(40, 30, "Completed", 1),
            level(50, 40, "Started", 4),
        ],
    )
    ingest("3", "player", [level(60, 50, "Completed", 4)])

    def answers(storage):
        return [
            page(storage, game_id, start, end, arguments, scope)
            for arguments, scope in reads
            for page in (journeys.level_progress, journeys.level_features)
        ]

    def kept_answers():
        with kept.connect(kept.game_path(game_id)) as connection:
            through = level_rows.SUMMARY.current(connection)
        if not through:
            return answers(kept)

        def replay(*args, **kwargs):
            pytest.fail("Levels counts must only read newer facts and intersecting kept blocks")

        with monkeypatch.context() as patch:
            patch.setattr(journeys, "player_rows", replay)
            return answers(kept)

    def ingest_more():
        # The late start shares a timestamp with the kept completion but sorts before it.
        ingest("2", "player", [level(20, 30, "Started", 1)])
        levels = journeys.level_progress(plain, game_id, start, end, filters)["levels"]
        assert levels[0]["median_seconds"] == 0
        assert levels[0]["transition"]["available"]  # level 2 was only started before the window
        assert levels[1]["completed"] == 1  # found the finish in the unselected version
        assert levels[1]["observed_completed"] == 0

    assert_summary_parity(
        kept,
        game_id,
        level_rows.SUMMARY,
        kept_answer=kept_answers,
        live_answer=lambda: answers(plain),
        ingest_more=ingest_more,
        delete_facts=lambda: cleanup.delete(kept, game_id, ["1"]),
        partial_rows=3,
        chunk_rows=2,
    )
    levels = journeys.level_progress(kept, game_id, start, end, filters)["levels"]
    assert not levels[0]["transition"]["available"]


@pytest.mark.parametrize("sdk", (False, True))
def test_summary_parity_for_level_pages_and_tools(tmp_path, sdk):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, level_rollup=False
    )
    game_id = _game(kept)
    generator = generate_sdk if sdk else generate
    for country, batch in generator(900, seed=6, days=22, batch_size=100):
        kept.ingest(game_id, Batch.model_validate(batch), country=country)
    with kept.connect(kept.game_path(game_id)) as connection:
        if not sdk:
            for name, definition in DICTIONARY.items():
                kept.write_definition(connection, name, EventDefinition.model_validate(definition))
        version = connection.execute(
            "SELECT app_version FROM analytics_facts WHERE app_version IS NOT NULL LIMIT 1"
        ).fetchone()[0]
    assert_summary_parity(
        kept,
        game_id,
        level_rows.SUMMARY,
        kept_answer=lambda: _answers(kept, game_id, sdk),
        live_answer=lambda: _answers(plain, game_id, sdk),
        ingest_more=lambda: _late(kept, game_id, sdk),
        delete_facts=lambda: cleanup.delete(kept, game_id, [version]),
        partial_rows=375,
        chunk_rows=101,
    )
    # The answers compared above are not empty, and came from the kept rows.
    answers = _answers(kept, game_id, sdk)
    assert answers[("page", 23, 0)]["levels"]
    assert all(answers[("page", 23, 0, level)] for level in DETAIL_LEVELS)
    assert not any(isinstance(answers[(name, 0)], str) for name in LEVEL_TOOLS[:4])
    span = (timestamp(ANCHOR - timedelta(days=23)), timestamp(ANCHOR))
    definitions = journeys._definitions(kept, game_id)
    kept_scan = level_rows.dashboard(
        kept, game_id, *span, HIDE_TEST, "all", definitions, level=None
    )
    assert kept_scan is not None
    with kept.connect(kept.game_path(game_id)) as connection:
        parts = connection.execute("SELECT count(*) FROM level_player_parts").fetchone()[0]
    assert parts > 0
    # Event setup and environment corrections are applied to already-kept rows.
    with kept.connect(kept.game_path(game_id)) as connection:
        through = level_rows.SUMMARY.current(connection)
        kept.write_definition(
            connection,
            "LEVEL_ANALYSIS" if sdk else "MM_ANALYSIS",
            EventDefinition.model_validate(
                {
                    "canonical": [
                        {
                            "action": "level_started",
                            "op": "exists",
                            "param": "LEVEL_NUMBER",
                            "number_param": "LEVEL_NUMBER",
                        }
                    ],
                }
            ),
        )
        # Earlier fixes win; version- and build-specific ones, and a quote in a name.
        reported, newest_version, build = connection.execute(
            """SELECT environment, app_version, build FROM analytics_facts
               WHERE name IN ('LEVEL_ANALYSIS', 'LEVEL_EVENT') AND environment IS NOT NULL
                 AND app_version IS NOT NULL AND build IS NOT NULL AND client_ts >= ?
               GROUP BY 1, 2, 3 ORDER BY count(DISTINCT player) DESC LIMIT 1""",
            (timestamp(ANCHOR - timedelta(days=12)),),
        ).fetchone()
        for source, target, fixed_version, fixed_build in (
            (reported, "it's staging", newest_version, None),
            (reported, "debug", None, build),
            (reported, "test", None, None),
        ):
            connection.execute(
                """INSERT INTO environment_fixes
                   (from_environment, to_environment, app_version, build, note, created_at)
                   VALUES (?, ?, ?, ?, '', ?)""",
                (source, target, fixed_version, fixed_build, timestamp()),
            )
        assert level_rows.SUMMARY.current(connection) == through
    decoded_as = level_rows.fingerprint(kept.get_dictionary(game_id))
    with kept.connect(kept.game_path(game_id)) as connection:
        assert level_rows._stale(connection, "level_attempts", decoded_as)
    # Until the worker re-interprets the kept blocks, reads interpret the original parameters.
    expected = _answers(plain, game_id, sdk)
    assert expected[("page", 12, 0, 1)]  # the renamed environment has players
    assert _answers(kept, game_id, sdk) == expected
    with kept.connect(kept.game_path(game_id)) as connection:
        connection.isolation_level = None
        # One player's blocks at a time: a part-way state reads the original parameters too.
        connection.execute("BEGIN IMMEDIATE")
        assert level_rows.redecode_step(connection, limit=3)
        connection.commit()
    assert _answers(kept, game_id, sdk) == expected
    with kept.connect(kept.game_path(game_id)) as connection:
        connection.isolation_level = None
        assert level_rows.catch_up(connection)
        assert not level_rows.catch_up(connection)
        decoded_as = level_rows.fingerprint(kept.get_dictionary(game_id))
        assert not level_rows._stale(connection, "level_attempts", decoded_as)
        assert not level_rows._stale(connection, "level_player_parts", decoded_as)
    assert _answers(kept, game_id, sdk) == expected


def test_kept_levels_bypass_the_history_cap(tmp_path, monkeypatch):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = _game(storage)
    for country, batch in generate_sdk(200, seed=3, days=1, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)
    start, end = timestamp(ANCHOR - timedelta(days=5)), timestamp(ANCHOR + timedelta(days=1))
    expected = journeys.level_progress(storage, game_id, start, end)
    assert expected["levels"]
    with storage.connect(storage.game_path(game_id)) as connection:
        assert level_rows.SUMMARY.refresh(connection)
    monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", 1)
    assert journeys.level_progress(storage, game_id, start, end) == expected
