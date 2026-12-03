"""Compare uncached Levels reads on the same synthetic game before and after a rebuild.

With the project's environment loaded (. scripts/_env.sh), run:
    .venv/bin/python scripts/benchmark_levels.py generate /path/to/new/scratch
    .venv/bin/python scripts/benchmark_levels.py rebuild /path/to/new/scratch
    .venv/bin/python scripts/benchmark_levels.py measure /path/to/new/scratch

Generate leaves 2,800 late facts live for the default 2,400 players. Generate on the
baseline revision, then run rebuild with the new summary version against the same data.
"""

import argparse
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import UUID

from avn_analytics import journeys, level_rows
from avn_analytics.auth import Accounts
from avn_analytics.config import Settings
from avn_analytics.models import Batch, GameCreate, timestamp
from avn_analytics.storage import Storage

MARKER = ".avn-levels-benchmark"
BASE = datetime(2026, 7, 1, tzinfo=UTC)


def generate(storage, players):
    game = storage.register_game(
        GameCreate(name="Benchmark", bundle_id="com.avn.benchmark", platform="android")
    )["id"]
    event_id = 0

    def ingest(player, session, attempts, *, late=False):
        nonlocal event_id
        day = player % 20 - (9 if player % 4 == 0 else 0) + session * 10
        origin = BASE + timedelta(days=day, hours=10)
        version = "2" if session and player % 6 else "1"
        context = {
            "device_id": f"player-{player:05d}",
            "session_id": f"session-{player:05d}-{session}",
            "platform": "android",
            "app_version": version,
            "build": version,
            "environment": "production" if player % 19 else "development",
        }
        events = []
        for attempt in attempts:
            level = 1 + (player * 19 + attempt) % 5000
            for index in range(8 if late else 20):
                event_id += 1
                if index in (0, 9):
                    name = "LEVEL_ANALYSIS"
                    params = {"STATE": "Start" if index == 0 else "Complete", "LEVEL_NUMBER": level}
                elif index == 11:
                    name = "AD_ANALYSIS"
                    params = {"STATE": "Show", "FORMAT": "Interstitial", "PLACEMENT": "End"}
                else:
                    name, params = "GAME_ACTION", {"LEVEL_NUMBER": level, "action": "Tap"}
                offset = attempt * 22 + index + (0.5 if late else 0)
                events.append(
                    {
                        "event_id": str(UUID(int=event_id)),
                        "name": name,
                        "params": params,
                        "client_ts": timestamp(origin + timedelta(seconds=offset)),
                    }
                )
        storage.ingest(
            game,
            Batch.model_validate({"context": context, "events": events}),
            country="US" if player % 3 else "DE",
        )

    began = perf_counter()
    for player in range(players):
        ingest(player, 0, range(17))
        ingest(player, 1, range(17, 35))
    with storage.connect(storage.game_path(game)) as connection:
        cursor = connection.execute("SELECT max(id) FROM analytics_facts").fetchone()[0]
    (storage.root / "cursor").write_text(str(cursor))
    for player in range(min(players, 350)):
        ingest(player, 1, (18,), late=True)
    print(f"Generated {event_id:,} events in {perf_counter() - began:.1f}s", flush=True)


def rebuild(storage, game, cursor):
    with storage.connect(storage.game_path(game)) as connection:
        summary = level_rows.SUMMARY
        through = summary.current(connection)
        began = perf_counter()
        chunks = []
        while through != cursor:
            remaining = cursor - (through or 0)
            if remaining < 0:
                raise SystemExit("The summary cursor has already passed the benchmark tail.")
            turn = perf_counter()
            through = summary.refresh(
                connection, max_rows=min(summary.chunk_rows, remaining), stop=lambda: True
            )
            chunks.append(perf_counter() - turn)
        if not chunks:
            return
        print(
            f"Rebuilt through {cursor:,} facts in {perf_counter() - began:.1f}s, "
            f"median/max chunk {median(chunks):.3f}/{max(chunks):.3f}s",
            flush=True,
        )


def measure(storage, game, cursor):
    with storage.connect(storage.game_path(game)) as connection:
        if level_rows.SUMMARY.current(connection) != cursor:
            raise SystemExit("Run rebuild to keep the benchmark facts through the target cursor.")
    start, end = timestamp(BASE), timestamp(BASE + timedelta(days=30))
    for name, extra in (("All versions", {}), ("Version 2", {"app_versions": ["2"]})):
        times = []
        for _ in range(3):
            began = perf_counter()
            result = journeys.level_progress(
                storage, game, start, end, {"environments": ["production"], **extra}
            )
            times.append(perf_counter() - began)
        digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        print(
            f"{name}: {[round(s, 3) for s in times]}s, {len(result['levels']):,} levels, {digest}"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("generate", "rebuild", "measure"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--players", type=int, default=2400)
    args = parser.parse_args()
    directory = args.directory.expanduser().resolve()
    if args.mode == "generate":
        if args.players < 1:
            parser.error("--players must be positive")
        directory.mkdir()
        (directory / MARKER).touch()
    if not (directory / MARKER).is_file():
        parser.error("directory must be created by this benchmark")

    settings = Settings(
        data_dir=directory, admin_token="b" * 40, analytics_read_mode="facts", read_cache_seconds=0
    )
    storage = Storage(settings)
    storage.initialize()
    Accounts(storage, settings).initialize()
    if args.mode == "generate":
        generate(storage, args.players)
    game = storage.list_games()[0]["id"]
    cursor = int((directory / "cursor").read_text())
    if args.mode != "measure":
        rebuild(storage, game, cursor)
    measure(storage, game, cursor)


if __name__ == "__main__":
    main()
