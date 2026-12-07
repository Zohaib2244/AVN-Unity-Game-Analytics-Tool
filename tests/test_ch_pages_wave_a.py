"""Wave A pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Each page's ClickHouse function is asked the same question as today's SQLite function over the
test games (tests/conftest.py ch_games: tests/parity.py's edge-case game and the SDK-shaped game),
and the routes are asked through two admin apps, one per AVN_READS value (tests/ch_pages.py).
Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and a test pins it.
"""

from datetime import datetime, timedelta

import pytest
from ch_pages import both_apps, same_answer
from synthetic import ANCHOR

from avn_analytics import ingest_meter, website


@pytest.fixture(scope="module")
def apps(ch_games):
    with both_apps(ch_games) as clients:
        sqlite, reads = clients
        assert sqlite.app.state.clickhouse is not None  # it reads SQLite all the same
        assert reads.app.state.clickhouse is not None
        yield clients


def _frozen(moment):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)

    return Frozen


# --- Games list -------------------------------------------------------------------------------


@pytest.mark.parametrize("offset", [0, 330, -480])
@pytest.mark.parametrize(
    "now", [ANCHOR - timedelta(hours=3), ANCHOR + timedelta(hours=20), None], ids=str
)
def test_games_list_totals_match(ch_games, monkeypatch, offset, now):
    if now is not None:
        monkeypatch.setattr(website, "datetime", _frozen(now))
    storage = ch_games.storage
    visible = {ch_games.parity, ch_games.sdk}
    expected = website.overview(storage, visible, offset)
    actual = website.overview(storage, visible, offset, clickhouse=ch_games.clickhouse)
    assert actual == expected
    if now is not None and now < ANCHOR:
        assert expected["dau_today"] and expected["games"][0]["dau_yesterday"]


def test_games_list_without_totals_or_games(ch_games):
    storage = ch_games.storage
    for visible, totals in (({ch_games.parity}, False), (set(), True)):
        expected = website.overview(storage, visible, 0, totals=totals)
        actual = website.overview(
            storage, visible, 0, totals=totals, clickhouse=ch_games.clickhouse
        )
        assert actual == expected


def test_games_list_route(apps):
    sqlite, reads = same_answer(apps, "/v1/overview", tz_offset=60)
    assert reads == sqlite
    assert sqlite["events"]


# --- Live ingest meter ------------------------------------------------------------------------


def _last_receipt(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        last = connection.execute("SELECT max(server_ts) FROM events").fetchone()[0]
    return datetime.fromisoformat(last)


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize("later", [timedelta(minutes=1), timedelta(minutes=50), timedelta(days=2)])
def test_live_meter_matches(ch_games, game, later):
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    now = _last_receipt(storage, game_id) + later
    expected = ingest_meter.ingest_meter(storage, game_id, now)
    actual = ingest_meter.ingest_meter(storage, game_id, now, clickhouse=ch_games.clickhouse)
    assert actual == expected
    if later < timedelta(minutes=5):
        assert expected["recent_events"] and expected["versions"]


def test_live_meter_routes(ch_games, apps):
    game = ch_games.sdk
    sqlite, reads = same_answer(apps, f"/v1/games/{game}/health/live")
    for answer in (sqlite, reads):
        answer.pop("now")
    assert reads == sqlite
    sqlite, reads = same_answer(apps, "/v1/health/live", games=[game, ch_games.parity])
    for answers in (sqlite, reads):
        for answer in answers.values():
            answer.pop("now")
    assert reads == sqlite and set(reads) == {game, ch_games.parity}
