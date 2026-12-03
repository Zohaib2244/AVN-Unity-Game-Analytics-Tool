"""Readers moved onto the kept player rows (player_lifetime.py) give exactly what the readers of
the facts give: retention, churn risk, Acquisition and LTV, Who stays, Ad impact, chip counts."""

from datetime import timedelta

import pytest
from parity import make_storage
from player_data import extra_batches, ingest_game
from synthetic import ANCHOR

from avn_analytics import (
    acquisition,
    activity,
    ads,
    churn_risk,
    insights,
    player_chips,
    player_lifetime,
    segments,
    separators,
)
from avn_analytics.models import Batch, GameCreate, timestamp

HIDE_TEST = {"exclude_environments": insights.TEST_ENVIRONMENTS}
FILTERS = (
    {},
    HIDE_TEST,
    {"countries": ["US", "IN"], "platforms": ["android"]},
    {"exclude_app_versions": ["1.5.0"], **HIDE_TEST},
    {"app_versions": ["1.0.0", "1.1.0", "1.2.0", "1.3.0"]},
    {"segments": segments.parse({"media_source": ["unityads_int", "organic"]})},
    {"segments": player_chips.conditions([{"kind": "earned", "min": 0.001}]), **HIDE_TEST},
)
OFFSETS = (0, 300, -420, 330)  # 330 is not whole hours: read from the facts


def _game(storage, name="reads"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _windows(offset):
    end = (ANCHOR + timedelta(days=1)).replace(hour=0) - timedelta(minutes=offset)
    for days in (21, 8):
        yield timestamp(end - timedelta(days=days)), timestamp(end)


def _refresh(storage, game_id, summary, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return summary.refresh(connection, **limits)


@pytest.fixture
def pair(tmp_path):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, player_rollup=False
    )
    game_id = _game(kept)
    ingest_game(kept, game_id, events=2500, seed=5, days=20)
    return kept, live, game_id


def _states(kept, live, game_id, answers, monkeypatch):
    """The same answers from the kept rows and from the facts, with nothing kept, part kept, all
    kept, newer facts above the cursor, and those kept too."""
    monkeypatch.setattr(player_lifetime, "refreshed", lambda *args: None)
    _refresh(kept, game_id, activity.SUMMARY)
    assert answers(kept, game_id) == answers(live, game_id), "nothing kept"
    _refresh(kept, game_id, player_lifetime.SUMMARY, max_rows=700, chunk_rows=300)
    assert answers(kept, game_id) == answers(live, game_id), "part kept"
    _refresh(kept, game_id, player_lifetime.SUMMARY)
    assert answers(kept, game_id) == answers(live, game_id), "all kept"
    for country, batch in extra_batches(seed=51, players=14, days=13):
        kept.ingest(game_id, Batch.model_validate(batch), country=country)
    assert answers(kept, game_id) == answers(live, game_id), "newer facts"
    _refresh(kept, game_id, player_lifetime.SUMMARY)
    assert answers(kept, game_id) == answers(live, game_id), "newer facts kept"


def _retention(storage, game_id):
    out = {}
    for index, chosen in enumerate(FILTERS):
        for offset in OFFSETS:
            for start, end in _windows(offset):
                out[(index, offset, start)] = insights.retention(
                    storage, game_id, start, end, chosen, offset
                )
    return out


def test_retention_from_the_player_rows(pair, monkeypatch):
    kept, live, game_id = pair
    seen = []
    real = insights.player_reads.retention_starts

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        seen.append(found is not None)
        return found

    monkeypatch.setattr(insights.player_reads, "retention_starts", spy)
    _states(kept, live, game_id, _retention, monkeypatch)
    assert any(seen) and not all(seen)  # whole-hour offsets from the rows, 330 from the facts
    answer = _retention(live, game_id)
    assert any(item["cohorts"] for item in answer.values())


def _churn(storage, game_id):
    storage.scans.clear() if hasattr(storage.scans, "clear") else None
    scan = churn_risk._scan(storage, game_id)
    return scan, churn_risk.members(storage, game_id, "any")


def test_churn_risk_from_the_player_rows(pair, monkeypatch):
    kept, live, game_id = pair
    used = []
    real = churn_risk.player_reads.churn_days

    def spy(*args, **kwargs):
        context = real(*args, **kwargs)
        used.append(context)
        return context

    monkeypatch.setattr(churn_risk.player_reads, "churn_days", spy)
    _states(kept, live, game_id, _churn, monkeypatch)
    assert used
    scan, _ = _churn(live, game_id)
    assert scan["totals"]["players"] > 10


def _acquisition(storage, game_id):
    out = {}
    for index, chosen in enumerate(FILTERS):
        for start, end in (
            *_windows(0),
            ("0001-01-01T00:00:00+00:00", "9999-01-01T00:00:00+00:00"),
        ):
            for group in acquisition.GROUPS:
                out[("acq", index, start, group)] = acquisition.acquisition(
                    storage, game_id, start, end, chosen, group
                )
            out[("ltv", index, start)] = acquisition.ltv(storage, game_id, start, end, chosen)
    return out


def test_acquisition_and_ltv_from_the_player_rows(pair, monkeypatch):
    kept, live, game_id = pair
    used = []
    real = acquisition.player_reads.acquisition_tables

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        used.append(found)
        return found

    monkeypatch.setattr(acquisition.player_reads, "acquisition_tables", spy)
    _states(kept, live, game_id, _acquisition, monkeypatch)
    assert "ok" in used
    answer = _acquisition(live, game_id)
    assert any(item.get("available") for item in answer.values())


@pytest.fixture
def crowd(tmp_path):
    """Enough first-time players for Who stays to have something to compare."""
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, player_rollup=False
    )
    game_id = _game(kept)
    ingest_game(kept, game_id, events=800, seed=9, days=20, players=260)
    return kept, live, game_id


def _impact(storage, game_id):
    out = {}
    for index, chosen in enumerate(FILTERS):
        for start, end in _windows(0):
            out[(index, start)] = ads.impact(storage, game_id, start, end, chosen)
    return out


def test_ad_impact_from_the_player_rows(crowd, monkeypatch):
    kept, live, game_id = crowd
    used = []
    real = ads.player_reads.impact_cohort

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        used.append(found is not None)
        return found

    monkeypatch.setattr(ads.player_reads, "impact_cohort", spy)
    _states(kept, live, game_id, _impact, monkeypatch)
    assert any(used)


def _who_stays(storage, game_id):
    out = {}
    for index, chosen in enumerate(FILTERS):
        for start, end in _windows(0):
            for outcome in separators.OUTCOMES:
                out[(index, start, outcome)] = separators.analyse(
                    storage, game_id, start, end, chosen, outcome, 1
                )
    return out


def test_who_stays_from_the_player_rows(crowd, monkeypatch):
    kept, live, game_id = crowd
    used = []
    real = separators.player_reads.who_stays_inputs

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        used.append(found is not None)
        return found

    monkeypatch.setattr(separators.player_reads, "who_stays_inputs", spy)
    _states(kept, live, game_id, _who_stays, monkeypatch)
    assert any(used)
    assert any(item.get("available") for item in _who_stays(live, game_id).values())


def _chips(storage, game_id):
    from test_player_segments import CHIPS

    out = {"options": player_chips.options(storage, game_id)}
    start, end = next(_windows(0))
    with storage.connect(storage.game_path(game_id)) as connection:
        players = [
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT player FROM analytics_facts WHERE player IS NOT NULL"
                " ORDER BY player LIMIT 60"
            )
        ]
    out["values"] = player_chips.player_values(storage, game_id, players)
    items = [{"id": str(i), "definition": {"chips": chips}} for i, chips in enumerate(CHIPS)]
    for chosen in ({}, HIDE_TEST):
        out[("counts", str(chosen))] = player_chips.counts(
            storage, game_id, start, end, chosen, items
        )
    for i, chips in enumerate(CHIPS):
        out[("members", i)] = player_chips.members(storage, game_id, chips)
    return out


def test_chip_options_counts_members_and_values_from_the_player_rows(pair, monkeypatch):
    kept, live, game_id = pair
    _states(kept, live, game_id, _chips, monkeypatch)
    answer = _chips(live, game_id)
    assert answer["options"]["campaign"] and answer["options"]["ad_creative"]
    assert any(answer[("members", i)] for i in range(6))


def _groups(storage, game_id):
    from avn_analytics import player_groups
    from avn_analytics.models import PlayerGroupsQuery

    now = ANCHOR + timedelta(days=3)
    out = {}
    for index, chosen in enumerate(({}, {"exclude_environments": ["editor", "development"]})):
        for days in (14, 6):
            start = (ANCHOR - timedelta(days=days)).date().isoformat()
            query = PlayerGroupsQuery.model_validate(
                {
                    "start": start,
                    "end": ANCHOR.date().isoformat(),
                    "filters": chosen,
                    "entry_level": None,
                    "behavior": {
                        "kind": "event_count",
                        "event": {"event": "AD_ANALYSIS"},
                        "split": 0,
                        "window_minutes": 600,
                    },
                    "outcome": {
                        "kind": "event",
                        "event": {"event": "session_start"},
                        "window_hours": 240,
                    },
                }
            ).model_dump()
            out[(index, days)] = player_groups.compare(
                storage,
                game_id,
                timestamp(ANCHOR - timedelta(days=days)),
                timestamp(ANCHOR),
                query,
                now=now,
            )
    return out


def test_player_groups_first_seen_from_the_player_rows(pair, monkeypatch):
    kept, live, game_id = pair
    _states(kept, live, game_id, _groups, monkeypatch)
    answer = _groups(live, game_id)
    assert any(item["counts"]["eligible"] for item in answer.values())
