"""Wave B pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Each page's ClickHouse function is asked the same question as today's SQLite function over the
test games (tests/conftest.py ch_games: tests/parity.py's edge-case game and the SDK-shaped game),
and the routes are asked through two admin apps, one per AVN_READS value (tests/ch_pages.py).
Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and a test pins it.
"""

from collections import defaultdict
from datetime import timedelta

import pytest
from ch_pages import both_apps, differences, same_answer
from golden import golden
from parity import FILTERS, ranges
from synthetic import ANCHOR

from avn_analytics import insights
from avn_analytics.ch.pages import catalog as ch_catalog
from avn_analytics.ch.pages import facets as ch_facets
from avn_analytics.models import timestamp


@pytest.fixture(scope="module")
def apps(ch_games):
    with both_apps(ch_games) as clients:
        yield clients


def _windows(game):
    if game == "parity":
        return ranges()
    return [
        ("month", timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))),
        ("week", timestamp(ANCHOR - timedelta(days=9)), timestamp(ANCHOR - timedelta(days=2))),
    ]


def _cases(labels_for_sdk=("none", "hide_test")):
    for game in ("parity", "sdk"):
        labels = sorted(FILTERS) if game == "parity" else list(labels_for_sdk)
        for window, start, end in _windows(game):
            for label in labels:
                yield game, window, start, end, label


def _windows_only():
    for game in ("parity", "sdk"):
        for window, start, end in _windows(game):
            yield game, window, start, end


def _same(expected, actual):
    assert actual == expected, "\n".join(differences(expected, actual)[:20])


# The parity game's old row that sent `"app_version": 7`: SQLite shows the number, ClickHouse the
# text "7" (DIFFERENCES.md, "Envelope values that were numbers, shown").
LEGACY_VERSION = 7


def _texted(
    answer,
    keys=(
        "value",
        "app_version",
        "latest_app_version",
        "previous_app_version",
        "version",
        "newest_version",
    ),
):
    """The SQLite answer with the legacy number shown as text, as ClickHouse shows it."""
    if isinstance(answer, dict):
        return {
            key: str(value)
            if key in keys and value == LEGACY_VERSION and type(value) is int
            else _texted(value, keys)
            for key, value in answer.items()
        }
    if isinstance(answer, list):
        return [_texted(item, keys) for item in answer]
    return answer


def _menus_settled(answer):
    """Filter menus with ties (same players and events) ordered by the value's text: SQLite sorts
    the legacy number before every text value."""
    return {
        key: sorted(value, key=lambda row: (-row["players"], -row["events"], str(row["value"])))
        if isinstance(value, list)
        else value
        for key, value in answer.items()
    }


# --- Filter menus -----------------------------------------------------------------------------


@pytest.mark.parametrize("game, window, start, end", list(_windows_only()))
def test_facets_match(ch_games, game, window, start, end):
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    expected = golden(lambda: insights.facets_with_builds(storage, game_id, start, end))
    actual = ch_facets.facets_with_builds(ch_games.clickhouse, storage, game_id, start, end)
    if game == "parity" and window == "all":  # the legacy row is in this window only
        assert {"value": LEGACY_VERSION, "players": 1, "events": 1} in expected["app_version"]
    _same(_menus_settled(_texted(expected)), _menus_settled(actual))
    if game == "sdk":  # no legacy row: the order itself must match
        _same(expected, actual)
    assert expected["app_version"]


def test_facets_route(ch_games, apps):
    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(
            apps, f"/v1/games/{game}/insights/facets", start=start, end=end, tz_offset=330
        )
        _same(_menus_settled(_texted(sqlite)), _menus_settled(reads))


# --- Mapping status ---------------------------------------------------------------------------

# Dictionaries the verdict is asked under besides each game's own: rules that match, rules that
# never match, version-scoped rules (which replace the shared ones for their version), a mapped
# moment without its number, and no mappings at all.
CRAFTED_DICTIONARIES = {
    "none": {},
    "silent": {
        "level_start": {
            "canonical": [
                {"action": "level_started", "param": "level", "op": "exists"},
                {"action": "level_completed", "param": "never_sent", "op": "exists"},
                {"action": "level_failed", "param": "level", "op": "gt", "value": "100000"},
            ]
        },
        "made_up_event": {"canonical": [{"action": "session_start"}]},
    },
    "versions": {
        "level_start": {
            "canonical": [
                {"action": "level_started", "app_version": "1.3"},
                {"action": "level_restarted", "app_version": "1.3", "param": "level"},
                {"action": "level_started", "param": "level", "op": "gte", "value": "2"},
                {"action": "level_completed", "app_version": "9.9"},
            ]
        },
        "session_start": {"canonical": [{"action": "session_start", "app_version": "1.0"}]},
        "level_end": {"canonical": [{"action": "level_completed", "number_param": "nope"}]},
    },
}


def _mapping_cases():
    for game in ("parity", "sdk"):
        yield game, None
        for name in CRAFTED_DICTIONARIES:
            yield game, name


@pytest.mark.parametrize("scan", [None, 400])
@pytest.mark.parametrize("game, dictionary", list(_mapping_cases()))
def test_mapping_status_matches(ch_games, monkeypatch, game, dictionary, scan):
    from avn_analytics import events
    from avn_analytics.ch.pages import mappings_status as ch_mappings_status
    from avn_analytics.models import EventDefinition

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    if dictionary is not None:
        crafted = {
            name: EventDefinition.model_validate(item).model_dump()
            for name, item in CRAFTED_DICTIONARIES[dictionary].items()
        }
        monkeypatch.setattr(storage, "get_dictionary", lambda _: crafted)
    if scan:
        monkeypatch.setattr(events, "MAPPING_SCAN", scan)
    expected = golden(lambda: events.mapping_status(storage, game_id))
    actual = ch_mappings_status.mapping_status(ch_games.clickhouse, storage, game_id)
    _same(expected, actual)
    if dictionary in ("silent", "versions"):
        assert any(issue["kind"] == "silent" for issue in expected["issues"])


def test_mapping_status_route(ch_games, apps):
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(apps, f"/v1/games/{game}/mappings/status")
        _same(sqlite, reads)


# --- Events -----------------------------------------------------------------------------------


@pytest.mark.parametrize("game, window, start, end, label", list(_cases()))
def test_events_overview_matches(ch_games, game, window, start, end, label):
    from avn_analytics import events
    from avn_analytics.ch.pages import events_page as ch_events

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    for zone in (0, 330, -480) if window == "odd" else (0,):
        expected = golden(
            lambda: events.overview(storage, game_id, start, end, FILTERS[label], zone)
        )
        actual = ch_events.overview(
            ch_games.clickhouse, storage, game_id, start, end, FILTERS[label], zone
        )
        _same(_sized(expected), _sized(actual))
        assert any(item["range"]["events"] for item in expected["events"]) or label != "none"


def _sized(answer):
    """The overview without the bytes on disk, which depend on how the store laid the data out
    (ClickHouse merges parts in the background), only that it is a size."""
    size = answer["summary"]["database_bytes"]
    assert isinstance(size, int) and size >= 0
    return {**answer, "summary": {**answer["summary"], "database_bytes": None}}


def _event_names(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return [row[0] for row in connection.execute("SELECT DISTINCT name FROM events")]


@pytest.mark.parametrize("game, window, start, end, label", list(_cases(("none",))))
def test_event_detail_matches(ch_games, game, window, start, end, label):
    from avn_analytics import events
    from avn_analytics.ch.pages import events_page as ch_events

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    names = sorted(golden(lambda: _event_names(storage, game_id)))
    if window not in ("all", "month"):
        names = names[:2]
    for name in names:
        for zone in (0, 330) if window == "odd" else (0,):
            expected = golden(
                lambda: events.detail(storage, game_id, name, start, end, FILTERS[label], zone)
            )
            actual = ch_events.detail(
                ch_games.clickhouse, storage, game_id, name, start, end, FILTERS[label], zone
            )
            _same(_texted(expected), actual)


def test_event_detail_unknown_name(ch_games):
    from fastapi import HTTPException

    from avn_analytics.ch.pages import events_page as ch_events

    _, start, end = ranges()[0]
    with pytest.raises(HTTPException) as raised:
        ch_events.detail(
            ch_games.clickhouse, ch_games.storage, ch_games.sdk, "never_sent", start, end, {}
        )
    assert raised.value.status_code == 404


def test_events_routes(ch_games, apps):
    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(
            apps, f"/v1/games/{game}/insights/events", start=start, end=end, tz_offset=60
        )
        _same(_sized(_texted(sqlite)), _sized(reads))
        sqlite, reads = same_answer(
            apps,
            f"/v1/games/{game}/insights/events/detail",
            name=sorted(golden(lambda: _event_names(ch_games.storage, game)))[0],
            start=start,
            end=end,
            exclude_environments="editor",
        )
        _same(_texted(sqlite), reads)


# --- Content / catalog ------------------------------------------------------------------------


def _catalog_counts(storage, game_id, start, end, filters):
    """{(name, parameter): {value as the page shows it: events}} of the range, from SQLite."""
    found = defaultdict(dict)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = insights.read_source(storage, connection)
        condition, args = insights.where(start, end, filters, source=source)
        for row in connection.execute(
            f"""SELECT name, p.key AS key, p.value AS value, count(*) AS count
                FROM analytics_facts, json_each(analytics_facts.params) AS p
                WHERE {condition} GROUP BY name, p.key, p.value""",
            args,
        ):
            found[row["name"], row["key"]][str(row["value"])] = row["count"]
    return found


def _catalog_settled(answer, counts):
    """The catalog with rows that tie in a stable order: parameters by key among equal counts,
    values by text among equal counts, and the values that tie with the 50th (where the cut
    falls among them) left out. SQLite returns ties in its sorter's order (DIFFERENCES.md,
    "Order of rows that tie (Content, Events)")."""
    events = []
    for event in answer["events"]:
        params = []
        for param in sorted(event["params"], key=lambda item: (-item["count"], item["key"])):
            seen = counts[event["name"], param["key"]]
            values = sorted(param["values"], key=lambda value: (-seen[value], value))
            if len(values) == ch_catalog.VALUES_SHOWN:
                last = seen[values[-1]]
                values = [value for value in values if seen[value] > last]
            params.append({**param, "values": values, "shown": len(param["values"])})
        events.append({**event, "params": params})
    return {"events": events}


@pytest.mark.parametrize("game, window, start, end, label", list(_cases()))
def test_catalog_matches(ch_games, game, window, start, end, label):
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    chosen = FILTERS[label]
    expected = golden(lambda: insights.catalog(storage, game_id, start, end, chosen))
    actual = ch_catalog.catalog(ch_games.clickhouse, storage, game_id, start, end, chosen)
    counts = golden(lambda: _catalog_counts(storage, game_id, start, end, chosen))
    _same(_catalog_settled(expected, counts), _catalog_settled(actual, counts))
    # The order of events and of parameters with different counts is the page's own.
    assert [item["name"] for item in actual["events"]] == [
        item["name"] for item in expected["events"]
    ]


def test_catalog_route(ch_games, apps):
    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(
            apps, f"/v1/games/{game}/insights/catalog", start=start, end=end
        )
        after = end + timedelta(days=1)
        counts = golden(
            lambda: _catalog_counts(
                ch_games.storage, game, f"{start}T00:00:00+00:00", f"{after}T00:00:00+00:00", {}
            )
        )
        _same(_catalog_settled(sqlite, counts), _catalog_settled(reads, counts))
        assert sqlite["events"]


# --- Player summary ---------------------------------------------------------------------------


def _players_of(ch_games, game, count=8):
    from parity import _sample_players

    return [
        *golden(lambda: _sample_players(ch_games.storage, getattr(ch_games, game), count)),
        "nobody-at-all",
    ]


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_player_summary_matches(ch_games, monkeypatch, game):
    from avn_analytics import player_summary
    from avn_analytics.ch.pages import players_summary as ch_players_summary

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    for limit in (player_summary.MAX_ROWS, 5):
        monkeypatch.setattr(player_summary, "MAX_ROWS", limit)
        for player in _players_of(ch_games, game):
            expected = golden(lambda: player_summary.player_summary(storage, game_id, player))
            actual = ch_players_summary.player_summary_page(
                ch_games.clickhouse, storage, game_id, player
            )
            _same(expected, actual)
    assert expected["events_counted"] == 0  # "nobody-at-all"


def test_player_summary_route(ch_games, apps):
    for game in ("parity", "sdk"):
        game_id = getattr(ch_games, game)
        for player in _players_of(ch_games, game, 2):
            sqlite, reads = same_answer(
                apps, f"/v1/games/{game_id}/insights/player-summary", player=player
            )
            _same(sqlite, reads)


# --- Players: chip options, group counts, listed players' values ------------------------------


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_chip_options_match(ch_games, game):
    from avn_analytics import player_chips
    from avn_analytics.ch.pages import players_chips as ch_chips

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    expected = golden(lambda: player_chips.options(storage, game_id))
    _same(expected, ch_chips.options(ch_games.clickhouse, storage, game_id))
    if game == "sdk":
        assert expected["campaign"] and expected["ad_format"]


def _saved_groups():
    from test_ch_filters import CHIPS

    return [
        {"id": f"g{index}", "definition": {"chips": chips}}
        for index, chips in enumerate(CHIPS.values())
    ]


@pytest.mark.parametrize("game, window, start, end, label", list(_cases()))
def test_group_counts_match(ch_games, game, window, start, end, label):
    from avn_analytics import player_chips
    from avn_analytics.ch.pages import players_chips as ch_chips

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    items = _saved_groups()
    expected = golden(
        lambda: player_chips.counts(storage, game_id, start, end, FILTERS[label], items)
    )
    actual = ch_chips.counts(
        ch_games.clickhouse, storage, game_id, start, end, FILTERS[label], items
    )
    _same(expected, actual)
    if game == "sdk" and label == "none":
        assert sum(1 for count in expected["counts"].values() if count) > 5


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_listed_player_values_match(ch_games, game):
    from avn_analytics import player_chips
    from avn_analytics.ch.pages import players_chips as ch_chips

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    players = _players_of(ch_games, game, 40)
    expected = golden(lambda: player_chips.player_values(storage, game_id, players))
    _same(expected, ch_chips.player_values(ch_games.clickhouse, storage, game_id, players))
    assert ch_chips.player_values(ch_games.clickhouse, storage, game_id, []) == {}
    if game == "sdk":
        assert any(item["campaign"] and item["earned"] for item in expected.values())


def test_chip_routes(ch_games, apps):
    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(apps, f"/v1/games/{game}/insights/player-chip-options")
        _same(sqlite, reads)
        sqlite, reads = same_answer(
            apps, f"/v1/games/{game}/insights/player-group-counts", start=start, end=end
        )
        _same(sqlite, reads)


# --- Players list -----------------------------------------------------------------------------

PLAYER_SORTS = [
    "last_seen",
    "first_seen",
    "events",
    "sessions",
    "session_length",
    "playtime",
    "version",
    "country",
    "level",
    "player",
]
SDK_RULES = [
    {
        "conditions": [{"event": "LEVEL_ANALYSIS", "does": "did", "min_times": 3}],
        "metrics": [
            {"event": "LEVEL_ANALYSIS", "agg": "count", "param": "STATE", "value": "Failed"},
            {"event": "AD_ANALYSIS", "agg": "sum", "of": "REVENUE"},
            {"event": "LEVEL_ANALYSIS", "agg": "last"},
        ],
    },
    {
        "conditions": [
            {"event": "IAP_ANALYSIS", "does": "didnt"},
            {"event": "LEVEL_ANALYSIS", "param": "LEVEL_NUMBER", "op": "gte", "value": "4"},
        ],
        "metrics": [{"event": "LEVEL_ANALYSIS", "agg": "max", "of": "LEVEL_NUMBER"}],
    },
]


def _ask_players(ch_games, game, start, end, chosen, **question):
    from avn_analytics.ch.pages import players_list as ch_players

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    expected = golden(lambda: insights.players(storage, game_id, start, end, chosen, **question))
    actual = ch_players.players(
        ch_games.clickhouse, storage, game_id, start, end, chosen, **question
    )
    _same(_texted(expected), actual)
    return expected


@pytest.mark.parametrize("game, window, start, end, label", list(_cases()))
def test_players_sorts_match(ch_games, game, window, start, end, label):
    chosen = FILTERS[label]
    for sort in PLAYER_SORTS:
        for order in (
            ("desc", "asc") if sort in ("version", "level", "session_length") else ("desc",)
        ):
            # Paging is the same LIMIT/OFFSET whatever the sort: one sort asks a later page.
            for offset in (0, 7) if sort == "last_seen" else (0,):
                _ask_players(
                    ch_games,
                    game,
                    start,
                    end,
                    chosen,
                    sort=sort,
                    order=order,
                    offset=offset,
                    limit=10,
                )


@pytest.mark.parametrize("game, window, start, end, label", list(_cases(("none",))))
def test_players_rules_and_search_match(ch_games, game, window, start, end, label):
    from parity import PLAYER_RULES

    chosen = FILTERS[label]
    for rules in PLAYER_RULES if game == "parity" else SDK_RULES:
        for sort in ("metric0", f"metric{len(rules['metrics']) - 1}", "events"):
            expected = _ask_players(
                ch_games,
                game,
                start,
                end,
                chosen,
                sort=sort,
                conditions=rules["conditions"],
                metrics=rules["metrics"],
            )
    assert expected["players"] or window == "week"
    for search in ("0", "U00", "%0_", "nobody"):
        _ask_players(ch_games, game, start, end, chosen, search=search)


@pytest.mark.parametrize("game", ["parity", "sdk"])
def test_players_value_columns_and_money_sorts_match(ch_games, game):
    """Value columns (latest, first, most common value of a parameter) and the money sorts."""
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    start, end = timestamp(ANCHOR - timedelta(days=41)), timestamp(ANCHOR + timedelta(days=1))
    catalog = golden(lambda: insights.catalog(storage, game_id, start, end))
    pairs = [
        (event["name"], param["key"]) for event in catalog["events"] for param in event["params"]
    ]
    assert pairs
    for event, param in pairs[:4]:
        metrics = [
            {"event": event, "agg": agg, "of": param}
            for agg in ("value_last", "value_first", "value_common")
        ]
        for sort in ("metric0", "metric1", "metric2", "events"):
            for order in ("desc", "asc") if sort != "events" else ("desc",):
                _ask_players(
                    ch_games, game, start, end, {}, sort=sort, order=order, metrics=metrics
                )
    for sort in insights.VALUE_SORTS:
        for order in ("desc", "asc"):
            for offset in (0, 5):
                _ask_players(
                    ch_games, game, start, end, {}, sort=sort, order=order, offset=offset, limit=10
                )


def test_players_value_questions_are_supported():
    from avn_analytics.ch.pages import players_list as ch_players

    assert ch_players.supports(sort="events", metrics=[{"event": "x", "agg": "max", "of": "y"}])
    assert ch_players.supports(sort="earned")
    assert ch_players.supports(metrics=[{"event": "x", "agg": "value_last", "of": "y"}])


def test_players_route(ch_games, apps):
    import json

    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    rules = json.dumps(SDK_RULES[0])
    for game in (ch_games.parity, ch_games.sdk):
        for params in (
            {"sort": "last_seen"},
            {"sort": "version", "order": "asc", "offset": 3},
            {"sort": "metric1", "rules": rules},
            {"sort": "earned"},
        ):
            sqlite, reads = same_answer(
                apps, f"/v1/games/{game}/insights/players", start=start, end=end, **params
            )
            _same(_texted(sqlite), reads)


# --- Level difficulty -------------------------------------------------------------------------


@pytest.mark.parametrize("game, window, start, end, label", list(_cases()))
def test_level_difficulty_matches(ch_games, game, window, start, end, label):
    from avn_analytics import level_difficulty
    from avn_analytics.ch.pages import levels_difficulty as ch_difficulty

    storage, game_id = ch_games.storage, getattr(ch_games, game)
    for min_attempts in (1, 5, level_difficulty.MIN_ATTEMPTS):
        expected = golden(
            lambda: level_difficulty.find(
                storage, game_id, start, end, FILTERS[label], min_attempts
            )
        )
        actual = ch_difficulty.find(
            ch_games.clickhouse, storage, game_id, start, end, FILTERS[label], min_attempts
        )
        _same(expected, actual)
    if game == "sdk":
        assert expected["available"]


def test_level_difficulty_flags_the_same_levels(ch_games, monkeypatch):
    """With the thresholds lowered the SDK game's levels are flagged: the reasons must match."""
    from avn_analytics import level_difficulty
    from avn_analytics.ch.pages import levels_difficulty as ch_difficulty

    monkeypatch.setattr(level_difficulty, "MIN_PLAYERS", 1)
    monkeypatch.setattr(level_difficulty, "MIN_EXCESS", 0.01)
    monkeypatch.setattr(level_difficulty, "MIN_RATIO", 1.01)
    monkeypatch.setattr(level_difficulty, "Z", 0.01)
    storage, game_id = ch_games.storage, ch_games.sdk
    start, end = timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))
    expected = golden(lambda: level_difficulty.find(storage, game_id, start, end, {}, 1))
    _same(expected, ch_difficulty.find(ch_games.clickhouse, storage, game_id, start, end, {}, 1))
    assert expected["levels"]


def test_level_difficulty_route(ch_games, apps):
    start, end = ANCHOR.date() - timedelta(days=30), ANCHOR.date()
    for game in (ch_games.parity, ch_games.sdk):
        sqlite, reads = same_answer(
            apps,
            f"/v1/games/{game}/insights/levels/difficulty",
            start=start,
            end=end,
            min_attempts=3,
        )
        _same(sqlite, reads)


# --- Server comparison entries ----------------------------------------------------------------


def test_compare_entries_answer_on_both_paths(ch_games):
    """Every page of compare_wave_b.ENTRIES runs on both paths (the server script registers them),
    and the pages whose order is fully defined give the same answer."""
    from types import SimpleNamespace

    from avn_analytics.ch.pages import compare_wave_b

    start, end = timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))
    case = SimpleNamespace(
        games=(ch_games.sdk,), game=ch_games.sdk, start=start, end=end, filters={}, offset=0
    )
    names = []
    for name, label, sqlite, clickhouse, ranged, ignore in compare_wave_b.ENTRIES:
        expected = sqlite(ch_games.storage, case)
        actual = clickhouse(ch_games.clickhouse, ch_games.storage, case)
        assert label and isinstance(ranged, bool) and isinstance(ignore, tuple)
        if name != "catalog":  # ties settled in test_catalog_matches
            _same(expected, actual)
        names.append(name)
    assert len(names) == len(set(names))
