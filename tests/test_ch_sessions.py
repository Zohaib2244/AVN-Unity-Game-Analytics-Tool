"""ch/sessions.py works out every session exactly as session_state / session_report do."""

from datetime import UTC, timedelta

import pytest
from ch_load import load_game
from golden import golden
from parity import FILTERS, HIDE_TEST, ranges
from synthetic import ANCHOR

from avn_analytics import insights, session_report, session_state
from avn_analytics.ch import sessions
from avn_analytics.models import Batch, GameCreate, timestamp

NOW = ANCHOR + timedelta(minutes=10)
LATER = ANCHOR + timedelta(days=3)


def _stamp(minutes):
    return timestamp(ANCHOR - timedelta(minutes=minutes))


def _crafted_batches():
    """Sessions with every rule of SessionState in play: several ends, seq numbers, returns from
    the background longer and shorter than the timeout, final and background end reasons."""
    counter = iter(range(1, 10_000))

    def event(session, name, minutes, params=None, **fields):
        return {
            "event_id": f"00000000-0000-4000-9000-{next(counter):012d}",
            "device_id": fields.pop("device", "crafted-1"),
            "session_id": session,
            "app_version": fields.pop("version", "2.0"),
            "build": "200",
            "platform": "android",
            "environment": "production",
            "name": name,
            "params": params or {},
            "client_ts": _stamp(minutes),
            **fields,
        }

    timeout = {"session_timeout_seconds": 600}
    return [
        [  # an end, then more play: not ended last; one return inside the timeout, one beyond
            event("c-1", "session_start", 300, {**timeout, "seq": 1}),
            event("c-1", "APP_ANALYSIS", 299, {"STATE": "Background", "CAUSE": "Ad", "seq": 2}),
            event(
                "c-1",
                "APP_ANALYSIS",
                298,
                {"STATE": "Foreground", "CAUSE": "Ad", "AWAY_SECONDS": 30.5, "seq": 3},
            ),
            event("c-1", "APP_ANALYSIS", 290, {"STATE": "Background", "CAUSE": "Player", "seq": 4}),
            event(
                "c-1",
                "APP_ANALYSIS",
                270,
                {"STATE": "Foreground", "CAUSE": 7, "AWAY_SECONDS": 1200, "seq": 5},
            ),
            event(
                "c-1",
                "session_end",
                260,
                {"end_reason": "background", "duration_seconds": 100.25, "seq": 6},
            ),
            event("c-1", "level_start", 250, {"level": 3, "seq": 7}),
        ],
        [  # quit with the highest seq, although an event with a lower seq came later
            event("c-2", "session_start", 400, {**timeout, "seq": 1}, device="crafted-2"),
            event(
                "c-2",
                "session_end",
                390,
                {"end_reason": "quit", "duration_seconds": 61, "seq": 9},
                device="crafted-2",
            ),
            event("c-2", "level_start", 380, {"level": 1, "seq": 2}, device="crafted-2"),
        ],
        [  # two ends of an older SDK: no seq, no reason; the later one counts
            event("c-3", "session_start", 500, device="crafted-3", version="1.0"),
            event("c-3", "session_end", 495, {"duration_seconds": 12}, device="crafted-3"),
            event("c-3", "level_start", 494, {"level": 1}, device="crafted-3"),
            event("c-3", "session_end", 490, {"duration_seconds": 300}, device="crafted-3"),
        ],
        [  # still playing: no end, a few minutes ago
            event("c-4", "session_start", 6, timeout, device="crafted-4"),
            event("c-4", "level_start", 5, {"level": 1}, device="crafted-4"),
        ],
        [  # a recovered end with a low seq stays final; a background end later
            event("c-5", "session_start", 700, {**timeout, "seq": 1}, device="crafted-5"),
            event(
                "c-5",
                "session_end",
                690,
                {"end_reason": "recovered", "seq": 2},
                device="crafted-5",
            ),
            event("c-5", "level_start", 680, {"level": 2, "seq": 5}, device="crafted-5"),
        ],
        [  # a background end, ended last, idle for long: closed by the client
            event("c-6", "session_start", 2000, {**timeout, "seq": 1}, device="crafted-6"),
            event(
                "c-6",
                "session_end",
                1990,
                {"end_reason": "background", "duration_seconds": 30, "seq": 2},
                device="crafted-6",
            ),
            event("c-6", "level_start", 1995, {"level": 4}, device="crafted-6"),
        ],
        [  # nothing but events: the first is the start; launch after a background exit
            event(
                "c-7",
                "APP_ANALYSIS",
                900,
                {
                    "STATE": "Launch",
                    "PREV_EXIT": "Background",
                    "PREV_EXIT_REASON": "LowMemory",
                    "PREV_EXIT_AD": "Rewarded",
                },
                device="crafted-7",
            ),
            event("c-7", "level_start", 899, {"level": 1}, device="crafted-7"),
            event(
                "c-7",
                "APP_ANALYSIS",
                898,
                {"STATE": "Launch", "PREV_EXIT": "Background", "PREV_EXIT_IMPORTANCE": "High"},
                device="crafted-7",
            ),
        ],
    ]


@pytest.fixture(scope="module")
def games(ch_games):
    storage = ch_games.storage
    crafted = storage.register_game(
        GameCreate(name="Sessions", bundle_id="com.avn.chsessions", platform="android")
    )["id"]
    for events in _crafted_batches():
        storage.ingest(crafted, Batch.model_validate({"events": events}), country="US")
    load_game(ch_games.clickhouse, storage, crafted)
    return {"parity": ch_games.parity, "sdk": ch_games.sdk, "crafted": crafted}


def _windows(game):
    if game == "parity":
        return ranges()
    start = timestamp(ANCHOR - timedelta(days=30))
    return [
        ("month", start, timestamp(ANCHOR + timedelta(days=1))),
        ("week", timestamp(ANCHOR - timedelta(days=9)), timestamp(ANCHOR - timedelta(days=2))),
    ]


def _sqlite_sessions(storage, game_id, start, end, chosen, now):
    with storage.connect(storage.game_path(game_id)) as connection:
        found, _, _ = session_report._read(connection, insights.LEGACY, start, end, chosen)
    return {
        key: {**item.state.summary(now), "player": item.player}
        for key, item in found.items()
        if start <= item.state.started_at < end
    }


def _cases():
    for game in ("parity", "sdk", "crafted"):
        labels = sorted(FILTERS) if game == "parity" else ["none", "hide_test"]
        for name, start, end in _windows(game):
            if game == "crafted" and name != "month":
                continue  # the crafted sessions are all in the last days
            for label in labels:
                yield game, name, start, end, label


CASES = list(_cases())


@pytest.mark.parametrize("now", [NOW, LATER], ids=["now", "later"])
@pytest.mark.parametrize(
    ("game", "window", "start", "end", "label"),
    CASES,
    ids=[f"{game}-{window}-{label}" for game, window, _, _, label in CASES],
)
def test_every_session_matches_session_state(ch_games, games, game, window, start, end, label, now):
    chosen = FILTERS[label]
    expected = golden(
        lambda: _sqlite_sessions(ch_games.storage, games[game], start, end, chosen, now)
    )
    actual = {
        row.pop("session_id"): row
        for row in sessions.summaries(ch_games.clickhouse, games[game], start, end, chosen, now)
    }
    assert expected, "the question should find sessions"
    assert set(actual) == set(expected)
    for key, item in expected.items():
        assert actual[key] == item, key


def _sqlite_playtime(storage, game_id, start, end, chosen):
    with storage.connect(storage.game_path(game_id)) as connection:
        return session_report.playtime(
            connection, insights.LEGACY, start, end, chosen, storage.settings
        )


@pytest.mark.parametrize(
    ("game", "window", "start", "end", "label"),
    CASES,
    ids=[f"{game}-{window}-{label}" for game, window, _, _, label in CASES],
)
def test_playtime_matches(ch_games, games, game, window, start, end, label):
    chosen = FILTERS[label]
    storage = ch_games.storage
    expected = golden(lambda: _sqlite_playtime(storage, games[game], start, end, chosen))
    assert sessions.playtime(ch_games.clickhouse, games[game], start, end, chosen, NOW) == expected


REPORT_ONLY_SQLITE = ("delivery", "quality", "ingest_counts_available")


@pytest.mark.parametrize("offset", [0, 330, -480])
@pytest.mark.parametrize(
    ("game", "window", "start", "end", "label"),
    [case for case in CASES if case[4] in ("none", "hide_test", "country")],
)
def test_report_matches(ch_games, games, monkeypatch, game, window, start, end, label, offset):
    chosen = FILTERS[label]
    monkeypatch.setattr(session_state, "clock", lambda: NOW)
    expected = golden(
        lambda: session_report.report(ch_games.storage, games[game], start, end, chosen, offset)
    )
    for key in REPORT_ONLY_SQLITE:
        expected.pop(key)
    actual = sessions.report(ch_games.clickhouse, games[game], start, end, chosen, offset, NOW)
    assert actual == expected


def test_crafted_sessions_cover_every_outcome(ch_games, games):
    """Idleness is judged on the server's clock (against the crafted batches' receipt times)."""
    start, end = timestamp(ANCHOR - timedelta(days=2)), timestamp(ANCHOR + timedelta(days=1))
    received = ch_games.clickhouse.read(
        "SELECT max(server_time) FROM events WHERE game_id = {game:UUID}",
        {"game": games["crafted"]},
    ).result_rows[0][0]
    received = received.replace(tzinfo=UTC) if received.tzinfo is None else received

    def found(now):
        return sessions.summaries(ch_games.clickhouse, games["crafted"], start, end, HIDE_TEST, now)

    later = found(received + timedelta(days=2))
    outcomes = {(row["status"], row["closed_by"], row["end_reason"]) for row in later}
    assert outcomes == {
        ("closed", "client", "quit"),
        ("closed", "client", "recovered"),
        ("closed", "client", "background"),
        ("closed", "server", "inferred"),
    }
    assert any(row["away_seconds"] for row in later)
    soon = found(received + timedelta(minutes=1))
    assert any(row["in_progress"] for row in soon)
    assert ("open", None, None) in {
        (row["status"], row["closed_by"], row["end_reason"]) for row in soon
    }
