"""Remaining page inputs from ClickHouse, compared with the SQLite synthetic games."""

import pytest
from ch_pages import AUTH, both_apps, differences, same_answer
from golden import golden
from test_ch_pages_wave_a import MONTH
from test_ch_pages_wave_b import _texted
from test_ch_pages_wave_c import with_costs  # noqa: F401 (a fixture)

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
    def settled(value):
        if isinstance(value, list):
            return [settled(item) for item in value]
        if not isinstance(value, dict):
            return value
        from datetime import datetime

        return {
            key: datetime.fromisoformat(item).isoformat(timespec="microseconds")
            if key == "fetched_at" and isinstance(item, str)
            else settled(item)
            for key, item in value.items()
        }

    a, b = settled(a), settled(b)
    assert not differences(a, b), "\n".join(differences(a, b)[:20])


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_player(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for player in [*golden(), "nobody"]:
        profile = ch_player.profile(ch, s, gid, player, *MONTH)
        # newer than the recorded answers; tests/test_playertools.py pins it
        (profile.get("device") or {}).pop("language", None)
        (profile.get("summary") or {}).pop(
            "config_fetch", None
        )  # likewise, pinned in test_player_summary
        _same(golden(), profile)
        for offset in (0, 2):
            for event in (None, "LEVEL_ANALYSIS"):
                _same(
                    golden(),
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
                _texted(golden()),
                ch_players.players(ch, s, gid, *MONTH, metrics=metrics, sort=sort, order=order),
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_discovery_import(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(golden(), ch_dictionary.discovery(ch, s, gid))
    for options in (ImportOptions(),):
        _same(
            golden(),
            ch_dictionary.prepare(ch, s, gid, options),
        )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_mappings_preview(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    expected = golden()
    expected["versions"] = list(map(str, expected["versions"]))
    _same(expected, ch_dictionary.mappings(ch, s, gid))
    # Not the legacy numeric version "7" (DIFFERENCES.md, "Envelope values that were numbers").
    for version in [v for v in expected["versions"] if v != "7"][:2]:
        expected = golden()
        expected["versions"] = list(map(str, expected["versions"]))
        _same(expected, ch_dictionary.mappings(ch, s, gid, version))
    _same(
        golden(),
        ch_dictionary.mappings(ch, s, gid, detail=False, verdict=True),
    )
    for event, definition in s.get_dictionary(gid).items():
        for rule in definition.get("canonical", []):
            _same(
                golden(),
                ch_dictionary.preview(ch, s, gid, event, rule),
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_chips(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(golden(), ch_chips.options(ch, s, gid))
    ids = golden()
    _same(
        golden(),
        ch_chips.player_values(ch, s, gid, ids),
    )
    for chip in (
        {"kind": "cost", "min": 0},
        {"kind": "paid_back", "min": 0},
    ):
        _same(
            golden(),
            ch_chips.resolved(ch, s, gid, [chip]),
        )


def test_cost_chips(ch_games, monkeypatch):
    """Cost and paid-back chips with cost rows for every campaign: the same players, the
    same group counts and the same listed values."""
    from dataclasses import replace

    from avn_analytics import costs

    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    data = golden()
    keys = sorted(
        {(p["media_source"], p["campaign"], p["cday"]) for p in data["players"] if p["campaign"]},
        key=str,
    )
    assert keys
    cost_rows = [
        {"network": source, "campaign": campaign, "day": day, "cost": 3.5 + i, "installs": 2}
        for i, (source, campaign, day) in enumerate(keys)
    ]
    monkeypatch.setattr(s, "settings", replace(s.settings, cost_api_url="https://cost.invalid"))
    monkeypatch.setattr(costs, "ensure", lambda *a, **k: {"state": "ok"})
    monkeypatch.setattr(costs, "rows", lambda *a, **k: cost_rows)
    chips = (
        {"kind": "cost", "min": 0},
        {"kind": "cost", "min": 4, "max": 6},
        {"kind": "paid_back", "min": 1},
    )
    for chip in chips:
        expected = golden()
        _same(expected, ch_chips.resolved(ch, s, gid, [chip]))
    assert golden()[0]["players"]
    items = [{"id": f"g{i}", "definition": {"chips": [chip]}} for i, chip in enumerate(chips)]
    _same(
        golden(),
        ch_chips.counts(ch, s, gid, *MONTH, None, items),
    )
    ids = sorted({p["pid"] for p in data["players"]})[:40]
    _same(
        golden(),
        ch_chips.player_values(ch, s, gid, ids),
    )
    chosen = {"player_group": [chips[0]]}
    _same(
        golden(),
        ch_chips.apply_filters(ch, s, gid, chosen),
    )


def test_setup_routes(ch_games, apps):
    for gid in (ch_games.sdk, ch_games.parity):
        for suffix in ("dictionary/discovery", "dictionary", "standard"):
            a, b = same_answer(apps, f"/v1/games/{gid}/{suffix}")
            _same(a, b)


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_health(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for basis in ("client_ts", "server_ts"):
        health = ch_health.health(ch, s, gid, *MONTH, basis)
        assert health["total"] == sum(row["events"] for row in health["days"])
        assert health["basis"] == basis
        if basis == "client_ts":
            assert health["total"] > 0
    answer = ch_health.describe(ch, s)
    row = next(r for r in answer["games"] if r["id"] == gid)
    assert row["file_bytes"] > 0 and row["wal_bytes"] == 0
    assert row["snapshot"]["summary_lag"] == {} and row["table_sizes"]["events"] > 0
    # The retained Status contract, without the removed archive/retention fields.
    expected = golden()
    assert set(answer) == expected["answer"] - {
        "archive_directory_missing",
        "archive_directory_reason",
    }
    assert set(row) == expected["game"] - {"retention"}
    assert set(answer["disk"]) == expected["disk"]


def test_live_receipt_cursor(ch_games):
    """Same events and envelopes; a page never ends inside one receipt time (one SDK batch)."""
    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse

    def by_id(answer):
        return {
            r["event_id"]: {k: v for k, v in r.items() if k != "cursor"} for r in answer["events"]
        }

    def walk(read, size):
        seen, cursor = [], 0
        while True:
            page = read(after=cursor, limit=size)
            seen += page["events"]
            if page["cursor"] == cursor:
                return seen
            assert page["cursor"] > cursor
            cursor = page["cursor"]

    # Every event once, through pages of every size, whatever the ties at their edges.
    everything = by_id({"events": golden()})
    for size in (1, 7, 200):
        events = walk(lambda size=size, **k: ch_setup.tail(ch, s, gid, **k), size)
        assert len(events) == len({r["event_id"] for r in events})
        _same(everything, by_id({"events": events}))
        received = [r["cursor"] for r in events]
        assert received == sorted(received) and max(received) < 2**53

    newest = ch_setup.tail(ch, s, gid, limit=200)
    assert len(newest["events"]) == 200
    assert newest["events"] == sorted(newest["events"], key=lambda r: (r["cursor"], r["event_id"]))
    assert ch_setup.tail(ch, s, gid, after=newest["cursor"])["events"] == []
    # Receipt times tie (one batch): the newest 200 by (receipt time, event ID).
    latest = sorted(everything.values(), key=lambda r: (r["server_ts"], r["event_id"]))[-200:]
    assert [r["event_id"] for r in newest["events"]] == [r["event_id"] for r in latest]

    player = newest["events"][-1]["user_id"] or newest["events"][-1]["device_id"]
    mine = ch_setup.tail(ch, s, gid, player=player, limit=200)
    expected = golden()
    _same(by_id(expected), by_id(mine))
    assert mine["scanned_from"] == 0 == expected["scanned_from"]
    others = ch_setup.tail(ch, s, gid, excluded=[player], limit=200)
    assert player not in {r["user_id"] or r["device_id"] for r in others["events"]}


@pytest.mark.parametrize("scope", ["all", "first_session"])
@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_levels(ch_games, scope, game):
    from avn_analytics.ch.pages import levels

    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for returners in (False, True):
        _same(
            golden(),
            levels.level_progress(ch, s, gid, *MONTH, scope=scope, exclude_returners=returners),
        )
    _same(
        golden(),
        levels.level_features(ch, s, gid, *MONTH, scope=scope),
    )
    table = golden()
    numbers = [row["level"] for row in table["levels"]][:4]
    assert numbers
    for level in numbers:
        for group in ("total_drop", "started", "kept_going", "returning"):
            for sort in ("exit_at", "tries"):
                _same(
                    golden(),
                    levels.level_players(
                        ch, s, gid, *MONTH, None, level, group, sort=sort, scope=scope, limit=10
                    ),
                )


def test_levels_filtered(ch_games):
    from avn_analytics.ch.pages import levels

    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    for chosen in ({"environments": ["production"]}, {"platforms": ["android"]}):
        _same(
            golden(),
            levels.level_progress(ch, s, gid, *MONTH, chosen),
        )


def test_level_pages_keep_the_filtered_order_and_totals(ch_games, apps):
    from avn_analytics.ch.pages import levels

    game_id = ch_games.sdk
    full = levels.level_progress(
        ch_games.clickhouse, ch_games.storage, game_id, *MONTH, {"platforms": ["android"]}
    )
    expected = sorted(
        full["levels"],
        key=lambda row: (
            row["transition"]["drop_percent"] is None,
            -(row["transition"]["drop_percent"] or 0),
        ),
    )
    _, client = apps
    path = f"/v1/games/{game_id}/insights/levels"
    query = {"start": MONTH[0][:10], "end": "2026-09-30", "platform": "android"}

    def get(**overrides):
        reply = client.get(path, params={**query, **overrides}, headers=AUTH)
        assert reply.status_code == 200, reply.text
        return reply.json()

    first = get(limit=2, sort="drop")
    second = get(limit=2, sort="drop", offset=2)
    assert len(expected) > 2
    _same(expected[:4], first["levels"] + second["levels"])
    assert get(view="position", sort="drop", level=expected[2]["level"]) == {"index": 2}
    assert get(view="position", sort="drop", level=-1) == {"index": None}
    assert first["total"] == second["total"] == len(expected)
    assert first["context"]["low_sample_levels"] == full["context"]["low_sample_levels"]
    assert second["offset"] == 2 and "highlights" not in second
    ordered = full["levels"]
    detail = get(level=ordered[1]["level"])
    _same(ordered[1:2], detail["levels"])
    assert detail["neighbors"] == {"previous": ordered[0]["level"], "next": ordered[2]["level"]}
    compact = get(view="summary")
    assert [row["level"] for row in compact["levels"]] == [row["level"] for row in ordered]
    assert "top_other" not in compact["levels"][0]
    assert client.get(path, params={**query, "limit": 201}, headers=AUTH).status_code == 400


def test_delete_versions_from_clickhouse(ch_games, monkeypatch):
    """Deleting a version removes its events from both stores (and their ingest tallies), so the
    version list and every count agree again; with ClickHouse alone SQLite is left alone."""
    import itertools
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException
    from test_ch_pages_wave_c import _event, _made_game

    from avn_analytics import cleanup
    from avn_analytics.ch.filters import Binder
    from avn_analytics.ch.pages import versions as ch_versions

    s, ch = ch_games.storage, ch_games.clickhouse
    counter = itertools.count(900_000)
    moment = datetime(2026, 9, 20, 12, tzinfo=UTC)
    batches = [
        [
            _event(
                counter,
                f"dev-{i}",
                f"s-{i}",
                "session_start",
                moment + timedelta(minutes=i),
                version=version,
            )
            for i in range(3)
        ]
        for version in ("5.0", "5.1", "5.2")
    ]
    gid = _made_game(ch_games, "DeleteVersions", batches)
    b = Binder()

    def stored():
        return {
            "events": dict(
                ch.read(
                    f"SELECT app_version, count() FROM events WHERE game_id = {b.game(gid)}"
                    " GROUP BY app_version",
                    b.values,
                    final=True,
                ).result_rows
            ),
            "tally": dict(
                ch.read(
                    f"SELECT app_version, sum(accepted) FROM ingest_tally"
                    f" WHERE game_id = {b.game(gid)} GROUP BY app_version",
                    b.values,
                ).result_rows
            ),
        }

    assert stored() == {
        "events": {"5.0": 3, "5.1": 3, "5.2": 3},
        "tally": {"5.0": 3, "5.1": 3, "5.2": 3},
    }
    assert cleanup.delete(s, gid, ["5.0"], clickhouse=ch) == 3
    assert stored() == {"events": {"5.1": 3, "5.2": 3}, "tally": {"5.1": 3, "5.2": 3}}
    assert cleanup.delete(s, gid, ["5.1"], clickhouse=ch) == 3
    assert stored() == {"events": {"5.2": 3}, "tally": {"5.2": 3}}
    assert [row["app_version"] for row in ch_versions.versions(ch, s, gid)["versions"]] == ["5.2"]
    with pytest.raises(HTTPException):
        cleanup.start(s, gid, ["5.2"], "wrong bundle", clickhouse=ch)


@pytest.fixture(scope="module")
def sourced(ch_games):
    """test_costs_acquisition's game (two campaigns of one media source, organic, no record)."""
    from test_ch_pages_wave_c import _made_game
    from test_costs_acquisition import events_of_the_game

    return _made_game(ch_games, "SourcedD", [events_of_the_game()], country="DE")


@pytest.mark.parametrize("costed", [False, True], ids=["no-costs", "costs"])
def test_acquisition_cohorts_by_source(ch_games, sourced, request, apps, costed):
    """Cohorts of one media source, or of one campaign under it, as on SQLite."""
    from test_ch_pages_wave_c import _days

    from avn_analytics import acquisition_report
    from avn_analytics.ch.pages import acquisition as ch_acquisition

    if costed:
        request.getfixturevalue("with_costs")
    s, ch = ch_games.storage, ch_games.clickhouse
    start, end = "2026-10-01T00:00:00+00:00", "2026-10-11T00:00:00+00:00"
    days = _days(start, end)
    for group_by in ("media_source", "campaign"):
        report = golden()
        actual = ch_acquisition.report(ch, s, sourced, start, end, {}, *days, group_by)
        if report.get("cost", {}).get("fetched_at"):
            from datetime import datetime

            report["cost"]["fetched_at"] = datetime.fromisoformat(
                report["cost"]["fetched_at"]
            ).isoformat(timespec="microseconds")
        _same(report, actual)
        if group_by == "media_source":
            paid = [row for row in report["rows"] if row["campaigns"]]
            assert paid and {c["source"] for c in paid[0]["campaigns"]} == {paid[0]["value"]}
        else:
            assert {row["source"] for row in report["rows"] if row["paid"]} == {"unityads_int"}
    for source, campaign in (
        ("unityads_int", None),
        ("unityads_int", "C1"),
        ("unityads_int", acquisition_report.ALL_PAID),
        ("other_network", "C1"),
    ):
        expected = golden()
        _same(
            expected,
            ch_acquisition.cohorts(
                ch, s, sourced, start, end, {}, *_days(start, end), campaign, source
            ),
        )
    expected, reads = same_answer(
        apps,
        f"/v1/games/{sourced}/insights/acquisition/cohorts",
        start="2026-10-01",
        end="2026-10-10",
        cohort="C1",
        cohort_source="unityads_int",
    )
    _same(expected, reads)
    assert expected["days"]


def test_levels_queries_do_not_use_the_replay_event_cap(ch_games, monkeypatch):
    from avn_analytics import journeys
    from avn_analytics.ch.pages import levels

    monkeypatch.setattr(journeys, "MAX_FUNNEL_EVENTS", 1)
    ch, storage, game_id = ch_games.clickhouse, ch_games.storage, ch_games.sdk
    result = levels.level_progress(ch, storage, game_id, *MONTH)
    played = result["levels"][0]
    assert played["started"] > 1
    features = levels.level_features(ch, storage, game_id, *MONTH)
    assert features["levels"][0]["started"] == played["started"]
    group = levels.level_players(ch, storage, game_id, *MONTH, None, played["level"], "started")
    assert group["counts"]["started"] == played["started"]


@pytest.mark.parametrize("scope, away", [("all", 8.0), ("first_session", None)])
def test_level_return_lists_the_exit_from_the_first_run(ch_games, scope, away):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from avn_analytics.ch.pages import levels
    from avn_analytics.models import Batch, GameCreate, timestamp

    storage, ch = ch_games.storage, ch_games.clickhouse
    game = storage.register_game(
        GameCreate(
            name="Returned",
            bundle_id=f"com.avn.returned{scope.replace('_', '')}",
            platform="android",
        )
    )["id"]
    start = datetime(2026, 10, 1, tzinfo=UTC)
    moments = [
        (0, "first", "level_start", {"level": 1}),
        (1, "first", "AD_ANALYSIS", {"STATE": "Show", "FORMAT": "Interstitial"}),
        (2, "first", "session_end", {}),
        (10, "next", "APP_ANALYSIS", {"STATE": "Launch", "PREV_EXIT_REASON": "Crash"}),
        (11, "next", "level_start", {"level": 1}),
        (12, "next", "level_complete", {"level": 1}),
        (13, "next", "level_start", {"level": 2}),
    ]
    events = [
        {
            "event_id": str(uuid4()),
            "device_id": "returner",
            "session_id": session,
            "name": name,
            "params": params,
            "client_ts": timestamp(start + timedelta(seconds=at)),
        }
        for at, session, name, params in moments
    ]
    batch = Batch.model_validate(
        {"context": {"app_version": "1.0", "build": "1", "platform": "android"}, "events": events}
    )
    storage.ingest(game, batch, "US")
    result = levels.level_players(
        ch,
        storage,
        game,
        timestamp(start),
        timestamp(start + timedelta(days=1)),
        None,
        1,
        "came_back_later",
        scope=scope,
    )
    assert result["counts"]["came_back_later"] == result["total"] == 1
    player = result["players"][0]
    assert player["exit_event"] == events[0]["event_id"]
    assert player["last_action"] == "Left during interstitial ad"
    assert player["away_seconds"] == away
    assert player["reached_next"] is (scope == "all")
    assert player["last_seen"] == events[-1]["client_ts"]
