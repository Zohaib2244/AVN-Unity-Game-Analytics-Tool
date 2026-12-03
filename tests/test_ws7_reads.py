"""Parity for bounded facts reads and kept-plus-tail website reads."""

from datetime import timedelta
from uuid import UUID

from parity import make_storage
from reference import legacy_journeys
from summary_parity import assert_summary_parity
from synthetic import ANCHOR
from synthetic_sdk import generate

from avn_analytics import (
    activity,
    analytics,
    cleanup,
    event_stats,
    events,
    insights,
    journeys,
    player_chips,
    session_report,
    session_state,
    website,
)
from avn_analytics.models import Batch, GameCreate, timestamp

START = timestamp(ANCHOR - timedelta(days=10))
END = timestamp(ANCHOR + timedelta(days=1))
HIDE_TEST = {"exclude_environments": insights.TEST_ENVIRONMENTS}


def _game(storage):
    return storage.register_game(
        GameCreate(name="Reads", bundle_id="com.avn.reads", platform="android")
    )["id"]


def _ingest(storage, game_id, count, seed):
    for country, batch in generate(count, seed=seed, days=20, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country, delivery="batch")


def _handmade_session(storage, game_id, later=False):
    # The late event falls before the final timestamp but advances the greatest seq.
    moment = ANCHOR - timedelta(days=2, hours=1)
    rows = (
        [("step", {"seq": 8}, 9)]
        if later
        else [
            (
                "session_start",
                {"seq": 1, "session_timeout_seconds": 1800, "environment": "production"},
                0,
            ),
            ("APP_ANALYSIS", {"seq": 2, "STATE": "Background", "CAUSE": "Ad"}, 1),
            (
                "APP_ANALYSIS",
                {"seq": 3, "STATE": "Foreground", "AWAY_SECONDS": 2, "CAUSE": "Ad"},
                3,
            ),
            ("session_end", {"seq": 4, "duration_seconds": 7, "end_reason": "background"}, 7),
            ("step", {"seq": 1}, 10),
        ]
    )
    batch = Batch.model_validate(
        {
            "context": {
                "session_id": "crafted-session",
                "device_id": "crafted-player",
                "app_version": "2.0.0",
                "build": "20",
                "platform": "android",
            },
            "events": [
                {
                    "event_id": UUID(int=100 + second),
                    "name": name,
                    "params": params,
                    "client_ts": moment + timedelta(seconds=second),
                }
                for name, params, second in rows
            ],
        }
    )
    storage.ingest(game_id, batch, country="US", delivery="immediate")


def _delete(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        selected = "(SELECT event_id FROM events ORDER BY rowid LIMIT 1)"
        analytics.delete_facts(connection, f"event_id IN {selected}")
        connection.execute(f"DELETE FROM events WHERE event_id IN {selected}")


def test_hourly_and_session_reads_match_live_at_every_cursor(tmp_path, monkeypatch):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, activity_rollup=False
    )
    legacy = make_storage(tmp_path, analytics_read_mode="legacy", read_cache_seconds=0)
    game_id = _game(kept)
    _ingest(kept, game_id, 2000, 54)
    _handmade_session(kept, game_id)
    monkeypatch.setattr(activity, "refreshed", lambda *_: None)
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR + timedelta(days=80))

    def answers(storage):
        result = website.overview(storage)
        return {
            "workspace": (result["events"], result["games"][0]["last_event"]),
            "fixes": insights.environment_fixes(storage, game_id),
            "versions": cleanup.versions(storage, game_id),
            "event": events.detail(storage, game_id, "session_start", START, END, HIDE_TEST),
            "groups": player_chips.counts(
                storage,
                game_id,
                START,
                END,
                HIDE_TEST,
                [
                    {"id": chip["kind"], "definition": {"chips": [chip]}}
                    for chip in (
                        {"kind": "ad_format", "values": ["Banner"]},
                        {"kind": "sessions", "min": 2},
                        {"kind": "days_active", "min": 2},
                        {"kind": "installed", "from": START[:10]},
                        {"kind": "event", "event": "LEVEL_ANALYSIS", "min": 8},
                        {"kind": "event", "event": "step", "never": True},
                    )
                ],
            ),
            "sessions": [
                session_report.report(storage, game_id, first, last, filters)
                for first, last, filters in (
                    (START, END, {}),
                    (START, END, HIDE_TEST),
                    (START, END, {"countries": ["US"]}),
                    (START, END, {"segments": [{"event": "step"}]}),
                    (
                        timestamp(ANCHOR - timedelta(days=10, minutes=30)),
                        timestamp(ANCHOR + timedelta(days=1, minutes=30)),
                        HIDE_TEST,
                    ),
                )
            ],
        }

    # The old delivery source was raw regardless of the report source.
    assert answers(legacy)["sessions"] == answers(live)["sessions"]
    used = set()
    original = session_report._kept_sessions

    def track(*args):
        result = original(*args)
        used.update(result)
        return result

    monkeypatch.setattr(session_report, "_kept_sessions", track)
    assert_summary_parity(
        kept,
        game_id,
        activity.SUMMARY,
        kept_answer=lambda: answers(kept),
        live_answer=lambda: answers(live),
        ingest_more=lambda: _handmade_session(kept, game_id, later=True),
        delete_facts=lambda: _delete(kept, game_id),
        partial_rows=650,
        chunk_rows=250,
    )
    assert "crafted-session" in used


def test_mapping_versions_match_live_at_every_cursor(tmp_path, monkeypatch):
    kept = make_storage(tmp_path, analytics_read_mode="facts", activity_rollup=False)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", activity_rollup=False, event_stats_rollup=False
    )
    game_id = _game(kept)
    _ingest(kept, game_id, 900, 6)
    monkeypatch.setattr(event_stats, "refreshed", lambda *_: None)

    def answers(storage):
        return events.mappings(storage, game_id), website.overview(storage)["events"]

    assert_summary_parity(
        kept,
        game_id,
        event_stats.SUMMARY,
        kept_answer=lambda: answers(kept),
        live_answer=lambda: answers(live),
        ingest_more=lambda: _handmade_session(kept, game_id),
        delete_facts=lambda: _delete(kept, game_id),
        partial_rows=350,
        chunk_rows=250,
    )


def test_funnel_and_journeys_match_raw_and_reuse_one_scan(tmp_path, monkeypatch):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=60)
    legacy = make_storage(tmp_path, analytics_read_mode="legacy", read_cache_seconds=0)
    game_id = _game(storage)
    _ingest(storage, game_id, 2500, 14)
    query = {
        "steps": [
            {"event": "session_start"},
            {"event": "LEVEL_ANALYSIS", "param": "STATE", "op": "eq", "value": "Completed"},
            {"event": "session_end"},
        ],
        "window_hours": 1,
        "scope": "session",
        "breakdown": "environment",
        "filters": HIDE_TEST,
        "ignore": ["AD_ANALYSIS"],
    }
    assert insights.funnel(storage, game_id, START, END, query) == insights.funnel(
        legacy, game_id, START, END, query
    )
    expected = legacy_journeys.journeys(legacy, game_id, START, END, query)
    assert expected["journeys"]
    route = expected["journeys"][0]
    drill = {**query, "target": {"steps": route["steps"], "status": route["status"]}}
    players = legacy_journeys.journey_players(legacy, game_id, START, END, drill)
    assert players["total"]
    assert journeys.journeys(storage, game_id, START, END, query) == expected

    def repeated(*_):
        raise AssertionError("drill repeated the journey event scan")

    monkeypatch.setattr(journeys, "_player_flows", repeated)
    assert journeys.journey_players(storage, game_id, START, END, drill) == players


def test_a_session_shared_by_two_players_is_replayed_not_kept(tmp_path, monkeypatch):
    # A login part-way through a session splits it between the device player and the user.
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, activity_rollup=False
    )
    game_id = _game(kept)
    _ingest(kept, game_id, 200, 7)
    monkeypatch.setattr(activity, "refreshed", lambda *_: None)
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR + timedelta(days=80))
    start = ANCHOR - timedelta(days=2)
    rows = (
        # Long before the range: the device player's earlier end of the same session.
        (
            "session_end",
            {"seq": 10, "duration_seconds": 5, "end_reason": "quit"},
            -20 * 86400,
            None,
        ),
        ("session_start", {"seq": 1, "session_timeout_seconds": 1800}, 0, None),
        ("step", {"seq": 2}, 10, "b-player"),
    )
    for index, (name, params, second, user_id) in enumerate(rows):
        context = {
            "session_id": "shared",
            "device_id": "a-player",
            "app_version": "2.0.0",
            "build": "20",
            "platform": "android",
        }
        if user_id:
            context["user_id"] = user_id
        batch = {
            "context": context,
            "events": [
                {
                    "event_id": UUID(int=900 + index),
                    "name": name,
                    "params": params,
                    "client_ts": start + timedelta(seconds=second),
                }
            ],
        }
        kept.ingest(game_id, Batch.model_validate(batch), country="US", delivery="immediate")
    with kept.connect(kept.game_path(game_id)) as connection:
        activity.SUMMARY.refresh(connection)
    assert session_report.report(kept, game_id, START, END, {}) == session_report.report(
        live, game_id, START, END, {}
    )


def test_overview_playtime_uses_the_sessions_range_and_filters(tmp_path, monkeypatch):
    kept = make_storage(tmp_path, analytics_read_mode="facts", activity_rollup=True)
    live = make_storage(tmp_path, analytics_read_mode="facts", activity_rollup=False)
    game_id = _game(kept)
    monkeypatch.setattr(session_state, "clock", lambda: ANCHOR)

    def send(session, player, country, start, duration, *, ended=True):
        event_id = sum(ord(letter) for letter in session) * 10
        rows = [("session_start", 0, {})]
        if ended:
            rows.append(("session_end", duration, {"duration_seconds": duration}))
        else:
            rows.append(("step", duration, {}))
        kept.ingest(
            game_id,
            Batch.model_validate(
                {
                    "context": {
                        "session_id": session,
                        "device_id": player,
                        "app_version": "1.0.0",
                        "build": "1",
                        "platform": "android",
                    },
                    "events": [
                        {
                            "event_id": UUID(int=event_id + index),
                            "name": name,
                            "client_ts": start + timedelta(seconds=seconds),
                            "params": params,
                        }
                        for index, (name, seconds, params) in enumerate(rows)
                    ],
                }
            ),
            country=country,
        )

    first = ANCHOR.replace(hour=10)
    last = first + timedelta(hours=1)
    send("earlier", "c", "US", first - timedelta(seconds=15), 20)
    send("closed", "a", "US", first + timedelta(seconds=20), 60)
    send("open", "a", "US", first + timedelta(minutes=4), 45, ended=False)
    # A session can legitimately contribute time past the end of the selected range.
    send("crossing", "b", "GB", last - timedelta(seconds=5), 20)
    start, end = timestamp(first), timestamp(last)
    activity.refreshed(kept, game_id)
    for settings in (kept, live):
        for filters, sessions, players, play_seconds in (
            ({}, 3, 2, 125),
            ({"countries": ["US"]}, 2, 1, 105),
            ({"countries": ["DE"]}, 0, 0, 0),
        ):
            report = session_report.report(settings, game_id, start, end, filters)
            overview = insights.summary(settings, game_id, start, end, filters)
            expected = {"sessions": sessions, "players": players, "play_seconds": play_seconds}
            assert overview["playtime"] == expected
            assert overview["playtime"] == {key: report[key] for key in expected}
