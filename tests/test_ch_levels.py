"""ch/levels.py: level moments, attempt blocks and the ATTEMPT_ID answers, as SQLite gives them.

- Every event's level moment is compared with stories.Labeler.level_info under the game's
  dictionary (and under a crafted dictionary with version rules, missing numbers and
  case-insensitive parameter names).
- The attempt blocks are compared with level_rows._blocks fed each player's facts per UTC hour, as
  the kept Levels rows are built (only their size limits are left out; no test block reaches them).
- attempts / designs are compared with level_attempts over ranges, filters and result filters.
"""

import json
from collections import defaultdict
from datetime import timedelta

import pytest
from ch_load import load_game
from golden import golden
from parity import FILTERS
from synthetic import ANCHOR

from avn_analytics import journeys, level_attempts, level_rows, stories
from avn_analytics.ch import filters, levels
from avn_analytics.models import Batch, GameCreate, timestamp


def _crafted_events():
    """Level events of every shape level_info knows (names, verb keys, values, mappings)."""
    counter = iter(range(1, 10_000))

    def event(name, minutes, params, *, device="lv-1", version="3.0", session="lv-s1", **extra):
        return {
            "event_id": f"00000000-0000-4000-8000-{next(counter):012d}",
            "device_id": device,
            "session_id": session,
            "app_version": version,
            "build": extra.pop("build", "300"),
            "platform": "android",
            "environment": "production",
            "name": name,
            "params": params,
            "client_ts": timestamp(ANCHOR - timedelta(minutes=minutes)),
            **extra,
        }

    return [
        event("LevelComplete", 300, {"level": 3}),
        event("level_end", 299, {"status": "Won", "LEVEL_NUMBER": "4"}),
        event("level_end", 298, {"Status": "lose", "level_num": 4.0}),
        event("level_end", 297, {"state": "begin", "number": "5.5"}),
        event("bonus", 296, {"started": 7}),
        event("bonus", 295, {"level_started": 8, "level": "x"}),
        event("PlayLevel", 294, {"retry": " 6 ", "seq": 2}),
        event("PlayLevel", 293, {"action": "Restart", "LEVEL": "inf"}),
        event("puzzle", 292, {"STEP": "go", "Lvl": "9"}),
        event("level_up", 292, {"start": 1e20, "level": "2"}),
        event("puzzle", 291, {"step": "done", "lvl": 10}, version="3.1"),
        event("puzzle", 290, {"step": "go", "level": 11}, version="3.1"),
        event("puzzle", 289, {"STEP": "end", "level": 12}, version="3.1"),
        event("puzzle", 288, {"STEP": "quit", "level": 13}),
        event("puzzle", 287, {"STEP": "go", "level": 14}, version="2.9"),
        # envelope and hour changes split blocks; an unrelated event in between
        event("level_start", 200, {"level": 1}, device="lv-2"),
        event("tap", 199, {"x": 1}, device="lv-2"),
        event("tap", 198, {"x": 2}, device="lv-2", session="lv-s2"),
        event("tap", 120, {"x": 3}, device="lv-2", session="lv-s2"),
        event("level_start", 119, {"level": 2}, device="lv-2", session="lv-s2", build="301"),
    ]


def _crafted_attempts():
    """Tries at levels 4 and 5 with every result, choices, attempt ads, moves, banner money, flags
    and designs sent as text and as numbers (the synthetic SDK game sends few of these)."""
    counter = iter(range(1, 10_000))
    events = []

    def event(player, name, minutes, params):
        events.append(
            {
                "event_id": f"00000000-0000-4000-a000-{next(counter):012d}",
                "device_id": f"at-{player}",
                "session_id": f"at-s{player}",
                "app_version": "3.0",
                "build": "300",
                "platform": "android",
                "environment": "production",
                "name": name,
                "params": params,
                "client_ts": timestamp(ANCHOR - timedelta(minutes=minutes)),
            }
        )

    results = ["Completed", "Failed", "Left", "Open", "Completed", "Failed+Completed"]
    reasons = ["Quit", 3, "Menu", "quit"]
    actions = ["Next", "Retry", "Home", "", "Next", "Retry"]
    for index in range(36):
        player = index % 9
        level = 4 + (index // 6) % 2
        attempt = f"att-{index:03d}"
        minutes = 3000 - index * 40
        design = [f"design-{index % 3}", 17, "design-0", None][index % 4]
        started = {
            "STATE": "Started",
            "ATTEMPT_ID": attempt,
            "LEVEL_NUMBER": level if index % 5 else str(level),
            "ATTEMPT": 1 + index // 9,
            "SOURCE": ["Next", "Map", 2][index % 3],
            "MOVES_START": 30 + index,
            "IS_BOSS_LEVEL": ["True", "true", 1, "0", 1.0][index % 5],
            "IS_HARD_LEVEL": ["1", 0, "TRUE"][index % 3],
        }
        if design is not None:
            started["LEVEL_ID"] = design
        event(player, "LEVEL_ANALYSIS", minutes, started)
        result = results[index % len(results)]
        ended = {
            "ATTEMPT_ID": attempt,
            "SECONDS": 20.25 + index * 3.5,
            "MOVES_LEFT": index % 7,
            "REVIVES": index % 3,
            "POWERUPS_USED": index % 4,
            "ADS_SHOWN": index % 2,
            "BANNER_IMPRESSIONS": index,
            "BANNER_REVENUE": 0.000137 * (index + 1),
        }
        if result == "Failed+Completed":
            event(player, "LEVEL_ANALYSIS", minutes - 5, {**ended, "STATE": "Failed"})
            event(
                player,
                "LEVEL_ANALYSIS",
                minutes - 9,
                {**ended, "STATE": "Completed", "SECONDS": 99.95},
            )
        elif result == "Left":
            event(
                player,
                "LEVEL_ANALYSIS",
                minutes - 4,
                {
                    "STATE": "Left",
                    "ATTEMPT_ID": attempt,
                    "REASON": reasons[(index // 6) % 4],
                    "RECOVERED": index % 5,
                },
            )
            if index % 12 == 2:  # a second Left: the larger value is kept (numbers < text)
                event(
                    player,
                    "LEVEL_ANALYSIS",
                    minutes - 6,
                    {"STATE": "Left", "ATTEMPT_ID": attempt, "REASON": "Menu", "RECOVERED": "no"},
                )
        elif result != "Open":
            event(player, "LEVEL_ANALYSIS", minutes - 5, {**ended, "STATE": result})
        if result != "Open":
            event(
                player,
                "LEVEL_ANALYSIS",
                minutes - 10,
                {"STATE": "Choice", "ATTEMPT_ID": attempt, "ACTION": actions[index % 6]},
            )
            if index % 4 == 0:
                event(
                    player,
                    "LEVEL_ANALYSIS",
                    minutes - 12,
                    {"STATE": "Choice", "ATTEMPT_ID": attempt, "ACTION": "Shop"},
                )
        for ad in range(index % 3):
            event(player, "AD_ANALYSIS", minutes - 2 - ad, {"STATE": "Show", "ATTEMPT_ID": attempt})
        if index % 6 == 0:  # the same try started again (a resumed level) counts once
            event(player, "LEVEL_ANALYSIS", minutes - 1, started)
    return events


class _Labeler(stories.Labeler):
    """level_info with DIFFERENCES.md "Level numbers past 2^63" applied."""

    def level_info(self, name, params, app_version=None):
        found = super().level_info(name, params, app_version)
        return None if found and abs(found[1]) >= 9.2e18 else found


# Version 3.1 has rules of its own; other versions use the shared ones. A non-level rule comes
# first; a level rule without a number falls through to the other ways of telling.
CRAFTED_DICTIONARY = {
    "puzzle": {
        "canonical": [
            {"action": "tutorial_done", "param": "step", "op": "exists"},
            {
                "action": "level_started",
                "param": "step",
                "op": "eq",
                "value": "GO",
                "number_param": "lvl",
            },
            {"action": "level_completed", "param": "step", "op": "contains", "value": "en"},
            {
                "action": "level_completed",
                "param": "step",
                "op": "eq",
                "value": "done",
                "app_version": "3.1",
                "number_param": "LVL",
            },
            {
                "action": "level_failed",
                "param": "step",
                "op": "ne",
                "value": "x",
                "app_version": "3.1",
            },
        ]
    },
    "bonus": {"canonical": [{"action": "level_restarted", "param": "level", "op": "exists"}]},
}


@pytest.fixture(scope="module")
def games(ch_games):
    storage = ch_games.storage
    crafted = storage.register_game(
        GameCreate(name="Levels", bundle_id="com.avn.chlevels", platform="android")
    )["id"]
    for events in (_crafted_events(), _crafted_attempts()):
        storage.ingest(crafted, Batch.model_validate({"events": events}), country="US")
    load_game(ch_games.clickhouse, storage, crafted)
    return {"parity": ch_games.parity, "sdk": ch_games.sdk, "crafted": crafted}


def _definitions(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return level_rows._dictionary(connection)


def _facts(storage, game_id, sql="SELECT * FROM analytics_facts"):
    with storage.connect(storage.game_path(game_id)) as connection:
        return [dict(row) for row in connection.execute(sql)]


def _dictionaries(game, storage, game_id):
    own = golden(lambda: _definitions(storage, game_id))
    if game == "crafted":
        return {"own": own, "crafted": CRAFTED_DICTIONARY}
    return {"own": own, "crafted": {**own, **CRAFTED_DICTIONARY}}


def _sqlite_moments(storage, game_id, definitions):
    labeler = _Labeler(definitions)
    expected = {}
    for row in _facts(storage, game_id):
        params = json.loads(row["params"]) if row["params"] else {}
        expected[row["event_id"]] = labeler.level_info(row["name"], params, row["app_version"])
    return expected


@pytest.mark.parametrize("dictionary", ["own", "crafted"])
@pytest.mark.parametrize("game", ["parity", "sdk", "crafted"])
def test_level_moments_match_level_info(ch_games, games, game, dictionary):
    storage = ch_games.storage
    definitions = _dictionaries(game, storage, games[game])[dictionary]
    expected = golden(lambda: _sqlite_moments(storage, games[game], definitions))
    actual = levels.moments(ch_games.clickhouse, games[game], definitions)
    assert set(actual) == set(expected)
    assert any(expected.values())
    assert {key: actual[key] for key in expected} == expected


def test_crafted_moments_cover_every_way(ch_games, games):
    found = levels.moments(ch_games.clickhouse, games["crafted"], CRAFTED_DICTIONARY)
    moments = {moment for moment in found.values() if moment}
    assert {verb for verb, _ in moments} == {"started", "completed", "failed", "restarted"}


def _sqlite_blocks(storage, game_id, definitions):
    """level_rows._blocks over each player's facts per UTC hour, in replay order."""
    rows = _facts(
        storage,
        game_id,
        f"""SELECT id, -id AS source_order, player, client_us, server_us, event_id, name, params,
                   json_extract(params, '$.seq') AS seq, {", ".join(level_rows.ENVELOPE)}
            FROM analytics_facts WHERE player IS NOT NULL
            ORDER BY player, client_us, event_id, -id""",
    )
    streams = defaultdict(list)
    for row in rows:
        streams[(row["player"], row["client_us"] // levels.HOUR_US)].append(row)
    reader = journeys._Reader(_Labeler(definitions))
    found = set()
    for (player, _), stream in streams.items():
        for anchor, envelope, events, decoded, _ in level_rows._blocks(stream, reader):
            assert len(events) < level_rows.MAX_BLOCK_EVENTS
            started = sorted(
                {
                    moment[1]
                    for _, _, moment, _, _ in decoded
                    if moment and moment[0] in ("started", "restarted")
                }
            )
            # A legacy envelope number (app_version 7) is stored as its text in ClickHouse
            # (DIFFERENCES.md, "Envelope values that were numbers").
            envelope = tuple(
                value if value is None or isinstance(value, str) else json.dumps(value)
                for value in envelope
            )
            found.add((player, anchor["event_id"], envelope, len(events), tuple(started)))
    return found


@pytest.mark.parametrize("dictionary", ["own", "crafted"])
@pytest.mark.parametrize("game", ["parity", "sdk", "crafted"])
def test_attempt_blocks_match_level_rows(ch_games, games, game, dictionary):
    storage = ch_games.storage
    definitions = _dictionaries(game, storage, games[game])[dictionary]
    expected = golden(lambda: _sqlite_blocks(storage, games[game], definitions))
    b = filters.Binder()
    verbs = levels.name_verbs(levels.event_names(ch_games.clickhouse, games[game]))
    sql = levels.blocks_sql(b, games[game], definitions, verbs)
    actual = {
        (player, anchor, envelope, events, tuple(started))
        for player, _, _, _, _, anchor, _, envelope, events, started in ch_games.clickhouse.read(
            sql, b.values
        ).result_rows
    }
    assert len(expected) > (5 if game == "crafted" else 100)
    assert any(started for *_, started in expected)
    assert actual == expected


WINDOWS = {
    "month": (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))),
    "week": (timestamp(ANCHOR - timedelta(days=9)), timestamp(ANCHOR - timedelta(days=2))),
    # cuts through the crafted tries: results after the end still count, earlier ones don't
    "cut": (
        timestamp(ANCHOR - timedelta(minutes=2500)),
        timestamp(ANCHOR - timedelta(minutes=1000)),
    ),
}
LEVEL_FILTERS = ("none", "hide_test", "country")
LEVELS = {"sdk": (1, 2, 5, 999), "crafted": (4, 5, 6)}


def _attempt_cases():
    for game, numbers in LEVELS.items():
        for window in WINDOWS:
            if (game, window) in (("sdk", "cut"), ("crafted", "week")):
                continue
            for label in LEVEL_FILTERS:
                for level in numbers:
                    for result in (None, "completed", "Left", "Open"):
                        if result and level != numbers[1]:
                            continue
                        yield game, window, label, level, result


ATTEMPT_CASES = list(_attempt_cases())


@pytest.mark.parametrize(("game", "window", "label", "level", "result"), ATTEMPT_CASES)
def test_attempts_match(ch_games, games, game, window, label, level, result):
    start, end = WINDOWS[window]
    chosen = FILTERS[label]
    expected = golden(
        lambda: level_attempts.attempts(
            ch_games.storage, games[game], start, end, chosen, level, limit=50, result=result
        )
    )
    actual = levels.attempts(
        ch_games.clickhouse, games[game], start, end, chosen, level, 50, result
    )
    if level != 999 and level != 6:
        assert expected["available"], expected
    if expected.get("level_ids"):
        # SQLite leaves designs used equally often in no set order (DIFFERENCES.md)
        expected["level_ids"] = _by_use(expected["level_ids"])
        actual["level_ids"] = _by_use(actual["level_ids"])
    assert actual == expected


def _by_use(designs):
    return sorted(designs, key=lambda item: (-item["attempts"], json.dumps(item["level_id"])))


def test_crafted_attempts_cover_every_value(ch_games, games):
    start, end = WINDOWS["month"]
    found = [
        levels.attempts(ch_games.clickhouse, games["crafted"], start, end, {}, level, 50)
        for level in (4, 5)
    ]
    summary = found[0]["summary"]
    assert all(summary["results"][name]["attempts"] for name in level_attempts.RESULTS)
    assert summary["next_action"] and summary["average_ads_per_attempt"]
    assert summary["banner_revenue"] and summary["median_moves_left_completed"] is not None
    rows = [row for answer in found for row in answer["attempts"]]
    assert {type(row.get("left_reason")) for row in rows} >= {int, str}
    assert {type(row.get("came_from")) for row in rows} >= {int, str}
    assert {type(item["level_id"]) for item in found[0]["level_ids"]} >= {int, str}


DESIGN_CASES = [
    (game, window, label)
    for game, window, *_ in ATTEMPT_CASES
    for label in LEVEL_FILTERS
    if game == "sdk" or window != "week"
]


@pytest.mark.parametrize("sort", level_attempts.DESIGN_SORTS)
@pytest.mark.parametrize("min_attempts", [1, 30])
@pytest.mark.parametrize(("game", "window", "label"), sorted(set(DESIGN_CASES)))
def test_designs_match(ch_games, games, game, window, label, sort, min_attempts):
    start, end = WINDOWS[window]
    chosen = FILTERS[label]
    expected = golden(
        lambda: level_attempts.designs(
            ch_games.storage, games[game], start, end, chosen, sort, min_attempts, 40
        )
    )
    actual = levels.designs(
        ch_games.clickhouse, games[game], start, end, chosen, sort, min_attempts, 40
    )
    assert expected["available"], expected
    assert actual == expected


def test_games_without_attempts_say_so(ch_games, games):
    start, end = WINDOWS["month"]
    game = games["parity"]
    expected = golden(lambda: level_attempts.attempts(ch_games.storage, game, start, end, {}, 1))
    assert not expected["available"]
    assert levels.attempts(ch_games.clickhouse, game, start, end, {}, 1) == expected
    expected = golden(lambda: level_attempts.designs(ch_games.storage, game, start, end, {}))
    assert levels.designs(ch_games.clickhouse, game, start, end, {}) == expected
