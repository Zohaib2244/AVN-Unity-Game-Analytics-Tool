"""Copy SQLite event receipts to ClickHouse and compare their game and day totals."""

import argparse
import math
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from uuid import UUID

from ..conditions import numeric_value
from ..config import Settings
from ..storage import Storage, full_event
from . import ClickHouse, connect
from .events import client_datetime, client_day, client_stamp, client_times, insert_events

BLOCK_ROWS = 5_000
_SUM_PARAM = "LEVEL_NUMBER"
_ALL = "ALL"
_SQLITE_TOTALS = """
    count(*), count(DISTINCT player), count(DISTINCT event_id),
    coalesce(min(client_us), 0), coalesce(max(client_us), 0), coalesce(sum(amount), 0)
"""


def _readonly(path: Path):
    connection = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    return closing(connection)


def _chunks(source, after: int, through: int, block_rows: int) -> Iterator[list[sqlite3.Row]]:
    while after < through:
        # Finish each statement before any ClickHouse work or pause. An idle connection
        # in autocommit mode does not hold a SQLite read transaction or pin the WAL.
        with closing(
            source.execute(
                """
            SELECT rowid, event_id, name, client_ts, server_ts, payload
            FROM events WHERE rowid > ? AND rowid <= ? ORDER BY rowid LIMIT ?
            """,
                (after, through, block_rows),
            )
        ) as cursor:
            chunk = cursor.fetchall()
        if not chunk:
            break
        yield chunk
        after = chunk[-1]["rowid"]


def _high_water(source) -> int:
    return source.execute("SELECT coalesce(max(rowid), 0) FROM events").fetchone()[0]


def _pause(pause_ms: int):
    if pause_ms:
        time.sleep(pause_ms / 1000)


def copy_game(
    clickhouse: ClickHouse,
    game_id: str,
    path: Path,
    *,
    pause_ms: int = 0,
    block_rows: int = BLOCK_ROWS,
) -> int:
    """Copy through the rowid present at the start. The next pass picks up new receipts."""
    progress = clickhouse.read(
        "SELECT last_rowid, last_event_id FROM backfill_progress FINAL WHERE game_id = {game:UUID}",
        {"game": game_id},
    ).result_rows
    inserted = 0
    with _readonly(path) as source:
        after = 0
        through = _high_water(source)
        if progress:
            last_rowid, last_event_id = progress[0]
            anchor = source.execute(
                "SELECT event_id FROM events WHERE rowid = ?", (last_rowid,)
            ).fetchone()
            if anchor is not None and anchor["event_id"] == last_event_id:
                after = last_rowid
        for chunk in _chunks(source, after, through, block_rows):
            inserted += len(
                insert_events(
                    clickhouse, game_id, [full_event(row) for row in chunk], asynchronous=False
                )
            )
            last = chunk[-1]
            clickhouse.writer.insert(
                "backfill_progress",
                [(game_id, last["rowid"], last["event_id"])],
                column_names=["game_id", "last_rowid", "last_event_id"],
                settings={"async_insert": 0},
            )
            _pause(pause_ms)
    return inserted


def _cutoff(path: Path) -> str | None:
    """The latest receipt time when verification starts. Both sides count only events received
    up to it, so events arriving into both stores while the (slow) SQLite side is read
    cannot make the totals disagree."""
    with _readonly(path) as source:
        row = source.execute(
            "SELECT server_ts FROM events WHERE rowid = (SELECT max(rowid) FROM events)"
        ).fetchone()
    return row[0] if row else None


def _sqlite_totals(
    clickhouse: ClickHouse, game_id: str, path: Path, pause_ms: int, cutoff: str | None = None
):
    # Keep only verification inputs in a temporary disk-backed SQLite database. Distinct
    # counts stay exact across chunks without a set of every event or player in Python.
    with _readonly(path) as source, closing(sqlite3.connect("")) as scratch:
        scratch.execute(
            "CREATE TABLE receipts "
            "(day TEXT, event_id TEXT, player TEXT, client_us INT, amount REAL)"
        )
        for chunk in _chunks(source, 0, _high_water(source), BLOCK_ROWS):
            envelopes = [full_event(row) for row in chunk]
            if cutoff is not None:
                envelopes = [env for env in envelopes if env["server_ts"] <= cutoff]
            if not envelopes:
                _pause(pause_ms)
                continue
            times = client_times(clickhouse, envelopes)
            values = []
            for envelope in envelopes:
                client_us, _ = client_stamp(envelope, times[envelope["client_ts"]])
                user = envelope.get("user_id")
                player = user if user is not None else envelope.get("device_id")
                values.append(
                    (
                        client_day(client_us).isoformat(),
                        envelope["event_id"],
                        player or None,
                        client_us,
                        numeric_value((envelope.get("params") or {}).get(_SUM_PARAM)),
                    )
                )
            with scratch:
                scratch.executemany("INSERT INTO receipts VALUES (?, ?, ?, ?, ?)", values)
            _pause(pause_ms)
        totals = scratch.execute(
            f"SELECT day, {_SQLITE_TOTALS} FROM receipts GROUP BY day "
            f"UNION ALL SELECT ?, {_SQLITE_TOTALS} FROM receipts",
            (_ALL,),
        ).fetchall()
    return {day: tuple(values) for day, *values in totals}


_ID_SLICES = 16


def _clickhouse_totals(clickhouse: ClickHouse, game_id: str, cutoff: str | None = None):
    """Exact totals per UTC day and for the whole game, holding at most one day's (or one
    slice of the game's) distinct IDs at a time. One query over every day of a big game
    went past the per-query memory cap (6.4M distinct event IDs)."""
    where = r"""
        game_id = {game:UUID}
        AND ({cutoff:Nullable(String)} IS NULL
             OR server_time <= parseDateTime64BestEffort({cutoff:Nullable(String)}, 6, 'UTC'))
    """
    base = {"game": game_id, "cutoff": cutoff}
    days = clickhouse.read(
        f"SELECT DISTINCT toString(toDate32(client_time)) FROM events WHERE {where}", base
    ).result_rows
    totals = {}
    for (day,) in sorted(days):
        (row,) = clickhouse.read(
            rf"""
            WITH trimBoth(params[{{param:String}}]) AS value, toFloat64OrZero(value) AS amount
            SELECT count(), uniqExactIf(player, player != ''), uniqExact(event_id),
                   min(toUnixTimestamp64Micro(client_time)),
                   max(toUnixTimestamp64Micro(client_time)),
                   sumKahanIf(amount, isFinite(amount) AND
                       match(value, '^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$'))
            FROM events FINAL WHERE {where} AND toString(toDate32(client_time)) = {{day:String}}
            """,
            {**base, "param": _SUM_PARAM, "day": day},
        ).result_rows
        totals[day] = tuple(row)
    if not totals:
        return totals
    players = ids = 0
    for part in range(_ID_SLICES):
        (row,) = clickhouse.read(
            f"""
            WITH {{part:UInt8}} AS part, {_ID_SLICES} AS slices
            SELECT uniqExactIf(player, player != '' AND cityHash64(player) % slices = part),
                   uniqExactIf(event_id, cityHash64(event_id) % slices = part)
            FROM events FINAL WHERE {where}
            """,
            {**base, "part": part},
        ).result_rows
        players += row[0]
        ids += row[1]
    rows = totals.values()
    totals[_ALL] = (
        sum(r[0] for r in rows), players, ids,
        min(r[3] for r in rows), max(r[4] for r in rows), math.fsum(r[5] for r in rows),
    )  # fmt: skip
    return totals


def verify_game(clickhouse: ClickHouse, game_id: str, path: Path, *, pause_ms: int = 0) -> bool:
    cutoff = _cutoff(path)
    expected = _sqlite_totals(clickhouse, game_id, path, pause_ms, cutoff)
    actual = _clickhouse_totals(clickhouse, game_id, cutoff)
    print(f"\nGame {game_id}")
    print(
        "UTC day    | Source     |   Events |  Players | Event IDs |"
        f" {'First client time (UTC)':27} | {'Last client time (UTC)':27} |"
        f" Sum {_SUM_PARAM} | Status"
    )
    matches = True
    empty = (0, 0, 0, 0, 0, 0.0)
    for day in [_ALL, *sorted((expected.keys() | actual.keys()) - {_ALL})]:
        left, right = expected.get(day, empty), actual.get(day, empty)
        same = left[:5] == right[:5] and math.isclose(
            left[5], right[5], rel_tol=1e-12, abs_tol=1e-9
        )
        matches &= same
        status = "ok" if same else "MISMATCH"
        for name, values in (("SQLite", left), ("ClickHouse", right)):
            count, players, ids, first, last, amount = values
            start = client_datetime(first).strftime("%Y-%m-%d %H:%M:%S.%f") if count else "-"
            end = client_datetime(last).strftime("%Y-%m-%d %H:%M:%S.%f") if count else "-"
            print(
                f"{day:10} | {name:10} | {count:8,} | {players:8,} | {ids:9,} | "
                f"{start:27} | {end:27} | {amount} | {status}"
            )

    ch_bytes = clickhouse.read(
        """SELECT sum(bytes_on_disk) FROM system.parts
           WHERE database = currentDatabase() AND table = 'events' AND active
             AND position(partition, {game:String}) > 0""",
        {"game": game_id},
    ).first_row[0]
    print(f"On disk (bytes) | SQLite database {path.stat().st_size} | ClickHouse events {ch_bytes}")
    return matches


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--game", type=UUID, help="registered game ID")
    group.add_argument("--all", action="store_true", help="every registered game")
    parser.add_argument("--verify-only", action="store_true", help="compare without copying")
    parser.add_argument("--pause-ms", type=int, default=0, help="pause after each SQLite block")
    args = parser.parse_args(argv)
    if args.pause_ms < 0:
        parser.error("--pause-ms must be nonnegative")

    settings = Settings.from_env()
    if not settings.clickhouse_url:
        parser.error("set AVN_CLICKHOUSE_URL")
    storage = Storage(settings)
    with _readonly(storage.root / "registry.sqlite3") as registry:
        if args.game:
            game_id = str(args.game)
            if registry.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None:
                parser.error(f"game {game_id} was not found")
            games = [game_id]
        else:
            games = [row["id"] for row in registry.execute("SELECT id FROM games")]
    games.sort(key=lambda game_id: storage.game_path(game_id).stat().st_size)
    matches = True
    with connect(settings, apply_migrations=not args.verify_only) as clickhouse:
        for game_id in games:
            path = storage.game_path(game_id)
            if not args.verify_only:
                inserted = copy_game(clickhouse, game_id, path, pause_ms=args.pause_ms)
                print(f"{game_id} | inserted {inserted:,} events", flush=True)
            matches &= verify_game(clickhouse, game_id, path, pause_ms=args.pause_ms)
    return 0 if matches else 1


if __name__ == "__main__":
    sys.exit(main())
