"""Randomized kept-vs-live parity for the Levels summary: ranges, offsets, filters, scopes,
levels, facts arriving out of time order, partial cursors and duplicated late sessions."""

import random
from datetime import timedelta
from uuid import uuid4

import pytest
from parity import HIDE_TEST, make_storage
from synthetic import ANCHOR, DICTIONARY, generate
from synthetic_sdk import generate as generate_sdk

from avn_analytics import journeys, level_rows
from avn_analytics.models import Batch, EventDefinition, GameCreate, timestamp

FILTERS = (
    {},
    HIDE_TEST,
    {"platforms": ["android"]},
    {"exclude_returners": [True], **HIDE_TEST},
    {"segments": [{"event": "first_open"}]},
    {"segments": [{"event": "first_open", "missing": True}], **HIDE_TEST},
    {"countries": ["US", "DE"]},
    {"exclude_app_versions": ["1.5"], "exclude_countries": ["US"]},
)


def _reads(storage, game_id, rng, count):
    out = {}
    for index in range(count):
        end = ANCHOR - timedelta(days=rng.randint(0, 20), minutes=rng.randint(-900, 900))
        start = end - timedelta(days=rng.randint(0, 25), minutes=rng.randint(1, 1439))
        filters = rng.choice(FILTERS)
        scope = rng.choice(("all", "all", "first_session"))
        span = (timestamp(start), timestamp(end))
        key = (index, span, repr(filters), scope)
        out[key] = journeys.level_progress(storage, game_id, *span, filters, scope)
        out[(*key, "f")] = journeys.level_features(storage, game_id, *span, filters, scope)
        level = rng.randint(1, 6)
        scan = journeys._level_scan(storage, game_id, *span, filters, scope, level=level)
        groups = scan["transitions"].get(level, {}).get("groups") or {}
        out[(*key, level)] = {
            group: sorted(rows, key=lambda r: (r["player"], r["exit_event"]))
            for group, rows in groups.items()
            if rows
        }
    return out


def _compare(kept, plain, game_id, seed, count, stage):
    got = _reads(kept, game_id, random.Random(seed), count)
    want = _reads(plain, game_id, random.Random(seed), count)
    bad = [key for key in want if got[key] != want[key]]
    assert not bad, (stage, bad[:5])


@pytest.mark.parametrize("sdk", (False, True))
@pytest.mark.parametrize("seed", (1, 2))
def test_fuzz_kept_levels_match_live(tmp_path, sdk, seed, monkeypatch):
    if seed == 1:
        # Blocks split by size as well as by start, hour and envelope.
        monkeypatch.setattr(level_rows, "MAX_BLOCK_EVENTS", 7)
    used = []
    original = level_rows.dashboard

    def spy(*args, **kwargs):
        found = original(*args, **kwargs)
        used.append(found is not None)
        return found

    monkeypatch.setattr(level_rows, "dashboard", spy)
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, level_rollup=False
    )
    game_id = kept.register_game(
        GameCreate(name="Fuzz", bundle_id="com.avn.fuzz", platform="android")
    )["id"]
    if not sdk:
        with kept.connect(kept.game_path(game_id)) as connection:
            for name, definition in DICTIONARY.items():
                kept.write_definition(connection, name, EventDefinition.model_validate(definition))
    rng = random.Random(seed)
    generator = generate_sdk if sdk else generate
    parts = []
    for country, batch in generator(1500, seed=seed + 10, days=22, batch_size=40):
        events = batch["events"]
        cut = rng.randint(1, max(1, len(events) - 1))
        for piece in (events[:cut], events[cut:]):
            if piece:
                parts.append((country, {**batch, "events": piece}))
    rng.shuffle(parts)  # late facts: arrival order unrelated to client time
    half = len(parts) // 2
    for country, batch in parts[:half]:
        kept.ingest(game_id, Batch.model_validate(batch), country=country)
    with kept.connect(kept.game_path(game_id)) as connection:
        level_rows.SUMMARY.refresh(connection, max_rows=10**9, chunk_rows=97)
    for country, batch in parts[half:]:
        kept.ingest(game_id, Batch.model_validate(batch), country=country)
    _compare(kept, plain, game_id, seed, 25, "half kept, late tail")
    with kept.connect(kept.game_path(game_id)) as connection:
        level_rows.SUMMARY.refresh(connection, max_rows=10**9, chunk_rows=53)
    _compare(kept, plain, game_id, seed + 100, 25, "all kept after late facts")
    for country, batch in parts[: len(parts) // 5]:
        events = [{**event, "event_id": str(uuid4())} for event in batch["events"]]
        again = {**batch, "events": events}
        kept.ingest(game_id, Batch.model_validate(again), country=country)
    with kept.connect(kept.game_path(game_id)) as connection:
        level_rows.SUMMARY.refresh(connection, max_rows=333, chunk_rows=41)
    _compare(kept, plain, game_id, seed + 200, 25, "partial cursor with duplicated late sessions")
    assert sum(used) > 50, used
