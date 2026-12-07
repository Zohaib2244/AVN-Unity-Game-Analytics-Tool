"""Remaining page inputs from ClickHouse, compared with the SQLite synthetic games."""

import pytest
from ch_pages import both_apps, differences, same_answer
from golden import golden
from test_ch_pages_wave_a import MONTH
from test_ch_pages_wave_b import _texted
from test_ch_pages_wave_c import with_costs  # noqa: F401 (a fixture)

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
    for player in [*golden(lambda: _players(s, gid)), "nobody"]:
        _same(
            golden(lambda: player_tools.profile(s, gid, player, *MONTH)),
            ch_player.profile(ch, s, gid, player, *MONTH),
        )
        for offset in (0, 2):
            for event in (None, "LEVEL_ANALYSIS"):
                _same(
                    golden(
                        lambda: player_tools.raw_events(
                            s, gid, player, *MONTH, event=event, offset=offset
                        )
                    ),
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
                _texted(
                    golden(
                        lambda: insights.players(
                            s, gid, *MONTH, metrics=metrics, sort=sort, order=order
                        )
                    )
                ),
                ch_players.players(ch, s, gid, *MONTH, metrics=metrics, sort=sort, order=order),
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_discovery_import(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(golden(lambda: insights.discovery(s, gid)), ch_dictionary.discovery(ch, s, gid))
    for options in (ImportOptions(),):
        _same(
            golden(lambda: dictionary_import.prepare(s, gid, options)),
            ch_dictionary.prepare(ch, s, gid, options),
        )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_mappings_preview(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    expected = golden(lambda: events.mappings(s, gid))
    expected["versions"] = list(map(str, expected["versions"]))
    _same(expected, ch_dictionary.mappings(ch, s, gid))
    # Not the legacy numeric version "7" (DIFFERENCES.md, "Envelope values that were numbers").
    for version in [v for v in expected["versions"] if v != "7"][:2]:
        expected = golden(lambda: events.mappings(s, gid, version))
        expected["versions"] = list(map(str, expected["versions"]))
        _same(expected, ch_dictionary.mappings(ch, s, gid, version))
    _same(
        golden(lambda: events.mappings(s, gid, detail=False, verdict=True)),
        ch_dictionary.mappings(ch, s, gid, detail=False, verdict=True),
    )
    for event, definition in s.get_dictionary(gid).items():
        for rule in definition.get("canonical", []):
            _same(
                golden(lambda: events.preview(s, gid, event, rule)),
                ch_dictionary.preview(ch, s, gid, event, rule),
            )


@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_chips(ch_games, game):
    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    _same(golden(lambda: player_chips.options(s, gid)), ch_chips.options(ch, s, gid))
    ids = golden(lambda: _players(s, gid))
    _same(
        golden(lambda: player_chips.player_values(s, gid, ids)),
        ch_chips.player_values(ch, s, gid, ids),
    )
    for chip in (
        {"kind": "cost", "min": 0},
        {"kind": "paid_back", "min": 0},
        {"kind": "churn_risk", "value": "any"},
    ):
        _same(
            golden(lambda: player_chips.resolved(s, gid, [chip])),
            ch_chips.resolved(ch, s, gid, [chip]),
        )


def test_cost_chips(ch_games, monkeypatch):
    """Cost, paid-back and churn chips with cost rows for every campaign: the same players, the
    same group counts and the same listed values."""
    from dataclasses import replace

    from avn_analytics import acquisition, costs

    s, gid, ch = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    data = golden(
        lambda: acquisition._load(s, gid, "1900-01-01T00:00:00Z", "2299-12-31T00:00:00Z", {})
    )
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
        {"kind": "churn_risk", "value": "any"},
        {"kind": "churn_risk", "value": "gone"},
    )
    for chip in chips:
        expected = golden(lambda: player_chips.resolved(s, gid, [chip]))
        _same(expected, ch_chips.resolved(ch, s, gid, [chip]))
    assert golden(lambda: player_chips.resolved(s, gid, [chips[0]]))[0]["players"]
    items = [{"id": f"g{i}", "definition": {"chips": [chip]}} for i, chip in enumerate(chips)]
    _same(
        golden(lambda: player_chips.counts(s, gid, *MONTH, None, items)),
        ch_chips.counts(ch, s, gid, *MONTH, None, items),
    )
    ids = sorted({p["pid"] for p in data["players"]})[:40]
    _same(
        golden(lambda: player_chips.player_values(s, gid, ids)),
        ch_chips.player_values(ch, s, gid, ids),
    )
    chosen = {"player_group": [chips[0]]}
    _same(
        golden(lambda: player_chips.apply_filters(s, gid, chosen)),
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
        _same(s.health(gid, *MONTH, basis), ch_health.health(ch, s, gid, *MONTH, basis))
    answer = ch_health.describe(ch, s)
    row = next(r for r in answer["games"] if r["id"] == gid)
    assert row["file_bytes"] > 0 and row["wal_bytes"] == 0
    assert row["snapshot"]["summary_lag"] == {} and row["table_sizes"]["events"] > 0
    # The Status page's JSON shape, key for key.
    from avn_analytics import db_health

    def shape():
        sqlite = db_health.describe(s)
        mine = next(r for r in sqlite["games"] if r["id"] == gid)
        return {"answer": set(sqlite), "game": set(mine), "disk": set(sqlite["disk"])}

    sqlite = golden(shape)
    assert set(answer) == sqlite["answer"]
    assert set(row) == sqlite["game"]  # (no snapshot on SQLite until the worker samples it)
    assert set(answer["disk"]) == sqlite["disk"]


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
    everything = by_id(
        {"events": golden(lambda: walk(lambda **k: live_tail.tail(s, gid, **k), 200))}
    )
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
    expected = golden(lambda: live_tail.tail(s, gid, player=player, limit=200))
    _same(by_id(expected), by_id(mine))
    assert mine["scanned_from"] == 0 == expected["scanned_from"]
    others = ch_setup.tail(ch, s, gid, excluded=[player], limit=200)
    assert player not in {r["user_id"] or r["device_id"] for r in others["events"]}


@pytest.mark.parametrize("scope", ["all", "first_session"])
@pytest.mark.parametrize("game", ["sdk", "parity"])
def test_levels(ch_games, scope, game):
    from avn_analytics import journeys
    from avn_analytics.ch.pages import levels

    s, gid, ch = ch_games.storage, getattr(ch_games, game), ch_games.clickhouse
    for returners in (False, True):
        _same(
            golden(
                lambda: journeys.level_progress(
                    s, gid, *MONTH, scope=scope, exclude_returners=returners
                )
            ),
            levels.level_progress(ch, s, gid, *MONTH, scope=scope, exclude_returners=returners),
        )
    _same(
        golden(lambda: journeys.level_features(s, gid, *MONTH, scope=scope)),
        levels.level_features(ch, s, gid, *MONTH, scope=scope),
    )
    table = golden(lambda: journeys.level_progress(s, gid, *MONTH, scope=scope))
    numbers = [row["level"] for row in table["levels"]][:4]
    assert numbers
    for level in numbers:
        for group in ("total_drop", "started", "kept_going", "returning"):
            for sort in ("exit_at", "tries"):
                _same(
                    golden(
                        lambda: journeys.level_players(
                            s, gid, *MONTH, None, level, group, sort=sort, scope=scope, limit=10
                        )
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
            golden(lambda: journeys.level_progress(s, gid, *MONTH, chosen)),
            levels.level_progress(ch, s, gid, *MONTH, chosen),
        )


def test_delete_versions_from_clickhouse(ch_games, monkeypatch):
    """Deleting a version removes its events from both stores (and their ingest tallies), so the
    version list and every count agree again; with ClickHouse alone SQLite is left alone."""
    import itertools
    from dataclasses import replace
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
    # Both stores (dual writes): the count is SQLite's, both lose the version.
    assert cleanup.delete(s, gid, ["5.0"], clickhouse=ch) == 3
    assert stored() == {"events": {"5.1": 3, "5.2": 3}, "tally": {"5.1": 3, "5.2": 3}}
    _same(cleanup.versions(s, gid), ch_versions.versions(ch, s, gid))

    # Events in ClickHouse only: SQLite isn't read (its archive check included) or changed.
    monkeypatch.setattr(s, "settings", replace(s.settings, events_store="clickhouse"))
    monkeypatch.setattr(cleanup, "_require_unarchived", lambda connection: pytest.fail("read"))
    assert cleanup.delete(s, gid, ["5.1"], clickhouse=ch) == 3
    assert stored() == {"events": {"5.2": 3}, "tally": {"5.2": 3}}
    assert [row["app_version"] for row in cleanup.versions(s, gid)["versions"]] == ["5.1", "5.2"]
    with pytest.raises(RuntimeError):
        cleanup.delete(s, gid, ["5.2"])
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
        report = golden(
            lambda: acquisition_report.report(s, sourced, start, end, {}, *days, group_by)
        )
        _same(report, ch_acquisition.report(ch, s, sourced, start, end, {}, *days, group_by))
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
        expected = golden(
            lambda: acquisition_report.cohorts(
                s, sourced, start, end, {}, *_days(start, end), campaign, source
            )
        )
        _same(
            expected,
            ch_acquisition.cohorts(
                ch, s, sourced, start, end, {}, *_days(start, end), campaign, source
            ),
        )
    sqlite, reads = same_answer(
        apps,
        f"/v1/games/{sourced}/insights/acquisition/cohorts",
        start="2026-10-01",
        end="2026-10-10",
        cohort="C1",
        cohort_source="unityads_int",
    )
    _same(sqlite, reads)
    assert sqlite["days"]
