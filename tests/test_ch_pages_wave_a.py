"""Wave A pages (PLAN.md phase 5) answer the same from ClickHouse as from SQLite.

Each page's ClickHouse function is asked the same question as today's SQLite function over the
test games (tests/conftest.py ch_games: tests/parity.py's edge-case game and the SDK-shaped game),
and the routes are asked through two admin apps, one per AVN_READS value (tests/ch_pages.py).
Where the answers differ on purpose, docs/clickhouse/DIFFERENCES.md says why and a test pins it.
"""

import json
from datetime import datetime, timedelta

import fixed_clock
import pytest
from ch_pages import AUTH, both_apps, differences, same_answer
from golden import golden
from parity import FILTERS, ranges
from synthetic import ANCHOR
from test_ch_filters import _segment_filters

from avn_analytics import (
    churn_risk,
    ingest_meter,
    insights,
    segment_performance,
    session_report,
    session_state,
    website,
)
from avn_analytics.ch.pages import churn as ch_churn
from avn_analytics.ch.pages import performance as ch_performance
from avn_analytics.ch.pages import sessions as ch_sessions
from avn_analytics.ch.pages import summary as ch_summary
from avn_analytics.models import timestamp


@pytest.fixture(scope="module")
def apps(ch_games):
    with both_apps(ch_games) as clients:
        sqlite, reads = clients
        assert sqlite.app.state.clickhouse is not None  # it reads SQLite all the same
        assert reads.app.state.clickhouse is not None
        yield clients


def _register(storage, game):
    """A test game, in the shared games' workspace: the admin app puts games without one into the
    default workspace only when it starts, so a game added after a module's apps started would
    otherwise be invisible to them ("Game not found")."""
    workspaces = {
        row["workspace_id"] for row in storage.list_games() if row["workspace_id"] is not None
    }
    workspace = next(iter(workspaces)) if len(workspaces) == 1 else None
    return storage.register_game(game, workspace)["id"]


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
    expected = golden(lambda: website.overview(storage, visible, offset))
    actual = website.overview(storage, visible, offset, clickhouse=ch_games.clickhouse)
    assert actual == expected
    if now is not None and now < ANCHOR:
        assert expected["dau_today"] and expected["games"][0]["dau_yesterday"]


def test_games_list_without_totals_or_games(ch_games):
    storage = ch_games.storage
    for visible, totals in (({ch_games.parity}, False), (set(), True)):
        expected = golden(lambda: website.overview(storage, visible, 0, totals=totals))
        actual = website.overview(
            storage, visible, 0, totals=totals, clickhouse=ch_games.clickhouse
        )
        assert actual == expected


def test_games_list_route(apps):
    sqlite, reads = same_answer(apps, "/v1/overview", tz_offset=60)
    assert _overview_settled(reads) == _overview_settled(sqlite)
    assert sqlite["events"]


def _overview_settled(answer):
    """The games list without the workspace ID (made anew for every test run)."""
    return {
        **{key: value for key, value in answer.items() if key != "workspace"},
        "games": [
            {key: value for key, value in game.items() if key != "workspace_id"}
            for game in answer["games"]
        ],
    }


# --- Live ingest meter ------------------------------------------------------------------------


def _last_receipt(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        last = connection.execute("SELECT max(server_ts) FROM events").fetchone()[0]
    return datetime.fromisoformat(last)


@pytest.mark.parametrize("game", ["parity", "sdk"])
@pytest.mark.parametrize("later", [timedelta(minutes=1), timedelta(minutes=50), timedelta(days=2)])
def test_live_meter_matches(ch_games, game, later):
    storage, game_id = ch_games.storage, getattr(ch_games, game)
    now = golden(lambda: _last_receipt(storage, game_id)) + later
    expected = golden(lambda: ingest_meter.ingest_meter(storage, game_id, now))
    actual = ingest_meter.ingest_meter(storage, game_id, now, clickhouse=ch_games.clickhouse)
    assert actual == expected
    if later < timedelta(minutes=5):
        assert expected["recent_events"] and expected["versions"]


def test_live_meter_routes(ch_games, apps, monkeypatch):
    monkeypatch.setattr(
        ingest_meter, "datetime", _frozen(fixed_clock.RECEIVED + timedelta(minutes=2))
    )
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
    expected = golden(lambda: insights.summary(storage, game_id, start, end, chosen, offset))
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
    expected = golden(lambda: insights.summary(storage, ch_games.sdk, *MONTH, chosen, 60))
    actual = ch_summary.summary(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, 60)
    assert not differences(_settled(expected)[0], _settled(actual)[0])
    assert expected["events"]


# --- Sessions ---------------------------------------------------------------------------------

SESSION_CASES = [
    case for case in CASES if case[4] in ("none", "hide_test", "version", "country", "builds")
]


@pytest.mark.parametrize("offset", [0, -480])
@pytest.mark.parametrize(
    ("game", "window", "start", "end", "label"),
    SESSION_CASES,
    ids=[f"{game}-{window}-{label}" for game, window, _, _, label in SESSION_CASES],
)
def test_sessions_page_matches(ch_games, monkeypatch, game, window, start, end, label, offset):
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR + timedelta(minutes=10))
    storage, game_id, chosen = ch_games.storage, getattr(ch_games, game), FILTERS[label]
    expected = golden(lambda: session_report.report(storage, game_id, start, end, chosen, offset))
    actual = ch_sessions.report(ch_games.clickhouse, storage, game_id, start, end, chosen, offset)
    assert not differences(expected, actual)
    assert expected["sessions"] or label == "builds"
    assert expected["quality"] or label == "builds"


def _runs_settled(answer):
    """The Sessions page with previous runs that tie (as many launches) ordered by reason, and ad
    formats that tie by name: under a segment SQLite met them in another order (DIFFERENCES.md,
    "Ties in replay order")."""
    answer = json.loads(json.dumps(answer))
    runs = answer["previous_runs"]
    runs["rows"].sort(key=lambda row: (-row["launches"], row["reason"], str(row["importance"])))
    launches = {}
    for row in runs["rows"]:
        for name, count in row["ads"].items():
            launches[name] = launches.get(name, 0) + count
    runs["formats"].sort(key=lambda name: (-launches[name], name))
    return answer


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_sessions_page_with_segments_matches(ch_games, monkeypatch, kind, key):
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR + timedelta(minutes=10))
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    expected = golden(lambda: session_report.report(storage, ch_games.sdk, *MONTH, chosen, 0))
    actual = ch_sessions.report(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, 0)
    assert not differences(_runs_settled(expected), _runs_settled(actual))


def test_sessions_route(ch_games, apps, monkeypatch):
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR + timedelta(minutes=10))
    for game in (ch_games.sdk, ch_games.parity):
        path = f"/v1/games/{game}/insights/sessions"
        sqlite, reads = same_answer(apps, path, start="2026-09-10", end="2026-09-29")
        assert not differences(sqlite, reads)
        assert sqlite["sessions"]


def _delivered_batches(now):
    """Sessions sent the four delivery ways from two platforms and versions, received now: ends
    that arrive late, a session still open, one without an end, a launch after a background exit."""
    counter = iter(range(1, 10_000))

    def event(session, device, name, minutes, params=None, version="2.0", platform="android"):
        return {
            "event_id": f"00000000-0000-4000-a000-{next(counter):012d}",
            "device_id": device,
            "session_id": session,
            "app_version": version,
            "build": "200",
            "platform": platform,
            "environment": "production",
            "name": name,
            "params": params or {},
            "client_ts": timestamp(now - timedelta(minutes=minutes)),
        }

    timeout = {"session_timeout_seconds": 600, "seq": 1}
    end = {"end_reason": "quit", "duration_seconds": 40, "seq": 9}
    return [
        (
            "app",
            [
                event("d-1", "p-1", "session_start", 90, timeout),
                event("d-1", "p-1", "level_start", 89, {"level": 1, "seq": 2}),
            ],
        ),
        ("quit", [event("d-1", "p-1", "session_end", 88, end)]),
        (
            "pause",
            [
                event("d-2", "p-2", "session_start", 300, timeout, "1.0", "ios"),
                event("d-2", "p-2", "session_end", 296, end, "1.0", "ios"),
            ],
        ),
        (
            "worker",
            [
                event("d-3", "p-1", "session_start", 3000, timeout),
                event("d-3", "p-1", "session_end", 2990, end),
                event("d-4", "p-3", "session_start", 2000, timeout, "1.0", "ios"),
            ],
        ),
        (
            None,
            [
                event(
                    "d-5",
                    "p-3",
                    "APP_ANALYSIS",
                    5,
                    {
                        "STATE": "Launch",
                        "PREV_EXIT": "Background",
                        "PREV_EXIT_REASON": "LowMemory",
                        "PREV_EXIT_AD": "None",
                    },
                ),
                event("d-5", "p-3", "session_start", 4, timeout, "1.0", "ios"),
            ],
        ),
        (
            "app",
            [
                event("d-6", "p-2", "session_start", 3, timeout, "2.0", "ios"),
                event("d-6", "p-2", "level_start", 2, {"level": 4, "seq": 2}, "2.0", "ios"),
            ],
        ),
    ]


# When the delivered game's batches were sent (fixed, so the frozen answers stay true).
DELIVERED_AT = ANCHOR + timedelta(days=20, hours=7, minutes=13)


@pytest.fixture(scope="module")
def delivered(ch_games):
    """A game whose batches came the four delivery ways (one sent twice, one refused)."""
    from ch_load import load_game

    from avn_analytics.models import Batch, GameCreate

    storage = ch_games.storage
    game_id = _register(
        storage, GameCreate(name="Delivered", bundle_id="com.avn.chdelivered", platform="android")
    )
    now = DELIVERED_AT
    batches = _delivered_batches(now)
    clock = storage.fixed_clock
    clock.floor = now  # every batch sent now (tests/fixed_clock.py)
    try:
        for delivery, events in [*batches, batches[2]]:
            storage.ingest(game_id, Batch.model_validate({"events": events}), "US", delivery)
        storage.record_rejected(game_id, "android", "2.0", "app")
    finally:
        clock.floor = fixed_clock.RECEIVED
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id, now


@pytest.mark.parametrize(
    "chosen",
    [{}, {"platforms": ["ios"]}, {"exclude_app_versions": ["1.0"]}, {"countries": ["US"]}],
    ids=["none", "ios", "not-1.0", "country"],
)
@pytest.mark.parametrize("later", [timedelta(minutes=1), timedelta(hours=3)])
def test_sessions_delivery_and_quality_match(ch_games, delivered, monkeypatch, chosen, later):
    game_id, now = delivered
    monkeypatch.setattr(session_state, "clock", lambda: now + later)
    storage = ch_games.storage
    start, end = timestamp(now - timedelta(days=2)), timestamp(now + timedelta(days=1))
    expected = golden(lambda: session_report.report(storage, game_id, start, end, chosen, 0))
    actual = ch_sessions.report(ch_games.clickhouse, storage, game_id, start, end, chosen, 0)
    assert not differences(expected, actual)
    assert expected["quality"] and expected["delivery"]
    assert expected["ingest_counts_available"] == ("countries" not in chosen)
    if not chosen:
        assert {row["delivery"] for row in expected["delivery"]} == {
            "app",
            "quit",
            "pause",
            "worker",
        }
        assert sum(row["rejected"] for row in expected["quality"]) == 1
        assert sum(row["duplicate_percent"] or 0 for row in expected["quality"])


# --- Performance (where it breaks) ------------------------------------------------------------


@pytest.mark.parametrize("min_sample", [segment_performance.MIN_SAMPLE, 1])
@pytest.mark.parametrize(("game", "window", "start", "end", "label"), CASES, ids=CASE_IDS)
def test_performance_matches(ch_games, game, window, start, end, label, min_sample):
    storage, game_id, chosen = ch_games.storage, getattr(ch_games, game), FILTERS[label]
    expected = golden(
        lambda: segment_performance.report(storage, game_id, start, end, chosen, min_sample)
    )
    actual = ch_performance.report(
        ch_games.clickhouse, storage, game_id, start, end, chosen, min_sample
    )
    assert not differences(expected, actual)
    if game == "sdk":
        assert expected["available"] and expected["everyone"]["launches"]
        assert any(block["available"] for block in expected["dimensions"].values())


@pytest.mark.parametrize(("kind", "key"), SEGMENTED)
def test_performance_with_segments_matches(ch_games, kind, key):
    storage, chosen = ch_games.storage, _segment_filters(kind, key)
    expected = golden(lambda: segment_performance.report(storage, ch_games.sdk, *MONTH, chosen, 1))
    actual = ch_performance.report(ch_games.clickhouse, storage, ch_games.sdk, *MONTH, chosen, 1)
    assert not differences(expected, actual)


def test_performance_route(ch_games, apps):
    for game in (ch_games.sdk, ch_games.parity):
        path = f"/v1/games/{game}/insights/performance"
        sqlite, reads = same_answer(apps, path, start="2026-09-01", end="2026-09-29")
        assert not differences(sqlite, reads)


def _device_batches():
    """30 players on two phones: the low-tier one (12 players) crashes and fails to show ads. Some
    snapshots test the rules: a newer snapshot without TIER, a later non-snapshot state, a
    snapshot without STATE, RAM sent as text, an OS version sent as a number."""
    counter = iter(range(1, 100_000))
    batches = []
    for number in range(30):
        low = number < 12
        device = f"dev-{number:02d}"
        session = f"s-{number:02d}"

        def event(name, minutes, params, device=device, session=session, number=number):
            return {
                "event_id": f"00000000-0000-4000-b000-{next(counter):012d}",
                "device_id": device,
                "session_id": session,
                "app_version": "3.0" if number % 3 else "3.1",
                "build": "300",
                "platform": "android",
                "environment": "production",
                "name": name,
                "params": params,
                "client_ts": timestamp(ANCHOR - timedelta(days=3, minutes=minutes - number)),
            }

        model = {"device_model": "Redmi 9A" if low else "Pixel 7"}
        model["os_version"] = 11 if number % 5 == 0 else ("Android 11" if low else "Android 14")
        snapshot = {"STATE": "Snapshot", "TIER": "Low" if low else "HIGH"}
        snapshot["RAM_MB"] = 2048 if low else ("8192" if number % 2 else 6144)
        events = [
            event("DEVICE_ANALYSIS", 900, snapshot),
            event("session_start", 600, model),
            event("APP_ANALYSIS", 500, {"STATE": "Launch"}),
        ]
        if number % 7 == 0:
            events.append(event("DEVICE_ANALYSIS", 590, {"STATE": "Snapshot", "RAM_MB": 4096}))
        if number % 4 == 1:
            events.append(event("DEVICE_ANALYSIS", 580, {"STATE": "Changed", "TIER": "mid"}))
        if number % 6 == 2:
            events.append(event("DEVICE_ANALYSIS", 570, {"TIER": "medium", "RAM_MB": 3500}))
        for step in range(4):
            reason = "Crash" if low and step % 2 else ("Anr" if low and step == 2 else "")
            launch = {"STATE": "Launch", "PREV_EXIT": "Killed"}
            if reason or step:
                launch["PREV_EXIT_REASON"] = reason or "UserRequested"
            events.append(event("APP_ANALYSIS", 400 - step * 50, launch))
            for ad in range(3):
                state = "Failed" if low and ad != 1 else "Show"
                events.append(
                    event("AD_ANALYSIS", 390 - step * 50 - ad, {"STATE": state, "FORMAT": "Banner"})
                )
            events.append(event("AD_ANALYSIS", 380 - step * 50, {"STATE": "Blocked"}))
        batches.append(events)
    return batches


@pytest.fixture(scope="module")
def devices(ch_games):
    from ch_load import load_game

    from avn_analytics.models import Batch, GameCreate

    storage = ch_games.storage
    game_id = _register(
        storage, GameCreate(name="Devices", bundle_id="com.avn.chdevices", platform="android")
    )
    for events in _device_batches():
        storage.ingest(game_id, Batch.model_validate({"events": events}), "IN")
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id


@pytest.mark.parametrize("min_sample", [segment_performance.MIN_SAMPLE, 1])
@pytest.mark.parametrize(
    "chosen", [{}, {"app_versions": ["3.0"]}, {"exclude_environments": ["editor"]}], ids=str
)
def test_performance_device_groups_match(ch_games, devices, chosen, min_sample):
    storage = ch_games.storage
    expected = golden(
        lambda: segment_performance.report(storage, devices, *MONTH, chosen, min_sample)
    )
    actual = ch_performance.report(
        ch_games.clickhouse, storage, devices, *MONTH, chosen, min_sample
    )
    # An OS version sent as a number is shown as its text (DIFFERENCES.md).
    numbers = [row for row in expected["dimensions"]["os_version"]["rows"] if row["value"] == 11]
    assert len(numbers) == 1
    for row in numbers:
        row["value"] = "11"
    assert not differences(expected, actual)
    dimensions = expected["dimensions"]
    assert all(dimensions[name]["available"] for name in segment_performance.DIMENSIONS)
    assert {row["value"] for row in dimensions["device_tier"]["rows"]} >= {"low", "high"}
    if min_sample == 1 and "app_versions" not in chosen:  # 3.0 alone has too few low phones
        assert expected["findings"]


# --- Churn risk -------------------------------------------------------------------------------


def _churn_batches():
    """Players whose session-start days give every state: steady, slipping, gone, long gone, too
    new, medians of an even number of gaps, ties in days played and ratio, and a test build."""
    counter = iter(range(1, 100_000))
    plans = {
        "steady": [40, 38, 36, 34, 2, 0],
        "slip-a": [30, 28, 26, 24, 22, 20, 14],
        "slip-b": [31, 29, 27, 25, 23, 21, 15],
        "slip-even": [20, 19, 17, 16, 10],
        "gone": [60, 59, 58, 57, 40],
        "gone-tie": [61, 60, 59, 58, 41],
        "long": [140, 139, 138, 100],
        "new": [3, 1],
        "every-day": [12, 11, 10, 9, 8, 7, 6, 5],
        "editor": [50, 49, 48, 30],
    }
    batches = []
    for player, days in plans.items():
        events = []
        for number, day in enumerate(days):
            for name, params in (("session_start", {}), ("level_start", {"level": number})):
                events.append(
                    {
                        "event_id": f"00000000-0000-4000-c000-{next(counter):012d}",
                        "device_id": f"churn-{player}",
                        "session_id": f"{player}-{number}",
                        "app_version": "4.0",
                        "build": "400",
                        "platform": "editor" if player == "editor" else "android",
                        "name": name,
                        "params": params,
                        "client_ts": timestamp(ANCHOR - timedelta(days=day, hours=number % 5)),
                    }
                )
        batches.append(events)
    return batches


@pytest.fixture(scope="module")
def churned(ch_games):
    from ch_load import load_game

    from avn_analytics.models import Batch, GameCreate

    storage = ch_games.storage
    game_id = _register(
        storage, GameCreate(name="Churned", bundle_id="com.avn.chchurned", platform="android")
    )
    for events in _churn_batches():
        storage.ingest(game_id, Batch.model_validate({"events": events}), "DE")
    load_game(ch_games.clickhouse, storage, game_id)
    return game_id


def _churn_game(ch_games, churned, game):
    return churned if game == "churned" else getattr(ch_games, game)


@pytest.mark.parametrize("everything", [False, True])
@pytest.mark.parametrize("limit", [1, 3, 100])
@pytest.mark.parametrize("which", churn_risk.CHOICES)
@pytest.mark.parametrize("game", ["churned", "sdk", "parity"])
def test_churn_risk_matches(ch_games, churned, game, which, limit, everything):
    storage, game_id = ch_games.storage, _churn_game(ch_games, churned, game)
    expected = golden(lambda: churn_risk.at_risk(storage, game_id, which, limit, everything))
    actual = ch_churn.at_risk(ch_games.clickhouse, storage, game_id, which, limit, everything)
    assert not differences(expected, actual)
    if game == "churned":
        counts = expected["counts"]
        assert all(counts[state] for state in ("steady", "slipping", "gone", "long_gone"))
        assert counts["too_new"] and expected["players"]


def test_churn_risk_without_sessions(ch_games, delivered):
    """A game whose players never played on three days: both say why there is no list."""
    game_id, _ = delivered
    expected = golden(lambda: churn_risk.at_risk(ch_games.storage, game_id))
    assert not expected["available"]
    assert ch_churn.at_risk(ch_games.clickhouse, ch_games.storage, game_id) == expected


def _first_players(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT coalesce(json_extract(payload, '$.user_id'),"
                " json_extract(payload, '$.device_id')) FROM events ORDER BY 1 LIMIT 40"
            )
        ]


@pytest.mark.parametrize("game", ["churned", "sdk", "parity"])
def test_churn_first_day_reads_match(ch_games, churned, game):
    """The reads behind the first-day notes, asked directly (the test games are too small for
    the Who stays analysis to name a behaviour, so the page itself doesn't reach them)."""
    storage, game_id = ch_games.storage, _churn_game(ch_games, churned, game)
    assert ch_churn._last_day(ch_games.clickhouse, game_id) == golden(
        lambda: churn_risk._last_day(storage, game_id)
    )
    players = golden(lambda: _first_players(storage, game_id))
    keys = ["session_start", "level_start", "APP_ANALYSIS Launch", "AD_ANALYSIS Show", "x"]
    expected = golden(
        lambda: churn_risk._first_day_keys(storage, game_id, [*players, "nobody"], keys)
    )
    assert expected
    actual = ch_churn._first_day_keys(ch_games.clickhouse, game_id, [*players, "nobody"], keys)
    assert actual == expected


def test_churn_risk_routes(ch_games, churned, apps):
    for game in (churned, ch_games.sdk):
        path = f"/v1/games/{game}/insights/churn-risk"
        sqlite, reads = same_answer(apps, path, state="any", limit=50)
        assert not differences(sqlite, reads)
        texts = [
            client.get(f"{path}/export", params={"state": "slipping"}, headers=AUTH)
            for client in apps
        ]
        assert texts[0].status_code == texts[1].status_code == 200
        assert golden(lambda: texts[0].text) == texts[1].text
