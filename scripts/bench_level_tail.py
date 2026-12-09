"""Time and size the website's Levels reads on a synthetic long-tail game (levels up to 30,000).

    scripts/bench_level_tail.py [--heavy N] [--mid N] [--deep N] [--group on|off]

`--group on` asks as the website does (group_tail=true), `off` as NutBot and MCP do.

Starts a throwaway ClickHouse server (the pinned binary from scripts/setup.sh), loads
tests/synthetic_long_tail.py and prints, for the Levels chart (`view=summary`), the Levels table's
first page and the features tab (`shape=columns`), the rows, the JSON bytes and the seconds each
read takes. Nothing here touches real data.
"""

import argparse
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


def measure(label, call, rows):
    began = time.perf_counter()
    answer = call()
    seconds = time.perf_counter() - began
    size = len(json.dumps(answer, separators=(",", ":")))
    print(f"{label:<28} rows={rows(answer):>6} bytes={size:>10,} seconds={seconds:6.1f}")
    return answer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--heavy", type=int, default=3000)
    parser.add_argument("--mid", type=int, default=250)
    parser.add_argument("--deep", type=int, default=40)
    parser.add_argument("--group", choices=("on", "off"), default="on")
    options = parser.parse_args()
    with (
        tempfile.TemporaryDirectory() as scratch,
        local_server(Path(scratch) / "ch", query_memory=MEMORY) as (url, _),
    ):
        settings = Settings(
            data_dir=Path(scratch),
            admin_token="x" * 40,
            clickhouse_url=url,
            clickhouse_password="temporary-test-writer",
            clickhouse_read_password="temporary-test-reader",
            clickhouse_database=f"bench_{uuid4().hex}",
            query_seconds=120,
            query_memory=MEMORY,
        )
        with ch.connect(settings) as clickhouse:
            storage = Storage(settings, clickhouse=clickhouse)
            storage.initialize()
            Accounts(storage, settings).initialize()
            game = storage.register_game(
                GameCreate(name="Tail", bundle_id="com.avn.tail", platform="android")
            )["id"]
            began = time.perf_counter()
            count = load(
                clickhouse, storage, game, heavy=options.heavy, mid=options.mid, deep=options.deep
            )
            print(f"loaded {count:,} events in {time.perf_counter() - began:.0f} s")
            window = (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR))
            extra = {"group_tail": True} if options.group == "on" else {}
            measure(
                "chart (view=summary)",
                lambda: levels.level_progress(
                    clickhouse, storage, game, *window, view="summary", labels=False, **extra
                ),
                lambda a: len(a["levels"]),
            )
            measure(
                "table (limit=100)",
                lambda: levels.level_progress(
                    clickhouse, storage, game, *window, limit=100, labels=False
                ),
                lambda a: len(a["levels"]),
            )
            measure(
                "features (columns)",
                lambda: levels.features_columns(
                    levels.level_features(clickhouse, storage, game, *window, **extra)
                ),
                lambda a: len(a["columns"]["level"]),
            )


if __name__ == "__main__":
    main()
