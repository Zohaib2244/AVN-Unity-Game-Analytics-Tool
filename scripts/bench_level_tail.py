"""Time and size the website's Levels reads on a synthetic long-tail game (levels up to 30,000).

    scripts/bench_level_tail.py [--heavy N] [--mid N] [--deep N] [--group on|off] [--keep DIR]

`--group on` asks as the website does (group_tail=true), `off` as NutBot and MCP do. Each read also
prints how many ClickHouse queries it issued and how many of them scanned the events table.
`--keep DIR` keeps the throwaway server's data in DIR and loads the game only the first time, so
a big game is built once and timed again after a code change.

Starts a throwaway ClickHouse server (the pinned binary from scripts/setup.sh), loads
tests/synthetic_long_tail.py and prints, for the Levels chart (`view=summary`), the Levels table's
first page and the features tab (`shape=columns`), the rows, the JSON bytes and the seconds each
read takes. Nothing here touches real data.
"""

import argparse
import contextlib
import json
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from ch_server import local_server  # noqa: E402
from synthetic import ANCHOR  # noqa: E402
from synthetic_long_tail import load  # noqa: E402

from avn_analytics import ch  # noqa: E402
from avn_analytics.auth import Accounts  # noqa: E402
from avn_analytics.ch.pages import levels  # noqa: E402
from avn_analytics.config import Settings  # noqa: E402
from avn_analytics.models import GameCreate, timestamp  # noqa: E402
from avn_analytics.storage import Storage  # noqa: E402

MEMORY = 2 * 1024**3
VERBOSE = False


class Counted:
    """Counts the reads of one ClickHouse client (every `read` call, and those that scan events)."""

    def __init__(self, clickhouse):
        self.queries = 0
        self.scans = 0
        self.log = []
        original = type(clickhouse).read
        counted = self

        def read(client, sql, *args, **options):
            counted.queries += 1
            counted.scans += " FROM events" in sql or "\nFROM events" in sql or "events AS" in sql
            began = time.perf_counter()
            try:
                return original(client, sql, *args, **options)
            finally:
                counted.log.append((time.perf_counter() - began, " ".join(sql.split())[:90]))

        type(clickhouse).read = read


def measure(label, call, rows, counted):
    counted.queries = counted.scans = 0
    counted.log.clear()
    began = time.perf_counter()
    answer = call()
    seconds = time.perf_counter() - began
    size = len(json.dumps(answer, separators=(",", ":")))
    print(
        f"{label:<22} rows={rows(answer):>6} bytes={size:>10,} seconds={seconds:6.1f}"
        f" queries={counted.queries} event_scans={counted.scans}"
    )
    if VERBOSE:
        for took, text in counted.log:
            if took >= 0.3:
                print(f"    {took:6.2f}s  {text}")
    return answer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--heavy", type=int, default=3000)
    parser.add_argument("--mid", type=int, default=250)
    parser.add_argument("--deep", type=int, default=40)
    parser.add_argument("--group", choices=("on", "off"), default="on")
    parser.add_argument("--keep", type=Path, help="keep the server's data here and reuse it")
    parser.add_argument("--queries", action="store_true", help="list each read's slow queries")
    options = parser.parse_args()
    global VERBOSE
    VERBOSE = options.queries
    with contextlib.ExitStack() as stack:
        scratch = options.keep or Path(stack.enter_context(tempfile.TemporaryDirectory()))
        scratch.mkdir(parents=True, exist_ok=True)
        game_file = scratch / "game.txt"
        url, _ = stack.enter_context(local_server(scratch / "ch", query_memory=MEMORY))
        settings = Settings(
            data_dir=scratch,
            admin_token="x" * 40,
            clickhouse_url=url,
            clickhouse_password="temporary-test-writer",
            clickhouse_read_password="temporary-test-reader",
            clickhouse_database="bench_kept" if options.keep else f"bench_{uuid4().hex}",
            query_seconds=120,
            query_memory=MEMORY,
        )
        clickhouse = stack.enter_context(ch.connect(settings))
        storage = Storage(settings, clickhouse=clickhouse)
        storage.initialize()
        Accounts(storage, settings).initialize()
        if game_file.exists():
            game = game_file.read_text().strip()
        else:
            game = storage.register_game(
                GameCreate(name="Tail", bundle_id="com.avn.tail", platform="android")
            )["id"]
            began = time.perf_counter()
            count = load(
                clickhouse, storage, game, heavy=options.heavy, mid=options.mid, deep=options.deep
            )
            print(f"loaded {count:,} events in {time.perf_counter() - began:.0f} s")
            game_file.write_text(game)
        counted = Counted(clickhouse)
        window = (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR))
        extra = {"group_tail": True} if options.group == "on" else {}
        measure(
            "chart (view=summary)",
            lambda: levels.level_progress(
                clickhouse, storage, game, *window, view="summary", labels=False, **extra
            ),
            lambda a: len(a["levels"]),
            counted,
        )
        measure(
            "table (limit=100)",
            lambda: levels.level_progress(
                clickhouse, storage, game, *window, limit=100, labels=False
            ),
            lambda a: len(a["levels"]),
            counted,
        )
        measure(
            "features (columns)",
            lambda: levels.features_columns(
                levels.level_features(clickhouse, storage, game, *window, **extra)
            ),
            lambda a: len(a["columns"]["level"]),
            counted,
        )


if __name__ == "__main__":
    main()
