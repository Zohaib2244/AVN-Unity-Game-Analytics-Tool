"""Install-source segments and Players chips answered from the kept player rows give exactly what
the all-history subqueries give, and no longer switch the hourly rows off."""

from datetime import timedelta

import pytest
from parity import make_storage
from player_data import extra_batches, ingest_game
from synthetic import ANCHOR

from avn_analytics import (
    activity,
    events,
    insights,
    player_chips,
    player_lifetime,
    segments,
    summaries,
)
from avn_analytics.models import Batch, GameCreate, timestamp

CHIPS = (
    [{"kind": "media_source", "values": ["unityads_int", "organic"]}],
    [{"kind": "campaign", "values": ["camp_1", "campaign_2"]}],
    [{"kind": "install_type", "value": "paid"}],
    [{"kind": "install_type", "value": "none"}],
    [{"kind": "installed", "from": "2026-09-05", "to": "2026-09-12"}],
    [{"kind": "earned", "min": 0.01}],
    [{"kind": "earned", "max": 0.02}],
    [{"kind": "earned", "min": 0.005, "max": 0.05}],
    [{"kind": "highest_level", "min": 3}],
    [{"kind": "stopped_on", "level": 3}],
    [{"kind": "last_seen", "within_days": 120}],
    [{"kind": "last_seen", "more_than_days": 80}],
    [{"kind": "ad_format", "values": ["Interstitial"]}],
    [{"kind": "ad_network", "values": ["AppLovin"]}],
    [{"kind": "ad_creative", "values": ["cr1", "cr2"]}],
    [{"kind": "media_source", "values": ["applovin_int"]}, {"kind": "earned", "min": 0.001}],
    [{"kind": "days_active", "min": 2}],  # not kept: read from the facts, and so is the rest
)
SOURCE_SEGMENTS = (
    {"media_source": ["unityads_int", "organic"]},
    {"campaign": ["camp_0"]},
    {"unattributed": True},
    {"attribution_status": ["Non-organic"]},
    {"channel": ["unity"], "media_source": ["unityads_int"]},
)


def _game(storage, name="segments"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _filters():
    chosen = [{"segments": segments.parse(item)} for item in SOURCE_SEGMENTS]
    chosen += [{"segments": player_chips.conditions(chips)} for chips in CHIPS]
    return chosen


def _windows(offset):
    end = (ANCHOR + timedelta(days=1)).replace(hour=0) - timedelta(minutes=offset)
    for days in (21, 7) if offset == 0 else (14,):
        yield timestamp(end - timedelta(days=days)), timestamp(end)


def _answers(storage, game_id, offsets=(0, 300)):
    answers = {}
    for index, chosen in enumerate(_filters()):
        for offset in offsets:
            for start, end in _windows(offset):
                key = (index, offset, start)
                answers[("summary", *key)] = insights.summary(
                    storage, game_id, start, end, chosen, offset
                )
                answers[("events", *key)] = events.overview(
                    storage, game_id, start, end, chosen, offset
                )
        start, end = next(_windows(0))
        answers[("players", index)] = insights.players(storage, game_id, start, end, chosen)
    return answers


@pytest.fixture
def pair(tmp_path):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    live = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, player_rollup=False
    )
    game_id = _game(kept)
    ingest_game(kept, game_id, events=2500, seed=5, days=20)
    return kept, live, game_id


def _refresh(storage, game_id, summary, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return summary.refresh(connection, **limits)


def test_segments_answer_from_the_player_rows_at_every_cursor_state(pair, monkeypatch):
    kept, live, game_id = pair
    monkeypatch.setattr(player_lifetime, "refreshed", lambda *args: None)
    _refresh(kept, game_id, activity.SUMMARY)
    seen = []
    real = segments.kept_clause

    def spy(*args, **kwargs):
        found = real(*args, **kwargs)
        seen.append(found is not None)
        return found

    monkeypatch.setattr(segments, "kept_clause", spy)
    # nothing kept: the whole game is the live tail
    assert _answers(kept, game_id) == _answers(live, game_id)
    assert any(seen)
    # part kept
    _refresh(kept, game_id, player_lifetime.SUMMARY, max_rows=700, chunk_rows=300)
    assert _answers(kept, game_id) == _answers(live, game_id)
    # all kept
    _refresh(kept, game_id, player_lifetime.SUMMARY)
    assert _answers(kept, game_id) == _answers(live, game_id)
    # newer facts live above the cursor, hourly rows behind too
    for country, batch in extra_batches(seed=41, players=15, days=12):
        kept.ingest(game_id, Batch.model_validate(batch), country=country)
    assert _answers(kept, game_id) == _answers(live, game_id)
    _refresh(kept, game_id, player_lifetime.SUMMARY)
    _refresh(kept, game_id, activity.SUMMARY)
    assert _answers(kept, game_id) == _answers(live, game_id)


def test_a_summarised_segment_keeps_the_hourly_rows(pair):
    kept, live, game_id = pair
    _refresh(kept, game_id, activity.SUMMARY)
    _refresh(kept, game_id, player_lifetime.SUMMARY)
    start, end = next(_windows(0))
    with kept.connect(kept.game_path(game_id)) as connection:
        # outside a snapshot there is no cursor to hold: segments read the facts
        source = insights.read_source(kept, connection)
        assert source.players_kept and source.players_through is None
        chosen = {"segments": segments.parse({"media_source": ["unityads_int"]})}
        assert insights.rollup_through(connection, source, start, end, chosen) is None
        # inside one the cursor is read with the rows
        with summaries.reading(connection, lambda: insights.read_source(kept, connection)) as seen:
            assert seen.players_through is not None
            assert insights.rollup_through(connection, seen, start, end, chosen) is not None
            # an event the rows don't keep still reads the facts
            other = {"segments": [{"event": "session_end"}]}
            assert insights.rollup_through(connection, seen, start, end, other) is None
        assert insights.rollup_ready(connection, source, start, end, chosen)
    with live.connect(live.game_path(game_id)) as connection:
        source = insights.read_source(live, connection)
        assert source.players_through is None and not source.players_kept
        chosen = {"segments": segments.parse({"media_source": ["unityads_int"]})}
        assert not insights.rollup_ready(connection, source, start, end, chosen)
