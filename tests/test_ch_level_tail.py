"""The website's Levels chart and Occurrence & drop tab group the rarely reached levels of a very
long game into ranges (avn_analytics/level_tail.py, `group_tail`); every other read does not.

What is pinned:

- the plan: a game of at most ROWS_MAX levels is never grouped, a longer one gets at most ROWS_MAX
  rows whatever its length, the well-reached levels keep their own rows;
- a range is one level spanning its first..last level. The proof is an oracle: the same events
  played in a "squeezed" game, where every range's levels are one level number, answered per level
  by the code that existed before (the ungrouped read), must give the grouped answer's rows;
  also under a scope, the returners filter and a version filter;
- a range counts distinct players, not the sum of its levels' players, and its edges are right;
- a small game's grouped read is its ungrouped read, and the tools never group;
- a game of 30,000 levels answers in at most ROWS_MAX rows and a fraction of the bytes.
"""

import json
import random
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from stores import module_clickhouse
from synthetic import ANCHOR
from synthetic_long_tail import events as long_tail_events
from synthetic_long_tail import insert_events
from test_ch_pages_wave_a import MONTH

from avn_analytics import level_tail
from avn_analytics.api import create_app
from avn_analytics.ch.pages import levels
from avn_analytics.level_tail import PlanCache, Tail, plan
from avn_analytics.models import GameCreate, timestamp
from avn_analytics.storage import Storage

AUTH = {"Authorization": "Bearer " + "x" * 40}
WINDOW = (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR))
TAIL = Tail(cut=20, width=10)


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- the plan (pure) --------------------------------------------------------------------------


def _players(levels_, per_level):
    return {level: per_level(level) for level in levels_}


def test_a_game_of_at_most_rows_max_levels_is_never_grouped():
    assert plan({}, 30) is None
    assert plan(_players(range(1, level_tail.ROWS_MAX + 1), lambda _: 1), 30) is None
    assert plan(_players(range(1, level_tail.ROWS_MAX + 1), lambda _: 10_000), 30) is None


def test_a_long_game_keeps_its_well_reached_levels_and_groups_the_rest():
    # 40 levels are well reached; levels 41..30,000 have a few players each.
    players = _players(range(1, 30_001), lambda level: 500 if level <= 40 else 3)
    tail = plan(players, 30)
    assert tail == Tail(cut=40, width=100)
    # every level up to the cut keeps its row, the rest fall in aligned ranges after it
    assert tail.low(40) == 40 and tail.high(40) == 40
    assert (tail.low(41), tail.high(41)) == (41, 99)  # the first range starts after the cut
    assert (tail.low(100), tail.low(199), tail.high(100)) == (100, 100, 199)
    assert tail.low(30_000) == 30_000 and tail.high(30_000) == 30_099
    rows = {tail.low(level) for level in players}
    assert len(rows) <= level_tail.ROWS_MAX
    assert len(rows) == 40 + len({tail.low(level) for level in range(41, 30_001)})


def test_the_rows_stay_bounded_whatever_the_length_of_the_game():
    for top in (1_501, 2_000, 5_000, 30_000, 1_000_000):
        for well_reached in (0, 30, 700, 1_400, top):
            players = _players(
                range(1, top + 1) if top < 100_000 else range(1, top + 1, 7),
                lambda level, well=well_reached: 100 if level <= well else 2,
            )
            tail = plan(players, 30)
            assert tail is not None
            rows = {tail.low(level) for level in players}
            assert len(rows) <= level_tail.ROWS_MAX, (top, well_reached, tail)
            # the levels kept as they are are well reached, and at most OWN_MAX of them
            own = [level for level in players if level <= tail.cut]
            assert len(own) <= level_tail.OWN_MAX
            assert all(players[level] >= 30 for level in own[-5:]) or well_reached == 0


def test_levels_past_the_first_thousand_are_ranges_even_when_all_are_well_reached():
    players = _players(range(1, 1_601), lambda _: 5_000)
    tail = plan(players, 30)
    assert tail.cut == level_tail.OWN_MAX
    assert len({tail.low(level) for level in players}) <= level_tail.ROWS_MAX


def test_the_sql_forms_agree_with_the_python_ones(world):
    ch = world.clickhouse
    tails = (TAIL, Tail(cut=1000, width=100), Tail(cut=0, width=10))
    # A negative cut (no level well reached, levels from below zero): ClickHouse's `%` truncates
    # toward zero, so the SQL must floor like Python or negative levels fold into the 0 range.
    tails += (Tail(cut=-4, width=10), Tail(cut=-30, width=10))
    for tail in tails:
        sample = [-35, -25, -11, -10, -9, -3, -1, 0, 1, 20, 21, 29, 30, 31, 99, 100, 101, 999]
        sample += [1000, 1001, 1099, 1100, 29_999]
        got = ch.read(
            f"SELECT n, {tail.low_sql('n')}, {tail.high_sql(tail.low_sql('n'))}"
            f" FROM (SELECT arrayJoin({sample}) AS n) ORDER BY n"
        ).result_rows
        assert got == [(n, tail.low(n), tail.high(tail.low(n))) for n in sample]
    assert ch.read(f"SELECT {TAIL.low_sql('CAST(NULL AS Nullable(Int64))')}").result_rows == [
        (None,)
    ]


# --- a ClickHouse for the games below ---------------------------------------------------------


@pytest.fixture(scope="module")
def world(tmp_path_factory, clickhouse_server):
    from avn_analytics.auth import Accounts

    path = tmp_path_factory.mktemp("level_tail")
    with module_clickhouse(clickhouse_server, path) as clickhouse:
        storage = Storage(clickhouse._settings, clickhouse=clickhouse)
        storage.initialize()
        Accounts(storage, storage.settings).initialize()
        made = []

        def game():
            made.append(
                storage.register_game(
                    GameCreate(
                        name=f"Tail {len(made)}",
                        bundle_id=f"com.avn.tail{len(made)}",
                        platform="android",
                    )
                )["id"]
            )
            return made[-1]

        yield SimpleNamespace(storage=storage, clickhouse=clickhouse, game=game)


def _event(counter, player, name, minutes, params, *, session=None, version="1.0"):
    counter[0] += 1
    return {
        "event_id": f"00000000-0000-4000-8000-{counter[0]:012d}",
        "device_id": player,
        "session_id": session or f"{player}-s0",
        "app_version": version,
        "build": "1",
        "platform": "android",
        "environment": "production",
        "name": name,
        "params": params,
        "client_ts": _stamp(ANCHOR - timedelta(days=5) + timedelta(minutes=minutes)),
    }


# --- a range is one level ---------------------------------------------------------------------


def _squeezed(level):
    """The level number the same event has in the squeezed game: every range of TAIL one level,
    consecutive ranges consecutive numbers, an empty range a gap."""
    if level <= TAIL.cut:
        return level
    return TAIL.cut + 1 + (level // TAIL.width - (TAIL.cut + 1) // TAIL.width)


def _crafted(remap, seed=3, players=70):
    """Random play over levels 1..~300 with every kind of ending and feature, session breaks,
    a new version, replays of earlier levels and jumps over levels. `remap` turns a played level
    into the level number the game records."""
    rng = random.Random(seed)
    counter = [0]
    for number in range(players):
        player = f"p{number:03d}"
        minutes = rng.randint(0, 3_000)
        top = rng.choice([8, 25, 40, 70, 120, 190])
        level, session, version = 1, 0, "1.0"
        for _ in range(250):
            if level > top:
                break

            def play(name, params, *, session=session, version=version):
                nonlocal minutes
                minutes += rng.randint(1, 3)
                return _event(
                    counter,
                    player,
                    name,
                    minutes,
                    params,
                    session=f"{player}-s{session}",
                    version=version,
                )

            where = {"LEVEL_NUMBER": remap(level)}
            yield play("level_start", where)
            if rng.random() < 0.3:
                yield play("level_fail", {**where, "FAIL_REASON": rng.choice(["time", "moves"])})
                yield play("level_start", where)
            if rng.random() < 0.25:
                yield play(
                    "AD_ANALYSIS",
                    {
                        "STATE": "Show",
                        "FORMAT": rng.choice(["inter", "reward"]),
                        "PLACEMENT": "end",
                    },
                )
            if rng.random() < 0.15:
                yield play(
                    "POWERUP_ANALYSIS", {"STATE": "Used", "POWERUP": rng.choice(["hammer", "bomb"])}
                )
            if rng.random() < 0.1:
                yield play("level_restart", where)
            if rng.random() < 0.9:
                yield play("level_complete", where)
            else:
                minutes += rng.randint(1, 200)
            if rng.random() < 0.2:
                session += 1
                minutes += rng.randint(30, 700)
            if rng.random() < 0.08:
                version = "1.1"
            roll = rng.random()
            if roll < 0.7:
                level += 1
            elif roll < 0.85:
                level += rng.randint(2, 15)
            else:
                level = max(1, level - rng.randint(1, 5))


@pytest.fixture(scope="module")
def pair(world):
    """The same play in two games: `grouped` with its levels as played, `squeezed` with the
    levels of each range of TAIL as one level number."""
    grouped, squeezed = world.game(), world.game()
    insert_events(world.clickhouse, grouped, _crafted(lambda level: level))
    insert_events(world.clickhouse, squeezed, _crafted(_squeezed))
    return SimpleNamespace(grouped=grouped, squeezed=squeezed)


def _withhold(row):
    return {key: value for key, value in row.items() if key not in ("level", "to")}


VARIANTS = {
    "all": ({}, "all", False),
    "first session": ({}, "first_session", False),
    "new players": ({}, "all", True),
    "one version": ({"app_versions": ["1.0"]}, "all", False),
    "first session, version": ({"app_versions": ["1.0"]}, "first_session", False),
}


@pytest.fixture
def tail(monkeypatch):
    monkeypatch.setattr(levels, "tail_of", lambda *args, **kwargs: TAIL)


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_the_chart_of_ranges_is_the_chart_of_the_squeezed_game(world, pair, tail, variant):
    filters, scope, returners = VARIANTS[variant]
    s, ch = world.storage, world.clickhouse
    read = {"filters": filters, "scope": scope, "exclude_returners": returners, "view": "summary"}
    wide = levels.level_progress(ch, s, pair.grouped, *WINDOW, **read)
    flat = levels.level_progress(ch, s, pair.squeezed, *WINDOW, **read)
    assert not any("to" in row for row in wide["levels"])
    assert max(row["level"] for row in flat["levels"]) > TAIL.cut

    grouped = levels.level_progress(ch, s, pair.grouped, *WINDOW, **read, group_tail=True)
    assert grouped["grouped"] == {"above": 20, "width": 10}
    assert len(grouped["levels"]) == len(flat["levels"]) < len(wide["levels"])
    for ours, theirs in zip(grouped["levels"], flat["levels"], strict=True):
        assert theirs["level"] == _squeezed(ours["level"])
        assert ours.get("to") == (TAIL.high(ours["level"]) if ours["level"] > 20 else None)
        assert _withhold(ours) == _withhold(theirs)
    # the levels the page keeps are the levels it always had; the last of them (20) is the one
    # whose next level is a range: a player who jumped on into it has gone on
    kept = [row for row in wide["levels"] if row["level"] < TAIL.cut]
    assert [row for row in grouped["levels"] if row["level"] < TAIL.cut] == kept


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_the_features_of_ranges_are_the_features_of_the_squeezed_game(world, pair, tail, variant):
    filters, scope, returners = VARIANTS[variant]
    s, ch = world.storage, world.clickhouse
    read = {"filters": filters, "scope": scope, "exclude_returners": returners}
    flat = levels.level_features(ch, s, pair.squeezed, *WINDOW, **read)
    wide = levels.level_features(ch, s, pair.grouped, *WINDOW, **read)
    grouped = levels.level_features(ch, s, pair.grouped, *WINDOW, **read, group_tail=True)
    assert wide["context"].get("grouped") is None
    assert grouped["context"]["grouped"] == {"above": 20, "width": 10}
    assert flat["kinds"] == grouped["kinds"] != {}
    assert len(grouped["levels"]) == len(flat["levels"]) < len(wide["levels"])
    assert any(row["things"] for row in grouped["levels"] if row["level"] > 20)
    for ours, theirs in zip(grouped["levels"], flat["levels"], strict=True):
        assert theirs["level"] == _squeezed(ours["level"])
        assert _withhold(ours) == _withhold(theirs)
    columns = levels.features_columns(grouped)["columns"]
    assert columns["to"] == [row.get("to") for row in grouped["levels"]]
    assert "to" not in levels.features_columns(wide)["columns"]


def test_a_range_counts_distinct_players_and_its_edges(world, tail):
    """P1 plays 21, 22, 23 and then 30; P2 quits on 25; P3 finishes 21, fails 29. The range
    21-29 starts three players (not the six starts of its levels), two finish a level in it,
    two never start 30. Level 20 keeps its row and the range after it starts at 30."""
    game = world.game()
    counter = [0]
    found = []

    def play(player, steps):
        minutes = {"P1": 0, "P2": 400, "P3": 800}[player]
        for name, level in steps:
            minutes += 2
            found.append(_event(counter, player, name, minutes, {"LEVEL_NUMBER": level}))

    play(
        "P1",
        [
            *[(verb, n) for n in (21, 22, 23) for verb in ("level_start", "level_complete")],
            ("level_start", 30),
        ],
    )
    play("P2", [("level_start", 25), ("level_start", 20), ("level_complete", 20)])
    play(
        "P3", [("level_start", 21), ("level_complete", 21), ("level_start", 29), ("level_fail", 29)]
    )
    insert_events(world.clickhouse, game, found)

    read = {"view": "summary"}
    per_level = levels.level_progress(world.clickhouse, world.storage, game, *WINDOW, **read)
    assert sum(row["started"] for row in per_level["levels"] if 21 <= row["level"] <= 29) == 6
    chart = levels.level_progress(
        world.clickhouse, world.storage, game, *WINDOW, **read, group_tail=True
    )
    by_level = {row["level"]: row for row in chart["levels"]}
    assert sorted(by_level) == [20, 21, 30]
    assert "to" not in by_level[20]
    low, high = by_level[21], by_level[30]
    assert (low["to"], high["to"]) == (29, 39)
    assert low["started"] == 3  # P1, P2, P3: each once, not once per level
    assert low["completed"] == 2 and low["completion"] == 66.7  # P1 and P3 finished a level
    assert low["tries_per_player"] == 2.0  # 3 + 1 + 2 starts over 3 players
    # P1 went on to start 30; P2 and P3 never did
    assert low["transition"]["available"] and low["transition"]["total_drop"] == 2
    assert low["transition"]["drop_percent"] == 66.7
    assert (high["started"], high["transition"]["available"]) == (1, False)
    # level 20 is read as it always was: its next level, 21, is the range that starts there
    assert by_level[20]["started"] == 1 and by_level[20]["transition"]["available"]


# --- a small game is the answer it always was -------------------------------------------------


def test_a_small_game_is_not_grouped_and_the_tools_never_group(ch_games):
    s, ch = ch_games.storage, ch_games.clickhouse
    for game in (ch_games.sdk, ch_games.parity):
        for scope, returners in (("all", False), ("first_session", True)):
            read = {"scope": scope, "exclude_returners": returners}
            plain = levels.level_progress(ch, s, game, *MONTH, view="summary", **read)
            asked = levels.level_progress(
                ch, s, game, *MONTH, view="summary", **read, group_tail=True
            )
            assert plain["levels"] and asked == plain and "grouped" not in asked
            features = levels.level_features(ch, s, game, *MONTH, **read)
            assert features["levels"]
            assert levels.level_features(ch, s, game, *MONTH, **read, group_tail=True) == features
        assert (
            levels.tail_of(ch, s, game, *MONTH, {}, *_inputs(ch_games, game)) is None
        )  # nothing to group
    # the table, the level page and NutBot's reads take no `group_tail`
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        levels.level_progress(ch, s, ch_games.sdk, *MONTH, group_tail=True)
    assert refused.value.status_code == 400


def _inputs(ch_games, game):
    from avn_analytics import journeys
    from avn_analytics.ch import levels as event_levels

    definitions = journeys._definitions(ch_games.storage, game)
    verbs = event_levels.name_verbs(event_levels.event_names(ch_games.clickhouse, game))
    return definitions, verbs


def test_the_routes_ask_for_ranges_only_when_the_website_does(world, pair, tail):
    game = pair.grouped
    days = {
        "start": (ANCHOR - timedelta(days=9)).date().isoformat(),
        "end": ANCHOR.date().isoformat(),
    }
    with TestClient(create_app(world.storage.settings, admin=True)) as client:
        url = f"/v1/games/{game}/insights/levels"
        plain = client.get(url, headers=AUTH, params={**days, "view": "summary"}).json()
        asked = client.get(
            url, headers=AUTH, params={**days, "view": "summary", "group_tail": "true"}
        ).json()
        assert "grouped" not in plain and asked["grouped"] == {"above": 20, "width": 10}
        assert len(asked["levels"]) < len(plain["levels"])
        refused = client.get(url, headers=AUTH, params={**days, "group_tail": "true"})
        assert refused.status_code == 400
        features = f"{url}/features"
        columns = client.get(
            features, headers=AUTH, params={**days, "shape": "columns", "group_tail": "true"}
        ).json()
        assert "to" in columns["columns"] and columns["context"]["grouped"]["width"] == 10
        rows = client.get(features, headers=AUTH, params=days).json()
        assert "grouped" not in rows["context"]


# --- the plan is made once and shared -----------------------------------------------------------

PLAN_PASS = "SELECT level, uniqExact(player) FROM ("


@pytest.fixture
def reads(world, monkeypatch):
    """Every read the test's ClickHouse client makes (their SQL texts), with a fresh plan cache."""
    clickhouse = world.clickhouse
    monkeypatch.setattr(clickhouse, "level_plans", PlanCache(1800))
    seen = []
    original = type(clickhouse).read

    def read(self, sql, *args, **options):
        seen.append(sql)
        return original(self, sql, *args, **options)

    monkeypatch.setattr(type(clickhouse), "read", read)
    return SimpleNamespace(
        all=seen,
        plans=lambda: sum(PLAN_PASS in sql for sql in seen),
        scans=lambda: sum(bool(re.search(r"\bFROM\s+events\b", sql)) for sql in seen),
    )


def _chart(world, game, group, **read):
    return levels.level_progress(
        world.clickhouse, world.storage, game, *WINDOW, view="summary", group_tail=group, **read
    )


def _features(world, game, group, **read):
    return levels.level_features(
        world.clickhouse, world.storage, game, *WINDOW, group_tail=group, **read
    )


def test_a_grouped_read_scans_no_more_than_the_per_level_read_once_the_plan_is_made(
    world, pair, reads
):
    game = pair.grouped
    _chart(world, game, False)
    per_level_scans, per_level_plans = reads.scans(), reads.plans()
    assert per_level_scans >= 3  # the regex finds the reads that scan events
    assert per_level_plans == 0  # NutBot's and the tools' reads never make a plan

    del reads.all[:]
    cold = _chart(world, game, True)
    assert reads.plans() == 1
    assert reads.scans() == per_level_scans + 1  # the plan's own pass, the first time only

    del reads.all[:]
    assert _chart(world, game, True) == cold
    assert (reads.plans(), reads.scans()) == (0, per_level_scans)

    # the features tab of the same page asks for the same plan: no second pass
    del reads.all[:]
    _features(world, game, True)
    assert reads.plans() == 0
    del reads.all[:]
    _features(world, game, False)
    assert reads.plans() == 0


def test_the_chart_and_the_features_of_a_page_that_ask_together_make_one_plan(world, pair, reads):
    with ThreadPoolExecutor(max_workers=2) as pool:
        chart = pool.submit(_chart, world, pair.grouped, True)
        features = pool.submit(_features, world, pair.grouped, True)
        chart.result(), features.result()
    assert reads.plans() == 1


def test_a_plan_is_never_shared_across_games_or_selections(world, pair, reads):
    _chart(world, pair.grouped, True)
    assert reads.plans() == 1
    _chart(world, pair.squeezed, True)  # another game
    assert reads.plans() == 2
    _chart(world, pair.grouped, True, filters={"app_versions": ["1.0"]})  # a filter
    assert reads.plans() == 3
    _chart(world, pair.grouped, True, filters={"app_versions": ["2.0"]})  # another filter value
    assert reads.plans() == 4
    levels.level_progress(  # another date range
        world.clickhouse,
        world.storage,
        pair.grouped,
        timestamp(ANCHOR - timedelta(days=10)),
        timestamp(ANCHOR),
        view="summary",
        group_tail=True,
    )
    assert reads.plans() == 5
    _chart(world, pair.grouped, True)  # each of them again: all kept
    _chart(world, pair.squeezed, True)
    _chart(world, pair.grouped, True, filters={"app_versions": ["1.0"]})
    assert reads.plans() == 5


def test_a_kept_plan_never_makes_the_numbers_stale(world, reads):
    """The plan only places the ranges: a player who arrives after it was made is counted."""
    game = world.game()
    insert_events(world.clickhouse, game, _crafted(lambda level: level))
    before = {row["level"]: row for row in _chart(world, game, True)["levels"]}
    counter = [900_000]
    arrival = _event(counter, "late", "level_start", 5, {"LEVEL_NUMBER": 1}, session="late-s0")
    insert_events(world.clickhouse, game, [arrival])
    after = {row["level"]: row for row in _chart(world, game, True)["levels"]}
    assert reads.plans() == 1  # the plan was not made again
    assert after[1]["started"] == before[1]["started"] + 1


def test_the_plan_of_the_long_game_is_the_plan_without_the_cache(world, long_game, reads):
    s, ch = world.storage, world.clickhouse
    from avn_analytics import journeys
    from avn_analytics.ch import levels as event_levels

    definitions = journeys._definitions(s, long_game)
    verbs = event_levels.name_verbs(event_levels.event_names(ch, long_game))
    first = levels.tail_of(ch, s, long_game, *WINDOW, {}, definitions, verbs)
    again = levels.tail_of(ch, s, long_game, *WINDOW, {}, definitions, verbs)
    assert reads.plans() == 1 and first == again and first is not None
    ch.level_plans = PlanCache(0)  # nothing kept
    assert levels.tail_of(ch, s, long_game, *WINDOW, {}, definitions, verbs) == first
    assert levels.tail_of(ch, s, long_game, *WINDOW, {}, definitions, verbs) == first
    assert reads.plans() == 3


# --- a game of 30,000 levels ------------------------------------------------------------------


@pytest.fixture(scope="module")
def long_game(world):
    game = world.game()
    insert_events(
        world.clickhouse,
        game,
        long_tail_events(heavy=250, mid=30, deep=30, span=300, deep_levels=30_000, fail_rate=0.1),
    )
    return game


@pytest.fixture(autouse=True)
def _in_ranges_of_players(request, world, monkeypatch):
    """The per-level read of a 30,000-level game does not fit the test server's 128 MiB in one
    pass: read it in ranges of players, which never changes an answer (test_ch_level_ranges)."""
    if "long_game" in request.fixturenames:
        game = request.getfixturevalue("long_game")
        (events,) = world.clickhouse.read(
            "SELECT count() FROM events WHERE game_id = {g:UUID}", {"g": game}
        ).result_rows[0]
        monkeypatch.setattr(
            levels, "ROW_BYTES", world.clickhouse._settings.query_memory * 6 // events
        )


def _size(answer):
    return len(json.dumps(answer, separators=(",", ":")))


def test_a_game_of_thirty_thousand_levels_answers_in_a_bounded_number_of_rows(world, long_game):
    s, ch = world.storage, world.clickhouse
    wide = levels.level_progress(ch, s, long_game, *WINDOW, view="summary", labels=False)
    assert len(wide["levels"]) > 20_000 and wide["levels"][-1]["level"] > 29_000

    chart = levels.level_progress(
        ch, s, long_game, *WINDOW, view="summary", labels=False, group_tail=True
    )
    rows = chart["levels"]
    assert len(rows) <= level_tail.ROWS_MAX
    assert _size(chart) < _size(wide) / 10
    above = chart["grouped"]["above"]
    assert [row["level"] for row in rows if row["level"] <= above] == [
        row["level"] for row in wide["levels"] if row["level"] <= above
    ]
    # the ranges tile the levels past the cut: sorted, disjoint, each one `width` wide at most
    ranges = [row for row in rows if "to" in row]
    assert ranges and ranges[0]["level"] == above + 1
    assert all(a["to"] < b["level"] for a, b in zip(ranges, ranges[1:], strict=False))
    assert all(row["to"] - row["level"] < chart["grouped"]["width"] for row in ranges)
    # a range's players are the distinct players who started a level in it
    for row in (ranges[0], ranges[len(ranges) // 2], ranges[-1]):
        (players,) = ch.read(
            "SELECT uniqExact(player) FROM events WHERE game_id = {g:UUID}"
            " AND name = 'level_start' AND toInt64OrNull(params['LEVEL_NUMBER']) BETWEEN"
            " {low:Int64} AND {high:Int64}",
            {"g": long_game, "low": row["level"], "high": row["to"]},
        ).result_rows[0]
        assert row["started"] == players
        per_level = [
            w["started"] for w in wide["levels"] if row["level"] <= w["level"] <= row["to"]
        ]
        assert max(per_level) <= row["started"] <= sum(per_level)

    features = levels.level_features(ch, s, long_game, *WINDOW, group_tail=True)
    wide_features = levels.level_features(ch, s, long_game, *WINDOW)
    assert len(features["levels"]) <= level_tail.ROWS_MAX < len(wide_features["levels"])
    assert _size(levels.features_columns(features)) < _size(levels.features_columns(wide_features))
    assert features["levels"][-1].get("to", 0) > 29_000


def test_the_plan_for_the_long_game_keeps_the_well_reached_levels(world, long_game):
    s, ch = world.storage, world.clickhouse
    from avn_analytics import journeys
    from avn_analytics.ch import levels as event_levels

    definitions = journeys._definitions(s, long_game)
    verbs = event_levels.name_verbs(event_levels.event_names(ch, long_game))
    tail = levels.tail_of(ch, s, long_game, *WINDOW, {}, definitions, verbs)
    assert tail is not None and tail.cut <= level_tail.OWN_MAX
    minimum = s.analytics_thresholds(long_game)["levels_min_players"]
    wide = levels.level_progress(ch, s, long_game, *WINDOW, view="summary", labels=False)
    reached = {row["level"]: row["started"] for row in wide["levels"]}
    # the cut is the last level that has the minimum players (or the first OWN_MAX levels)
    assert reached[tail.cut] >= minimum or tail.cut == level_tail.OWN_MAX
    assert all(players < minimum for level, players in reached.items() if level > tail.cut) or (
        tail.cut == level_tail.OWN_MAX
    )
