"""Remaining page inputs from ClickHouse, compared with the SQLite synthetic games."""

import pytest
from ch_pages import both_apps, differences, same_answer
from test_ch_pages_wave_a import MONTH
from test_ch_pages_wave_b import _texted

from avn_analytics import dictionary_import, events, insights, live_tail, player_chips, player_tools
from avn_analytics.ch.pages import dictionary as ch_dictionary
from avn_analytics.ch.pages import health as ch_health
from avn_analytics.ch.pages import player as ch_player
from avn_analytics.ch.pages import players_chips as ch_chips
from avn_analytics.ch.pages import players_list as ch_players
from avn_analytics.ch.pages import setup as ch_setup
from avn_analytics.models import ImportOptions


@pytest.fixture(scope="module")
def apps(ch_games):
    with both_apps(ch_games) as clients:
        yield clients


def _same(a, b):
    assert not differences(a, b), "\n".join(differences(a, b)[:20])


def _players(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as c:
        return [
            r[0]
            for r in c.execute(
                "SELECT DISTINCT player FROM analytics_facts "
                "WHERE player IS NOT NULL ORDER BY player LIMIT 5"
            )
        ]


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_player(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for player in [*_players(s, gid), "nobody"]:
        _same(
            player_tools.profile(s, gid, player, *MONTH),
            ch_player.profile(ch, s, gid, player, *MONTH),
        )
        for offset in (0, 2):
            for event in (None, "LEVEL_ANALYSIS"):
                _same(
                    player_tools.raw_events(s, gid, player, *MONTH, event=event, offset=offset),
                    ch_player.raw_events(ch, s, gid, player, *MONTH, event=event, offset=offset),
                )


@pytest.mark.parametrize("game", ["sdk", "parity"])
@pytest.mark.parametrize("agg", ["value_last", "value_first", "value_common"])
def test_value_columns(ch_games, game, agg):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    metrics = [
        {
            "event": "LEVEL_ANALYSIS" if game == "sdk" else "level_start",
            "agg": agg,
            "of": "LEVEL_NUMBER" if game == "sdk" else "level",
        }
    ]
    for sort in ("last_seen", "metric0", "campaign", "earned", "paid_back"):
        for order in ("asc", "desc"):
            _same(
                _texted(insights.players(s, gid, *MONTH, metrics=metrics, sort=sort, order=order)),
                ch_players.players(ch, s, gid, *MONTH, metrics=metrics, sort=sort, order=order),
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_discovery_import(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(insights.discovery(s, gid), ch_dictionary.discovery(ch, s, gid))
    for options in (ImportOptions(),):
        _same(
            dictionary_import.prepare(s, gid, options), ch_dictionary.prepare(ch, s, gid, options)
        )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_mappings_preview(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    expected = events.mappings(s, gid)
    expected["versions"] = list(map(str, expected["versions"]))
    _same(expected, ch_dictionary.mappings(ch, s, gid))
    for event, definition in s.get_dictionary(gid).items():
        for rule in definition.get("canonical", []):
            _same(
                events.preview(s, gid, event, rule), ch_dictionary.preview(ch, s, gid, event, rule)
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_chips(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(player_chips.options(s, gid), ch_chips.options(ch, s, gid))
    ids = _players(s, gid)
    _same(player_chips.player_values(s, gid, ids), ch_chips.player_values(ch, s, gid, ids))
    for chip in (
        {"kind": "cost", "min": 0},
        {"kind": "paid_back", "min": 0},
        {"kind": "churn_risk", "value": "any"},
    ):
        _same(player_chips.resolved(s, gid, [chip]), ch_chips.resolved(ch, s, gid, [chip]))


def test_setup_routes(ch_games, apps):
    for gid in (ch_games.sdk, ch_games.parity):
        for suffix in ("dictionary/discovery", "dictionary", "standard"):
            a, b = same_answer(apps, f"/v1/games/{gid}/{suffix}")
            _same(a, b)


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_health(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for basis in ("client_ts", "server_ts"):
        _same(s.health(gid, *MONTH, basis), ch_health.health(ch, s, gid, *MONTH, basis))
    answer = ch_health.describe(ch, s)
    row = next(r for r in answer["games"] if r["id"] == gid)
    assert row["file_bytes"] > 0 and row["wal_bytes"] == 0
    assert row["snapshot"]["summary_lag"] == {} and row["table_sizes"]["events"] > 0


def test_live_receipt_cursor(ch_games):
    """Same envelopes, deterministic paging through collisions in a batch's receipt time."""
    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    sqlite = live_tail.tail(s, gid, limit=200)
    actual = ch_setup.tail(ch, s, gid, limit=200)
    assert len(actual["events"]) == len(sqlite["events"]) == 200

    # Equal-time arrivals have event-ID order on ClickHouse, insertion order on SQLite.
    def by_id(answer):
        return {
            r["event_id"]: {k: v for k, v in r.items() if k != "cursor"} for r in answer["events"]
        }

    _same(by_id(sqlite), by_id(actual))
    assert actual["cursor"] < 2**53
    assert ch_setup.tail(ch, s, gid, after=actual["cursor"])["events"] == []
    page = ch_setup.tail(ch, s, gid, after=0, limit=2)
    following = ch_setup.tail(ch, s, gid, after=page["cursor"], limit=2)
    assert page["cursor"] < following["cursor"]
    assert not (
        {r["event_id"] for r in page["events"]} & {r["event_id"] for r in following["events"]}
    )


@pytest.mark.parametrize("scope", ["all", "first_session"])
@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_levels(ch_games, scope, game):
    from avn_analytics import journeys
    from avn_analytics.ch.pages import levels

    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for returners in (False, True):
        _same(
            journeys.level_progress(s, gid, *MONTH, scope=scope, exclude_returners=returners),
            levels.level_progress(ch, s, gid, *MONTH, scope=scope, exclude_returners=returners),
        )
    _same(
        journeys.level_features(s, gid, *MONTH, scope=scope),
        levels.level_features(ch, s, gid, *MONTH, scope=scope),
    )
    table = journeys.level_progress(s, gid, *MONTH, scope=scope)
    numbers = [row["level"] for row in table["levels"]][:4]
    assert numbers
    for level in numbers:
        for group in ("total_drop", "started", "kept_going", "returning"):
            for sort in ("exit_at", "tries"):
                _same(
                    journeys.level_players(
                        s, gid, *MONTH, None, level, group, sort=sort, scope=scope, limit=10
                    ),
                    levels.level_players(
                        ch, s, gid, *MONTH, None, level, group, sort=sort, scope=scope, limit=10
                    ),
                )


def test_levels_filtered(ch_games):
    from avn_analytics import journeys
    from avn_analytics.ch.pages import levels

    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    for chosen in ({"environments": ["production"]}, {"platforms": ["android"]}):
        _same(
            journeys.level_progress(s, gid, *MONTH, chosen),
            levels.level_progress(ch, s, gid, *MONTH, chosen),
        )
