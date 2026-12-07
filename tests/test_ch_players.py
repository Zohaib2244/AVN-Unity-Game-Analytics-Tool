"""ch/players.py gives the lifetime rows player_lifetime.py keeps, for every player.

The SQLite rows are built by the summary itself (player_lifetime.SUMMARY.refresh, in chunks, so
they are the kept answer the readers use), then compared with the ClickHouse grouped queries.
Money is compared at USD micro, as every reader compares it (segments.money): a sum added in
another order may differ in its last binary digit.
"""

from collections import defaultdict
from datetime import date

import pytest
from golden import golden

from avn_analytics import player_lifetime
from avn_analytics.ch import filters, players
from avn_analytics.rules import sql_text
from avn_analytics.segments import money

MONEY = ("ad_revenue", "banner_revenue", "earned")


def _us(moment):
    return None if moment is None else filters.micros(moment)


@pytest.fixture(scope="module", params=["sdk", "parity"])
def game(request, ch_games):
    game_id = getattr(ch_games, request.param)
    storage = ch_games.storage
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        player_lifetime.SUMMARY.refresh(connection, max_rows=900, chunk_rows=300)
        player_lifetime.SUMMARY.refresh(connection)
        assert player_lifetime.current(connection) is not None
    return game_id


def _sqlite(storage, game_id, sql):
    with storage.connect(storage.game_path(game_id)) as connection:
        return [dict(row) for row in connection.execute(sql)]


def _kept_summary(storage, game):
    ids = {
        row["id"]: row["event_id"]
        for row in _sqlite(storage, game, "SELECT id, event_id FROM analytics_facts")
    }
    expected = {}
    for row in _sqlite(storage, game, "SELECT * FROM player_summary"):
        expected[row["player"]] = {
            "first_time": row["first_us"],
            "last_time": row["last_us"],
            "first_server_time": row["first_server_us"],
            "last_server_time": row["last_server_us"],
            "events": row["events"],
            "opens": row["opens"],
            "open_time": row["open_us"],
            "open_event": ids.get(row["open_id"]),
            **{f"open_{name}": row[f"open_{name}"] for name in players.OPEN_FIELDS},
            "installs": row["installs"],
            "install_time": row["install_us"],
            "install_event": ids.get(row["install_id"]),
            **{name: sql_text(row[name]) for name, _ in players.INSTALL_FIELDS},
            "campaign_max": sql_text(row["campaign_max"]),
            **{name: money(row[name]) for name in MONEY},
            "started_level": row["started_level"],
            "completed_level": row["completed_level"],
            "purchases": row["purchases"],
            "purchase_time": row["purchase_us"],
            "iap_clicked": row["iap_clicked"],
            "ad_shows": row["ad_shows"],
        }
    return expected


def test_lifetime_summary_matches_the_kept_rows(ch_games, game):
    expected = golden(lambda: _kept_summary(ch_games.storage, game))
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


def _kept_days(storage, game):
    expected = defaultdict(
        lambda: {
            "first_time": None,
            "events": 0,
            "starts": 0,
            "start_first_time": None,
            "start_last_time": None,
            "start_hours": 0,
            "ad_revenue": 0.0,
            "banner_revenue": 0.0,
            "purchases": 0,
            "ad_shows": 0,
        }
    )
    for row in _sqlite(storage, game, "SELECT * FROM player_days"):
        key = (
            row["player"],
            date.fromordinal(row["day"] + player_lifetime.ORDINAL_EPOCH),
            *(sql_text(row[name]) for name in players.DAY_KEYS[2:]),
            row["session_id"],
        )
        item = expected[key]
        item["first_time"] = min(filter(None, (item["first_time"], row["first_us"])))
        for name in ("events", "starts", "purchases", "ad_shows"):
            item[name] += row[name]
        for name in ("ad_revenue", "banner_revenue"):
            item[name] += row[name]
        if row["start_first_us"] is not None:
            item["start_first_time"] = min(
                filter(None, (item["start_first_time"], row["start_first_us"]))
            )
            item["start_last_time"] = max(
                filter(None, (item["start_last_time"], row["start_last_us"]))
            )
        item["start_hours"] |= row["start_hours"]
    for item in expected.values():
        for name in ("ad_revenue", "banner_revenue"):
            item[name] = money(item[name])
    return dict(expected)


def test_day_rows_match_the_kept_rows(ch_games, game):
    expected = golden(lambda: _kept_days(ch_games.storage, game))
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
    expected = golden(
        lambda: {
            (row["player"], row["src"], row["state"], row["param"], row["value"])
            for row in _sqlite(ch_games.storage, game, "SELECT * FROM player_values")
        }
    )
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

    storage = ch_games.storage
    start, end = timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1))
    expected = golden(lambda: _kept_cohort(storage, game, start, end, chosen))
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


def _kept_cohort(storage, game, start, end, chosen):
    from avn_analytics import insights, player_reads

    with storage.connect(storage.game_path(game)) as connection:
        source = insights.read_source(storage, connection)
        with player_lifetime.reading(connection, storage.settings) as view:
            assert view is not None
            assert player_reads.first_open_cohort(
                connection, view, source, start, end, chosen, None
            )
            return {
                row["pid"]: (
                    row["cday"],
                    row["first_us"],
                    row["country"],
                    row["platform"],
                    row["app_version"],
                )
                for row in connection.execute("SELECT * FROM temp.cohort_base")
            }
