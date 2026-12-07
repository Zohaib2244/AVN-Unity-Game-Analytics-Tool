"""ch/filters.py gives the same answers as the SQLite read layer it replaces.

Each question is asked of today's code (insights.where, rules.test_sql, conditions.condition_sql,
insights.matches, segments.clause, stories.Labeler) and of the ClickHouse builder over the same
events, and the answers must be identical. Known, intended differences are pinned in KNOWN and
explained in docs/clickhouse/DIFFERENCES.md.
"""

import hashlib
import json
import sqlite3
from datetime import timedelta
from uuid import uuid4

import pytest
from ch_load import COLUMNS, event_row
from golden import golden
from parity import FILTERS, HIDE_TEST, ranges
from synthetic import ANCHOR

from avn_analytics import conditions, insights, player_chips, rules, segments, stories
from avn_analytics.ch import filters
from avn_analytics.models import EventConditionGroup, timestamp
from avn_analytics.storage import full_event

VALUES = [
    5,
    12,
    "12",
    "abc",
    "ABC",
    5.5,
    "",
    None,
    "007",
    "1e3",
    " 7",
    1e20,
    -3,
    "1.2.3",
    "-",
    "12.0",
    12.0,
    "Ä",
    "-.5",
    " 12 ",
    0.1 + 0.2,
]
OPS = ["eq", "ne", "contains", "gt", "gte", "lt", "lte", "exists"]
WANTED = ["12", "abc", "ab", "6", "12.0", "", "5.5", "1e20", "-3", "ä", " 12", "0", "0.3", "4"]


def _envelope(index, params, name="e"):
    return {
        "event_id": f"00000000-0000-4000-8000-{index:012d}",
        "name": name,
        "params": params,
        "client_ts": "2026-09-01T00:00:00.000000+00:00",
        "server_ts": "2026-09-01T00:00:00.000000+00:00",
        "device_id": f"p{index}",
        "session_id": "s",
        "app_version": "1.0",
        "build": "1",
        "platform": "android",
    }


@pytest.fixture(scope="module")
def values_game(ch_games):
    """One event per value of parameter L (none at all for None), in SQLite and in ClickHouse."""
    game_id = str(uuid4())
    envelopes = [
        _envelope(index, {"L": value} if value is not None else {"M": 1})
        for index, value in enumerate(VALUES)
    ]
    ch_games.clickhouse.writer.insert(
        "events",
        [event_row(envelope, game_id) for envelope in envelopes],
        column_names=COLUMNS,
    )
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE events(name TEXT, payload TEXT)")
    for envelope in envelopes:
        connection.execute("INSERT INTO events VALUES ('e', ?)", (json.dumps(envelope),))
    return game_id, connection


def _ch(ch_games, game_id, build):
    b = filters.Binder()
    expression = build(b)
    rows = ch_games.clickhouse.read(
        f"SELECT event_id, toUInt8(ifNull({expression}, 0)) FROM events"
        f" WHERE game_id = {b.game(game_id)} ORDER BY event_id",
        b.values,
    ).result_rows
    return [bool(value) for _, value in rows]


def _sqlite(connection, clause, args):
    return [
        bool(
            connection.execute(
                f"SELECT ({clause}) FROM events WHERE rowid=?", [*args, i]
            ).fetchone()[0]
        )
        for i in range(1, len(VALUES) + 1)
    ]


def _differ(left, right):
    return {repr(VALUES[i]) for i, (a, b) in enumerate(zip(left, right, strict=True)) if a != b}


# Where the ClickHouse answer differs from today's, by design (docs/clickhouse/DIFFERENCES.md,
# "Decimal text of numbers"): (kind, op, wanted) -> the values whose answer differs. SQLite turns
# a number back into text with 15 significant digits (0.30000000000000004 reads "0.3"); the
# ClickHouse events keep the number's JSON text as sent.
KNOWN = {
    ("rule", "eq", "0.3"): {repr(0.1 + 0.2)},
    ("rule", "ne", "0.3"): {repr(0.1 + 0.2)},
    ("rule", "contains", "4"): {repr(0.1 + 0.2)},
    ("tree", "eq", "0.3"): {repr(0.1 + 0.2)},
    ("tree", "ne", "0.3"): {repr(0.1 + 0.2)},
    ("tree", "contains", "4"): {repr(0.1 + 0.2)},
}


def _known(kind, op, wanted):
    return KNOWN.get((kind, op, wanted), set())


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("wanted", WANTED)
def test_player_rule_tests_match_sqlite(ch_games, values_game, op, wanted):
    game_id, connection = values_game

    def sqlite():
        try:
            return _sqlite(connection, *rules.test_sql("L", op, wanted))
        except ValueError:
            return None

    expected = golden(sqlite)
    if expected is None:  # SQLite refused the rule: so does ClickHouse
        with pytest.raises(ValueError):
            filters.rule_test_sql(filters.Binder(), "L", op, wanted)
        return
    actual = _ch(ch_games, game_id, lambda b: filters.rule_test_sql(b, "L", op, wanted))
    assert _differ(expected, actual) == _known("rule", op, wanted)


@pytest.mark.parametrize("op", [*OPS, "missing"])
@pytest.mark.parametrize("wanted", WANTED)
def test_condition_tree_tests_match_sqlite(ch_games, values_game, op, wanted):
    game_id, connection = values_game
    node = {"field": "param", "param": "L", "op": op, "value": wanted}
    if op in ("gt", "gte", "lt", "lte") and conditions.numeric_value(wanted) is None:
        return  # the editor refuses these (conditionError: "Compare with a finite number")
    expected = golden(
        lambda: _sqlite(connection, *conditions.condition_sql(node, "events.payload, '$.params'"))
    )
    actual = _ch(ch_games, game_id, lambda b: filters.condition_sql(b, node))
    assert _differ(expected, actual) == _known("tree", op, wanted)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("wanted", WANTED)
def test_funnel_steps_match_python(ch_games, values_game, op, wanted):
    game_id, _ = values_game
    step = {"event": "e", "param": "L", "op": op, "value": wanted}
    expected = golden(
        lambda: [
            insights.matches(step, "e", {"L": value} if value is not None else {"M": 1})
            for value in VALUES
        ]
    )
    actual = _ch(ch_games, game_id, lambda b: filters.step_sql(b, step))
    assert _differ(expected, actual) == _known("step", op, wanted)


def test_condition_trees_match_sqlite(ch_games):
    """The trees of tests/test_conditions.py, over its events."""
    events = [
        {"name": "AD_ANALYSIS", "params": {"STAGE": "Shown", "LEVEL": 3, "placement.id": "r"}},
        {"name": "AD_ANALYSIS", "params": {"STAGE": "Clicked", "LEVEL": "3", "empty": ""}},
        {"name": "other", "params": {"STAGE": "shown", "LEVEL": "03"}},
        {"name": "AD_ANALYSIS", "params": {"LEVEL": "3e1", "weird'key": "x"}},
        {"name": "AD_ANALYSIS", "params": {"LEVEL": "invalid", "STAGE": "SHOWN"}},
        {"name": "AD_ANALYSIS", "params": {"LEVEL": ".", "STAGE": "Ä"}},
        {"name": "other", "params": {"LEVEL": "3.0"}},
        {"name": "AD_ANALYSIS", "params": {}},
        {"name": "AD_ANALYSIS", "params": {"LEVEL": "1e999", 'a"b\\c': "x"}},
    ]
    tests = [
        {"field": "event", "value": "AD_ANALYSIS"},
        {"field": "event", "op": "ne", "value": "AD_ANALYSIS"},
        {"field": "event", "op": "contains", "value": "analysis"},
        {"param": "STAGE", "value": "Shown"},
        {"param": "STAGE", "op": "ne", "value": "Shown"},
        {"param": "STAGE", "op": "contains", "value": "shown"},
        {"param": "STAGE", "op": "contains", "value": "ä"},
        {"param": "LEVEL", "value": "3"},
        {"param": "LEVEL", "op": "ne", "value": "3"},
        {"param": "LEVEL", "value": "3.0"},
        {"param": "LEVEL", "value": "0x3"},
        {"param": "LEVEL", "value": ""},
        {"param": "LEVEL", "op": "gt", "value": "2"},
        {"param": "LEVEL", "op": "gte", "value": "3"},
        {"param": "LEVEL", "op": "lt", "value": "4"},
        {"param": "LEVEL", "op": "lte", "value": "3"},
        {"param": "empty", "op": "exists"},
        {"param": "empty", "op": "missing"},
        {"param": "placement.id", "value": "r"},
        {"param": "weird'key", "value": "x"},
        {"param": "STAGE", "value": "' OR 1=1 --"},
        {"param": 'a"b\\c', "value": "x"},
    ]
    trees = [{"conditions": [test]} for test in tests]
    trees.append({"conditions": [tests[0], {"match": "any", "conditions": [tests[3], tests[12]]}]})
    trees.append({"match": "any", "conditions": [trees[-1], {"conditions": [tests[16]]}]})
    trees = [EventConditionGroup.model_validate(tree).model_dump() for tree in trees]
    game_id = str(uuid4())
    envelopes = [
        _envelope(index, event["params"], event["name"]) for index, event in enumerate(events)
    ]
    ch_games.clickhouse.writer.insert(
        "events",
        [event_row(envelope, game_id) for envelope in envelopes],
        column_names=COLUMNS,
    )

    def sqlite(tree):
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE events (name TEXT, payload TEXT)")
            connection.executemany(
                "INSERT INTO events VALUES (?, ?)",
                [(event["name"], json.dumps(event)) for event in events],
            )
            predicate, args = conditions.condition_sql(tree)
            return [
                row[0] - 1
                for row in connection.execute(
                    f"SELECT rowid FROM events WHERE {predicate} ORDER BY rowid", args
                )
            ]

    for tree in trees:
        expected = golden(lambda tree=tree: sqlite(tree))
        b = filters.Binder()
        sql = filters.condition_sql(b, tree)
        actual = [
            int(event_id[-12:])
            for (event_id,) in ch_games.clickhouse.read(
                f"SELECT event_id FROM events WHERE game_id = {b.game(game_id)} AND {sql}"
                " ORDER BY event_id",
                b.values,
            ).result_rows
        ]
        assert actual == expected, tree


# --- the dashboard filters, segments and chips over whole games -------------------------------


def _selected(ids):
    """Which events a question selects, compactly: how many and a hash of their sorted IDs."""
    ids = sorted(ids)
    return {"events": len(ids), "sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()}


def _sqlite_ids(storage, game_id, start, end, chosen):
    condition, args = insights.where(start, end, chosen, source=insights.LEGACY)
    with storage.connect(storage.game_path(game_id)) as connection:
        return _selected(
            row[0]
            for row in connection.execute(f"SELECT event_id FROM events WHERE {condition}", args)
        )


def _ch_ids(ch_games, game_id, start, end, chosen):
    b = filters.Binder()
    scope = filters.Scope(b, game_id, start, end, chosen)
    return _selected(
        row[0]
        for row in ch_games.clickhouse.read(
            f"SELECT events.event_id FROM {scope.from_sql} WHERE {scope.where}", b.values
        ).result_rows
    )


@pytest.mark.parametrize("label", sorted(FILTERS))
@pytest.mark.parametrize("window", [name for name, _, _ in ranges()])
def test_dashboard_filters_select_the_same_events(ch_games, label, window):
    _, start, end = next(item for item in ranges() if item[0] == window)
    expected = golden(
        lambda: _sqlite_ids(ch_games.storage, ch_games.parity, start, end, FILTERS[label])
    )
    actual = _ch_ids(ch_games, ch_games.parity, start, end, FILTERS[label])
    assert expected["events"], "the question should select something"
    assert actual == expected


EXTRA_FILTERS = {
    "exclude": {
        "exclude_app_versions": ["1.1"],
        "exclude_countries": ["unknown", "IN"],
        "exclude_platforms": ["ios"],
        "exclude_builds": ["105"],
    },
    "fixed environment": {"environments": ["production"], "builds": ["103"]},
    "development only": {"environments": ["development"]},
    "unknown": {"app_versions": ["unknown"], "platforms": ["unknown"]},
}


@pytest.mark.parametrize("label", sorted(EXTRA_FILTERS))
def test_more_filters_select_the_same_events(ch_games, label):
    _, start, end = ranges()[0]
    chosen = EXTRA_FILTERS[label]
    assert _ch_ids(ch_games, ch_games.parity, start, end, chosen) == golden(
        lambda: _sqlite_ids(ch_games.storage, ch_games.parity, start, end, chosen)
    )


SEGMENTS = {
    "media source": {"media_source": ["unityads_int", "organic"]},
    "campaign": {"campaign": ["camp_1"]},
    "unattributed": {"unattributed": True},
    "paid": {"attribution_status": ["Non-organic"]},
    "event param": {
        "event_param": {"event": "AD_ANALYSIS", "param": "FORMAT", "values": ["Banner"]}
    },
    "never": {"event_param": {"event": "IAP_ANALYSIS", "missing": True}},
}
CHIPS = {
    "earned": [{"kind": "earned", "min": 0.001}],
    "earned at most": [{"kind": "earned", "max": 0.02}],
    "highest level": [{"kind": "highest_level", "min": 3, "max": 7}],
    "stopped on": [{"kind": "stopped_on", "level": 5}],
    "ad format": [{"kind": "ad_format", "values": ["Banner", "Rewarded"]}],
    "ad network": [{"kind": "ad_network", "values": ["Unity"]}],
    "ad failed": [{"kind": "ad_failed", "min": 1}],
    "installed": [{"kind": "installed", "from": "2026-09-14", "to": "2026-09-20"}],
    "days active": [{"kind": "days_active", "min": 2}],
    "sessions": [{"kind": "sessions", "min": 2, "max": 4}],
    "last seen": [{"kind": "last_seen", "within_days": 5}],
    "gone quiet": [{"kind": "last_seen", "more_than_days": 6}],
    "campaign chip": [{"kind": "campaign", "values": ["camp_0", "camp_2"]}],
    "install none": [{"kind": "install_type", "value": "none"}],
    "event count": [{"kind": "event", "event": "LEVEL_ANALYSIS", "min": 3}],
    "event param": [
        {"kind": "event", "event": "LEVEL_ANALYSIS", "param": "STATE", "values": ["Failed"]}
    ],
    "event rule": [
        {
            "kind": "event",
            "event": "LEVEL_ANALYSIS",
            "param": "LEVEL_NUMBER",
            "op": "gte",
            "rule_value": "5",
        }
    ],
    "never did": [{"kind": "event", "event": "IAP_ANALYSIS", "never": True}],
    "two chips": [
        {"kind": "media_source", "values": ["organic", "applovin_int"]},
        {"kind": "earned", "min": 0.0005},
    ],
}


def _segment_filters(kind, key):
    if kind == "segment":
        return {"segments": segments.parse(SEGMENTS[key]), **HIDE_TEST}
    return {"segments": player_chips.conditions(CHIPS[key], now=ANCHOR)}


@pytest.mark.parametrize(
    ("kind", "key"),
    [("segment", key) for key in SEGMENTS] + [("chip", key) for key in CHIPS],
)
def test_segments_and_chips_select_the_same_events(ch_games, kind, key):
    start, end = timestamp(ANCHOR - timedelta(days=25)), timestamp(ANCHOR + timedelta(days=1))
    chosen = _segment_filters(kind, key)
    expected = golden(lambda: _sqlite_ids(ch_games.storage, ch_games.sdk, start, end, chosen))
    assert expected["events"], "the question should select something"
    assert _ch_ids(ch_games, ch_games.sdk, start, end, chosen) == expected


def test_player_group_chips_go_through_the_same_conditions(ch_games):
    start, end = timestamp(ANCHOR - timedelta(days=25)), timestamp(ANCHOR + timedelta(days=1))
    chips = CHIPS["two chips"]
    expected = _ch_ids(ch_games, ch_games.sdk, start, end, _segment_filters("chip", "two chips"))
    assert _ch_ids(ch_games, ch_games.sdk, start, end, {"player_group": chips}) == expected
    with pytest.raises(ValueError, match="Resolve cost"):
        filters.Scope(filters.Binder(), ch_games.sdk, start, end, {"segments": [{"cost": "cost"}]})


def test_player_lists_keep_those_players(ch_games):
    start, end = ranges()[0][1:]
    chosen = {"segments": [{"players": ["d0000003", "u0000004", "nobody"]}]}
    assert _ch_ids(ch_games, ch_games.parity, start, end, chosen) == golden(
        lambda: _sqlite_ids(ch_games.storage, ch_games.parity, start, end, chosen)
    )


@pytest.mark.parametrize("offset", [0, 330, -480, 840])
def test_local_days_match_sqlite(ch_games, offset):
    _, start, end = ranges()[0]

    def sqlite():
        condition, args = insights.where(start, end, HIDE_TEST)
        with ch_games.storage.connect(ch_games.storage.game_path(ch_games.parity)) as connection:
            return [
                tuple(row)
                for row in connection.execute(
                    f"""SELECT {insights.day_expression(offset)} AS day, count(*) FROM events
                        WHERE {condition} GROUP BY day ORDER BY day""",
                    args,
                )
            ]

    expected = golden(sqlite)
    b = filters.Binder()
    scope = filters.Scope(b, ch_games.parity, start, end, HIDE_TEST)
    actual = [
        (day.isoformat(), count)
        for day, count in ch_games.clickhouse.read(
            f"""SELECT {filters.local_day(b, offset)} AS day, count() FROM {scope.from_sql}
                WHERE {scope.where} GROUP BY day ORDER BY day""",
            b.values,
        ).result_rows
    ]
    assert actual == expected


def test_environments_are_interpreted_as_today(ch_games):
    """Every event's environment: its own, its session's, the editor's, unknown; then fixes."""

    def sqlite():
        storage = ch_games.storage
        with storage.connect(storage.game_path(ch_games.parity)) as connection:
            return dict(
                connection.execute(
                    f"SELECT event_id, {insights.ENVIRONMENT} FROM events"
                ).fetchall()
            )

    expected = golden(sqlite)
    b = filters.Binder()
    scope = filters.Scope(b, ch_games.parity, environment=True)
    actual = dict(
        ch_games.clickhouse.read(
            f"SELECT events.event_id, {scope.dimension('environment')} FROM {scope.from_sql}"
            f" WHERE {scope.where}",
            b.values,
        ).result_rows
    )
    assert actual == expected
    assert {"production", "development", "editor", "test", "unknown"} <= set(actual.values())


def test_canonical_mappings_apply_at_read_time(ch_games):
    storage = ch_games.storage
    definitions = storage.get_dictionary(ch_games.parity)

    def sqlite():
        labeler = stories.Labeler(definitions)
        found = {}
        with storage.connect(storage.game_path(ch_games.parity)) as connection:
            for row in connection.execute(
                "SELECT event_id, name, client_ts, server_ts, payload FROM events"
            ):
                event = full_event(row)
                moment = labeler.canonical(
                    event["name"], event.get("params") or {}, event.get("app_version")
                )
                found[row["event_id"]] = moment[0] if moment else ""
        return found

    expected = golden(sqlite)
    b = filters.Binder()
    rows = ch_games.clickhouse.read(
        f"SELECT event_id, {filters.canonical_sql(b, definitions)} FROM events"
        f" WHERE game_id = {b.game(ch_games.parity)}",
        b.values,
    ).result_rows
    assert dict(rows) == expected
    assert {"level_started", "level_completed", "level_failed"} <= set(expected.values())


def test_python_rounding_matches_python(ch_games):
    values = [i / 1000 for i in range(0, 40_000, 7)] + [0.35, 12.35, 2.675, 1.45, 0.25, 0.15]
    rows = ch_games.clickhouse.read(
        f"SELECT x, {filters.python_round('x', 1)}, {filters.python_round('x', 2)}"
        " FROM (SELECT arrayJoin({values:Array(Float64)}) AS x)",
        {"values": values},
    ).result_rows
    assert [(one, two) for _, one, two in rows] == [(round(x, 1), round(x, 2)) for x in values]
