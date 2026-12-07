"""Old (SQLite) and new (ClickHouse) answers of the pages moved to ClickHouse, side by side.

Reads only. Run it inside the running admin container, so it uses the same Python, data and
ClickHouse settings as the website (from the folder with compose.yaml):

    docker compose exec -T admin python - --game <game id> < scripts/ch_compare.py

Options (all optional):

    --game ID        a game to compare (repeat for several; default: every game)
    --days N         a range of the last N days, today included (repeat; default: 7 and 30)
    --from DAY --to DAY
                     one more range, YYYY-MM-DD to YYYY-MM-DD (both included)
    --pages A,B      only these pages (default: all; names below)
    --all-data       include editor and development data (default: hidden, as the website)
    --offset MIN     the viewer's time zone offset in minutes (default 0)
    --skip-sqlite    time ClickHouse only (when the SQLite page is too slow to wait for)

For each page, game and range it prints both times and whether the answers are the same. When
they are not, it says whether only the differences docs/clickhouse/DIFFERENCES.md expects are
left (rows that tie in another order, a value sent as a number shown as text) and shows the first
differences. File sizes on disk are left out. The exit code is 1 when any page
differs beyond those expected differences. A game that receives events while the script runs
can differ in its newest numbers (today, the live meter) between the two calls.

SQLite databases are opened read-only, and ClickHouse is read with the read-only user and its
query limits. It uses CPU and disk like opening the pages would, so run it when nobody is busy
on the dashboard. The SQLite side of a big game can take minutes per page (that is why the pages
moved); use --pages or --skip-sqlite to keep a run short.

To add a page: add a Page to PAGES with its SQLite and ClickHouse functions (both get the same
Case), and say whether it reads a date range.
"""

import argparse
import json
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

from avn_analytics import (
    ch,
    churn_risk,
    ingest_meter,
    insights,
    segment_performance,
    session_report,
    session_state,
    website,
)
from avn_analytics.ch.pages import churn as ch_churn
from avn_analytics.ch.pages import compare_wave_c
from avn_analytics.ch.pages import performance as ch_performance
from avn_analytics.ch.pages import sessions as ch_sessions
from avn_analytics.ch.pages import summary as ch_summary
from avn_analytics.config import Settings
from avn_analytics.storage import Storage

HIDE_TEST = {"exclude_environments": list(insights.TEST_ENVIRONMENTS)}  # the website's default
SHOWN_DIFFERENCES = 8


@dataclass(frozen=True)
class Case:
    """One question: the games in view, one game, a range (None for pages without one), the
    dashboard filters, the viewer's offset and the moment both sides answer as of."""

    games: tuple
    game: str | None
    start: str | None
    end: str | None
    filters: dict = field(default_factory=dict)
    offset: int = 0
    now: datetime | None = None


@dataclass(frozen=True)
class Page:
    name: str
    label: str
    sqlite: object  # (storage, case) -> answer
    clickhouse: object  # (clickhouse, storage, case) -> answer
    ranged: bool = True  # asked once per range; False: once per game
    whole: bool = False  # asked once for all the chosen games together (the Games list)
    # Fields both sides read from the same place outside the events (file sizes on disk), which
    # can change between the two calls: left out of the comparison.
    ignore: tuple = ()


PAGES = [
    Page(
        "games",
        "Games list totals",
        lambda storage, case: website.overview(storage, set(case.games), case.offset),
        lambda clickhouse, storage, case: website.overview(
            storage, set(case.games), case.offset, clickhouse=clickhouse
        ),
        ranged=False,
        whole=True,
        ignore=("storage_bytes",),
    ),
    Page(
        "live",
        "Live meter",
        lambda storage, case: ingest_meter.ingest_meter(storage, case.game, case.now),
        lambda clickhouse, storage, case: ingest_meter.ingest_meter(
            storage, case.game, case.now, clickhouse=clickhouse
        ),
        ranged=False,
        ignore=("stored_bytes",),
    ),
    Page(
        "overview",
        "Overview",
        lambda storage, case: insights.summary(
            storage, case.game, case.start, case.end, case.filters, case.offset
        ),
        lambda clickhouse, storage, case: ch_summary.summary(
            clickhouse, storage, case.game, case.start, case.end, case.filters, case.offset
        ),
    ),
    Page(
        "sessions",
        "Sessions",
        lambda storage, case: session_report.report(
            storage, case.game, case.start, case.end, case.filters, case.offset
        ),
        lambda clickhouse, storage, case: ch_sessions.report(
            clickhouse, storage, case.game, case.start, case.end, case.filters, case.offset
        ),
    ),
    Page(
        "performance",
        "Performance",
        lambda storage, case: segment_performance.report(
            storage, case.game, case.start, case.end, case.filters
        ),
        lambda clickhouse, storage, case: ch_performance.report(
            clickhouse, storage, case.game, case.start, case.end, case.filters
        ),
    ),
    Page(
        "churn",
        "Churn risk",
        lambda storage, case: churn_risk.at_risk(storage, case.game),
        lambda clickhouse, storage, case: ch_churn.at_risk(clickhouse, storage, case.game),
        ranged=False,
    ),
]
PAGES += [Page(**entry) for entry in compare_wave_c.ENTRIES]


@contextmanager
def read_only(path, **_options):
    """Like Storage.connect, but SQLite refuses every write (summary catch-ups just skip)."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def stamp(day):
    return datetime(day.year, day.month, day.day, tzinfo=UTC).isoformat(timespec="microseconds")


def differences(expected, actual, path=""):
    """Where two JSON answers differ, as short lines. Numbers compare by value (0 == 0.0)."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        lines = []
        for key in sorted(expected.keys() | actual.keys(), key=str):
            if key not in expected or key not in actual:
                lines.append(f"{path}.{key}: only in {'ClickHouse' if key in actual else 'SQLite'}")
            else:
                lines += differences(expected[key], actual[key], f"{path}.{key}")
        return lines
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f"{path}: {len(expected)} items in SQLite, {len(actual)} in ClickHouse"]
        pairs = enumerate(zip(expected, actual, strict=True))
        return [line for i, (a, b) in pairs for line in differences(a, b, f"{path}[{i}]")]
    if expected != actual or isinstance(expected, bool) is not isinstance(actual, bool):
        return [f"{path}: SQLite {expected!r:.80}, ClickHouse {actual!r:.80}"]
    return []


def settled(value):
    """The answer with every list sorted and every number as text, to tell the differences
    DIFFERENCES.md expects (rows that tie in another order, a value sent as a number shown as
    text) from any other."""
    if isinstance(value, dict):
        return {key: settled(item) for key, item in value.items()}
    if isinstance(value, list):
        items = [settled(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else str(value)
    return value


def without(value, ignore):
    """The answer without the ignored fields, at any depth."""
    if isinstance(value, dict):
        return {key: without(item, ignore) for key, item in value.items() if key not in ignore}
    if isinstance(value, list):
        return [without(item, ignore) for item in value]
    return value


def timed(work):
    began = time.perf_counter()
    try:
        return work(), time.perf_counter() - began, None
    except Exception as error:  # report it and carry on with the next page
        return None, time.perf_counter() - began, f"{type(error).__name__}: {error}"


def compare(page, storage, clickhouse, case, skip_sqlite):
    """Ask both sides one question; print one line (and the differences). True when it differs."""
    old = (None, 0.0, "skipped") if skip_sqlite else timed(lambda: page.sqlite(storage, case))
    new = timed(lambda: page.clickhouse(clickhouse, storage, case))
    days = f"{case.start[:10]} .. {case.end[:10]}" if case.start else "all data"
    sqlite_time = "skipped" if skip_sqlite else f"{old[1]:7.1f} s"
    print(
        f"  {page.label:<18} {days:<24} SQLite {sqlite_time:>9}   ClickHouse {new[1]:6.2f} s   ",
        end="",
    )
    if new[2]:
        print(f"ClickHouse failed: {new[2]}")
        return True
    if skip_sqlite:
        print("(not compared)")
        return False
    if old[2]:
        print(f"SQLite failed: {old[2]}")
        return False
    expected, actual = (
        without(json.loads(json.dumps(answer, default=str)), page.ignore)
        for answer in (old[0], new[0])
    )
    found = differences(expected, actual)
    if not found:
        print("same")
        return False
    if not differences(settled(expected), settled(actual)):
        print(f"same apart from {len(found)} expected differences (order of ties, number as text;")
        print(f"{'':>6}see DIFFERENCES.md): {'; '.join(found[:3])}")
        return False
    print(f"DIFFERENT ({len(found)} places)")
    for line in found[:SHOWN_DIFFERENCES]:
        print(f"      {line}")
    if len(found) > SHOWN_DIFFERENCES:
        print(f"      ... and {len(found) - SHOWN_DIFFERENCES} more")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--game", action="append", default=[])
    parser.add_argument("--days", action="append", type=int, default=[])
    parser.add_argument("--from", dest="first", type=date.fromisoformat)
    parser.add_argument("--to", dest="last", type=date.fromisoformat)
    parser.add_argument("--pages", default=",".join(page.name for page in PAGES))
    parser.add_argument("--all-data", action="store_true")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--skip-sqlite", action="store_true")
    options = parser.parse_args(argv)

    chosen = options.pages.split(",")
    unknown = sorted(set(chosen) - {page.name for page in PAGES})
    if unknown:
        parser.error(f"unknown pages {unknown}; choose from {[page.name for page in PAGES]}")
    pages = [page for page in PAGES if page.name in chosen]
    today = datetime.now(UTC).date()
    ranges = [
        (stamp(today - timedelta(days=days - 1)), stamp(today + timedelta(days=1)))
        for days in options.days or [7, 30]
    ]
    if options.first and options.last:
        ranges.append((stamp(options.first), stamp(options.last + timedelta(days=1))))

    settings = Settings.from_env()
    storage = Storage(settings)
    storage.connect = read_only
    games = {game["id"]: game for game in storage.list_games()}
    wanted = options.game or list(games)
    missing = [game_id for game_id in wanted if game_id not in games]
    if missing:
        parser.error(f"no such games: {missing}")
    # Both sides answer as of the same moment (session states, the live meter).
    now = datetime.now(UTC)
    session_state.clock = lambda: now
    base = Case(
        games=tuple(wanted),
        game=None,
        start=None,
        end=None,
        filters={} if options.all_data else HIDE_TEST,
        offset=options.offset,
        now=now,
    )

    differs = False
    with ch.connect(settings, apply_migrations=False) as clickhouse:
        if clickhouse is None:
            sys.exit("AVN_CLICKHOUSE_URL is not set: nothing to compare with.")
        hidden = "all data" if options.all_data else "editor & development hidden"
        print(f"SQLite {sqlite3.sqlite_version} vs ClickHouse · {hidden} · offset {base.offset}\n")
        for page in (page for page in pages if page.whole):
            differs |= compare(page, storage, clickhouse, base, options.skip_sqlite)
        for game_id in wanted:
            print(f"\n{games[game_id]['name']} · {games[game_id]['platform']}  ({game_id})")
            for page in (page for page in pages if not page.whole):
                for start, end in ranges if page.ranged else [(None, None)]:
                    case = replace(base, game=game_id, start=start, end=end)
                    differs |= compare(page, storage, clickhouse, case, options.skip_sqlite)
    sys.exit(1 if differs else 0)


if __name__ == "__main__":
    main()
