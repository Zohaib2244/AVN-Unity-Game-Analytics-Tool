"""Wave A pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Each page's ClickHouse function is asked the same question as today's SQLite function over the
test games (tests/conftest.py ch_games: tests/parity.py's edge-case game and the SDK-shaped game),
and the routes are asked through two admin apps, one per AVN_READS value (tests/ch_pages.py).
Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and a test pins it.
"""

import json
from datetime import datetime, timedelta

import pytest
from ch_pages import both_apps, differences, same_answer
from parity import FILTERS, ranges
from synthetic import ANCHOR
from test_ch_filters import _segment_filters

from avn_analytics import ingest_meter, insights, website
from avn_analytics.ch.pages import summary as ch_summary
from avn_analytics.models import timestamp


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


# --- Game overview ----------------------------------------------------------------------------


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


CASES = list(_cases())
CASE_IDS = [f"{game}-{window}-{label}" for game, window, _, _, label in CASES]


def _settled(answer):
    """The overview with DIFFERENCES.md's two overview entries applied: rows that tie in a
    breakdown or in the busiest events ordered by value (last first), and an envelope value an
    old row stored as a number (`"app_version": 7`) shown as its text."""
    answer = json.loads(json.dumps(answer))
    legacy = []
    for rows in answer["breakdowns"].values():
        for row in rows:
            if not isinstance(row["value"], str):
                legacy.append(row["value"])
                row["value"] = json.dumps(row["value"])
        rows.sort(key=lambda row: row["value"], reverse=True)
        rows.sort(key=lambda row: (-row["players"], -row["events"]))
    answer["top_events"].sort(key=lambda row: row["name"], reverse=True)
    answer["top_events"].sort(key=lambda row: -row["events"])
    return answer, legacy


@pytest.mark.parametrize("offset", [0, 330])
@pytest.mark.parametrize(("game", "window", "start", "end", "label"), CASES, ids=CASE_IDS)
def test_overview_matches(ch_games, game, window, start, end, label, offset):
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    chosen = FILTERS[label]
    expected = insights.summary(storage, game_id, start, end, chosen, offset)
    actual = ch_summary.summary(ch_games.clickhouse, storage, game_id, start, end, chosen, offset)
    (expected, legacy), (actual, unchanged) = _settled(expected), _settled(actual)
    assert not differences(expected, actual)
    assert not unchanged
    # Only the parity game's old row sends a version as a number (DIFFERENCES.md).
    assert set(legacy) <= {7} and (not legacy or game == "parity")
    assert expected["events"] or label == "builds"


def test_overview_route(ch_games, apps):
    path = f"/v1/games/{ch_games.parity}/insights/summary"
    params = {"start": "2026-09-01", "end": "2026-09-29", "tz_offset": -300}
    sqlite, reads = same_answer(apps, path, **params, exclude_environments="editor")
    assert not differences(_settled(sqlite)[0], _settled(reads)[0])
    assert sqlite["events"]


# Segments and Players-page chips (tests/test_ch_filters.py) on the SDK game's month.
SEGMENTED = [
    ("segment", "media source"),
    ("segment", "never"),
    ("chip", "earned"),
    ("chip", "event param"),
    ("chip", "two chips"),
]
MONTH = (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR + timedelta(days=1)))


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_overview_with_segments_matches(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    expected = insights.summary(storage, ch_games.sdk, *MONTH, chosen, 60)
    actual = ch_summary.summary(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, 60)
    assert not differences(_settled(expected)[0], _settled(actual)[0])
    assert expected["events"]
