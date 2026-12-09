"""A deterministic synthetic game whose levels run far past where most players stop.

Shaped like a long-running puzzle game: most players stop within the first thousand levels, a few
hundred reach the low thousands and a handful go on to level 30,000 (each plays only a slice of
the way), so the levels past the first thousand are each reached by only a few players. Events
are `level_start`, `level_fail` and `level_complete` rows with a `LEVEL_NUMBER` parameter (a
fail also a `FAIL_REASON`), some ad and power-up events, one session per 40 levels. Nothing here
is real data; `tests/test_ch_level_tail.py` and `scripts/bench_level_tail.py` use it.
"""

import random
from datetime import timedelta

from synthetic import ANCHOR


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def players(heavy, mid, deep, *, deep_levels, span, seed=7):
    """[(player id, first level, last level)]: `heavy` players start at level 1 and stop within
    the first thousand levels (a geometric stop); `mid` players play `span` consecutive levels
    somewhere between 1,001 and 10,000; `deep` players split the levels from 10,001 to
    `deep_levels` between them, one slice each (a player who resumes a long game plays only the
    levels of this window)."""
    rng = random.Random(seed)
    found = [(f"h{i:05d}", 1, min(1000, 1 + int(rng.expovariate(1 / 60)))) for i in range(heavy)]
    for i in range(mid):
        first = rng.randint(1_001, 9_000)
        found.append((f"m{i:04d}", first, first + span - 1))
    width = (deep_levels - 10_000) // deep if deep else 0
    found += [(f"d{i:03d}", 10_001 + i * width, 10_000 + (i + 1) * width) for i in range(deep)]
    return found


def events(
    heavy=300,
    mid=40,
    deep=3,
    *,
    deep_levels=30_000,
    span=300,
    fail_rate=0.2,
    days=20,
    seed=7,
    until=ANCHOR,
):
    """Event dicts (the ingest shape) for `players(...)`: each player plays their levels in
    order, failing some first (`fail_rate`) and completing most; the play ends before `until`."""
    rng = random.Random(seed + 1)
    start = until - timedelta(days=days)
    counter = 0
    for player, first, last in players(
        heavy, mid, deep, deep_levels=deep_levels, span=span, seed=seed
    ):
        moment = start + timedelta(minutes=rng.randint(0, days * 24 * 30))
        for level in range(first, last + 1):
            session = f"{player}-{level // 40}"
            names = ["level_start"]
            if rng.random() < fail_rate:
                names += ["level_fail", "level_start"]
            if rng.random() < 0.2:
                names.append("AD_ANALYSIS")
            if rng.random() < 0.1:
                names.append("POWERUP_ANALYSIS")
            if rng.random() < 0.93:
                names.append("level_complete")
            for name in names:
                counter += 1
                moment += timedelta(seconds=rng.randint(8, 70))
                params = {"LEVEL_NUMBER": level}
                if name == "level_fail":
                    params["FAIL_REASON"] = rng.choice(("out_of_moves", "out_of_time"))
                elif name == "AD_ANALYSIS":
                    params = {"STATE": "Show", "FORMAT": rng.choice(("Interstitial", "Rewarded"))}
                    params["PLACEMENT"] = "level_end"
                elif name == "POWERUP_ANALYSIS":
                    params = {"STATE": "Used", "POWERUP": rng.choice(("hammer", "bomb"))}
                yield {
                    "event_id": f"00000000-0000-4000-8000-{counter:012d}",
                    "device_id": player,
                    "session_id": session,
                    "app_version": "1.0.0",
                    "build": "1",
                    "platform": "android",
                    "environment": "production",
                    "name": name,
                    "params": params,
                    "client_ts": _stamp(moment),
                }


def insert_events(clickhouse, game, found):
    """Insert event dicts (the ingest shape, as `events()` makes them) into `game`; their count."""
    from avn_analytics.ch.events import _EVENT_TYPES, EventRow, row_for
    from avn_analytics.models import Batch, timestamp
    from avn_analytics.storage import received_event

    received = timestamp(ANCHOR)
    total = 0

    def flush(batch):
        nonlocal total
        rows = [
            row_for(received_event(event, received, "US", None), game)
            for event in Batch.model_validate(
                {"context": {"platform": "android"}, "events": batch}
            ).resolved
        ]
        clickhouse.writer.insert(
            "events",
            rows,
            column_names=EventRow._fields,
            column_type_names=_EVENT_TYPES,
            settings={"async_insert": 0, "max_partitions_per_insert_block": 240},
        )
        total += len(rows)

    batch = []
    for event in found:
        batch.append(event)
        if len(batch) == 500:  # the most a Batch holds
            flush(batch)
            batch = []
    if batch:
        flush(batch)
    return total


def load(clickhouse, storage, game, **options):
    """Insert the generated events of `events(**options)` into `game`; returns how many."""
    return insert_events(clickhouse, game, events(**options))
