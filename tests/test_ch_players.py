"""ch/players.py gives the lifetime rows the SQLite summary kept, for every player.

The expected rows (tests/golden) are the kept rows the SQLite readers used, built in chunks by
that summary. Money is compared at USD micro, as every reader compares it (segments.money): a sum
added in another order may differ in its last binary digit.
"""


import pytest
from golden import golden

from avn_analytics.ch import filters, players
from avn_analytics.segments import money

MONEY = ("ad_revenue", "banner_revenue", "earned")


def _us(moment):
    return None if moment is None else filters.micros(moment)


@pytest.fixture(scope="module", params=["sdk", "parity"])
def game(request, ch_games):
    return getattr(ch_games, request.param)


def test_lifetime_summary_matches_the_kept_rows(ch_games, game):
    expected = golden()
    b = filters.Binder()
    actual = {}
    for row in ch_games.clickhouse.read(players.summary_sql(b, game), b.values).result_rows:
        item = dict(zip(players.SUMMARY_COLUMNS, row, strict=True))
        player = item.pop("player")
        for name in (
            "first_time",
            "last_time",
            "first_server_time",
            "last_server_time",
            "open_time",
            "install_time",
            "purchase_time",
        ):
            item[name] = _us(item[name])
        for name in MONEY:
            item[name] = money(item[name])
        actual[player] = item
    assert len(expected) > 40
    assert set(actual) == set(expected)
    for player, item in expected.items():
        assert actual[player] == item, player


def test_summary_of_some_players(ch_games, game):
    b = filters.Binder()
    everyone = [
        row[0]
        for row in ch_games.clickhouse.read(
            f"SELECT DISTINCT player FROM events WHERE game_id = {b.game(game)} AND player != ''"
            " ORDER BY player LIMIT 5",
            b.values,
        ).result_rows
    ]
    found = players.summary(ch_games.clickhouse, game, everyone[:3])
    assert sorted(found) == everyone[:3]


def test_day_rows_match_the_kept_rows(ch_games, game):
    expected = golden()
    b = filters.Binder()
    actual = {}
    for row in ch_games.clickhouse.read(players.days_sql(b, game), b.values).result_rows:
        item = dict(zip(players.DAY_COLUMNS, row, strict=True))
        key = tuple(item.pop(name) for name in players.DAY_KEYS) + (item.pop("session_id"),)
        for name in ("first_time", "start_first_time", "start_last_time"):
            item[name] = _us(item[name])
        for name in ("ad_revenue", "banner_revenue"):
            item[name] = money(item[name])
        actual[key] = item
    assert set(actual) == set(expected)
    for key, item in expected.items():
        assert actual[key] == item, key


def test_values_match_the_kept_rows(ch_games, game):
    expected = golden()
    b = filters.Binder()
    actual = set(ch_games.clickhouse.read(players.values_sql(b, game), b.values).result_rows)
    assert actual == expected


COHORT_FILTERS = (
    {},
    {"exclude_environments": ["editor", "development", "test", "debug"]},
    {"countries": ["US", "unknown"], "platforms": ["android"]},
    {"app_versions": ["1.0.0", "1.1.0", "1.3.0", "1.1", "1.7"]},
)


@pytest.mark.parametrize("chosen", COHORT_FILTERS)
def test_first_open_cohort_matches(ch_games, game, chosen):
    from datetime import timedelta

    from synthetic import ANCHOR

    from avn_analytics.models import timestamp

    start, end = timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))
    expected = golden()
    b = filters.Binder()
    rows = ch_games.clickhouse.read(
        players.first_open_cohort_sql(b, game, start, end, chosen), b.values
    ).result_rows
    actual = {
        pid: (day.isoformat(), _us(first), country, platform, version)
        for pid, day, first, country, platform, version in rows
    }
    assert expected
    assert actual == expected


