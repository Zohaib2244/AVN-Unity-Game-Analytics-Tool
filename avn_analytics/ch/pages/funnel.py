"""Funnels (`insights/funnel`, insights.funnel) from ClickHouse.

insights.funnel replays every step event of the range in Python, player by player: each player
(or each player's session) moves through the steps greedily, the first event matching the next
step counting, and a step later than the window after step 1 never counts; per player the
attempt that reached furthest is kept (the first made, of equals). Here each attempt is that
same state machine folded over the player's (or session's) step events in SQL (`arrayFold`, in
the order (client time, event ID)); ClickHouse's windowFunnel answers another question (the
furthest chain from any step-1 event), so it is not used.

Times are seconds as SQLite's unixepoch(client_ts, 'subsec') read them (`sqlite_seconds`), and
the time statistics (insights._times) are worked out from the sorted gaps in SQL with the same
floating-point steps as Python (a sequential sum), so they round the same. Python receives one
row per step, the dropped players' samples and at most BREAKDOWN_SEGMENTS + 1 segment rows.

Read with FINAL: a duplicate step event could count as the next step.
"""

from ... import insights
from ..filters import IDENTIFIED, SESSION, Binder, Scope, step_sql
from . import exact, rows, time_text

STATS = ("count", "total", "p25", "middle", "p75", "p90", "low", "high")


def sqlite_seconds(column):
    """SQL: unixepoch(<the time's text>, 'subsec') as SQLite works it out (analytics.seconds_sql):
    whole seconds as a double, the fraction capped at 0.999, rounded half up to milliseconds."""
    us = f"toUnixTimestamp64Micro({column})"
    seconds = f"intDiv({us}, 1000000)"
    fraction = f"({us} % 1000000)"
    minute_second = f"({seconds} % 60)"
    return (
        f"(toFloat64(({seconds} - {minute_second}) * 1000 + toInt64(({minute_second}"
        f" + least({fraction} / 1000000.0, 0.999)) * 1000 + 0.5)) / 1000.0)"
    )


def _stats(values):
    """SQL: insights._times's raw numbers of a sorted Array(Float64), as a tuple of STATS."""
    n = f"length({values})"

    def at(share):
        return f"{values}[least({n}, toUInt64(floor({share} * {n})) + 1)]"

    middle = (
        f"if({n} % 2 = 1, {values}[intDiv({n}, 2) + 1],"
        f" ({values}[intDiv({n}, 2)] + {values}[intDiv({n}, 2) + 1]) / 2)"
    )
    total = f"arrayFold((acc, x) -> acc + x, {values}, toFloat64(0))"
    return (
        f"({n}, {total}, {at(0.25)}, {middle}, {at(0.75)}, {at(0.9)}, {values}[1], {values}[{n}])"
    )


def _times(found):
    """insights._times from the raw numbers (None when there were none)."""
    found = dict(zip(STATS, found, strict=True))
    if not found["count"]:
        return None
    return {
        "count": found["count"],
        "average": round(found["total"] / found["count"], 1),
        "p25": round(found["p25"], 1),
        "median": round(found["middle"], 1),
        "p75": round(found["p75"], 1),
        "p90": round(found["p90"], 1),
        "min": round(found["low"], 1),
        "max": round(found["high"], 1),
    }


def _players(b, scope, steps, window, by_session, breakdown):
    """SQL: one row per player who matched step 1: `done` (steps reached), `times` (their
    seconds), `last` (the time of the last one) and `segment` (the breakdown value of the
    attempt's first event)."""
    count = len(steps)
    names = b.texts(sorted({step["event"] for step in steps}))
    matched = ", ".join(f"toUInt8({step_sql(b, step)})" for step in steps)
    segment = (
        f"toNullable(toString({breakdown}))" if breakdown else "CAST(NULL, 'Nullable(String)')"
    )
    key = SESSION if by_session else "CAST(NULL, 'Nullable(String)')"
    late = f"(acc.1 > 0 AND x.1 - acc.2 > {b.number(window)})" if window else "0"
    advance = (
        "(acc.1 + 1, if(acc.1 = 0, x.1, acc.2), arrayPushBack(acc.3, x.1), x.2,"
        " if(acc.1 = 0, x.4, acc.5), if(acc.1 = 0, (x.2, x.5), acc.6))"
    )
    start = (
        "(toUInt64(0), toFloat64(0), CAST([], 'Array(Float64)'),"
        " toDateTime64(0, 6, 'UTC'), CAST(NULL, 'Nullable(String)'),"
        " (toDateTime64(0, 6, 'UTC'), ''))"
    )
    fold = (
        f"arrayFold((acc, x) -> if(acc.1 = {count} OR {late} OR NOT x.3[acc.1 + 1], acc,"
        f" {advance}), arraySort(x -> (x.2, x.5), moves), {start})"
    )
    return f"""
        SELECT player, attempt.1 AS done, attempt.2 AS times, attempt.3 AS last,
               attempt.4 AS segment
        FROM (
            SELECT player,
                   argMin((state.1, state.3, state.4, state.5),
                          (-toInt64(state.1), state.6)) AS attempt
            FROM (
                SELECT player, {fold} AS state
                FROM (
                    SELECT events.player AS player, {key} AS attempt_key,
                           groupArray(({sqlite_seconds("events.client_time")},
                                       events.client_time, [{matched}], {segment},
                                       events.event_id)) AS moves
                    FROM {scope.from_sql}
                    WHERE {scope.where} AND {IDENTIFIED} AND events.name IN {names}
                    GROUP BY player, attempt_key) AS keyed
            )
            WHERE state.1 > 0
            GROUP BY player)"""


def funnel(clickhouse, storage, game_id, start, end, query):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    steps = query["steps"]
    count = len(steps)
    window = query["window_hours"] * 3600 if query.get("window_hours") else None
    breakdown = query.get("breakdown")
    b = Binder()
    scope = Scope(
        b, game_id, start, end, query.get("filters"), environment=breakdown == "environment"
    )
    dimension = scope.dimension(breakdown) if breakdown else None
    players = _players(b, scope, steps, window, query.get("scope") == "session", dimension)

    # Keep one gap aggregate expression regardless of the number of steps: expanding the
    # percentile expression once per step exceeds ClickHouse's AST limit at 100 steps.
    gap_rows = (
        rows(
            clickhouse,
            f"""SELECT i, {_stats("samples")} AS stats FROM (
            SELECT i, arraySort(groupArrayIf(times[i + 1] - times[i], done > i)) AS samples
            FROM ({players}) ARRAY JOIN range(1, {count}) AS i GROUP BY i) ORDER BY i""",
            b.values,
        )
        if count > 1
        else []
    )
    gaps = [(0,) * len(STATS) for _ in range(count)]
    for row in gap_rows:
        gaps[row["i"]] = row["stats"]
    complete = _stats(
        f"arraySort(groupArrayIf(times[{count}] - times[1], done = {count} AND {count} > 1))"
    )
    (totals,) = rows(
        clickhouse,
        f"""SELECT sumForEach(arrayMap(i -> toUInt64(i < done), range({count}))) AS reached,
                   {complete} AS complete,
                   uniqExact(ifNull(segment, 'None')) AS segments_total
            FROM ({players})""",
        b.values,
    )
    reached = list(totals["reached"]) or [0] * count
    dropped = {}
    for row in rows(
        clickhouse,
        f"""SELECT done, player, last FROM ({players})
            WHERE done < {count}
            ORDER BY done, last DESC, player
            LIMIT {insights.DROPPED_SAMPLE} BY done""",
        b.values,
    ):
        dropped.setdefault(row["done"] - 1, []).append(
            {"player": row["player"], "last_seen": time_text(row["last"])}
        )
    (dropped_counts,) = clickhouse.read(
        f"""SELECT sumForEach(arrayMap(i -> toUInt64(done = i + 1), range({count})))
            FROM ({players}) WHERE done < {count}""",
        b.values,
    ).result_rows[0]
    dropped_counts = list(dropped_counts) or [0] * count
    segments = []
    if breakdown:
        segments = [
            {"value": row["value"], "players": list(row["players"])}
            for row in rows(
                clickhouse,
                f"""SELECT ifNull(segment, 'None') AS value,
                           sumForEach(arrayMap(i -> toUInt64(i < done), range({count})))
                               AS players,
                           min(player) AS first
                    FROM ({players}) GROUP BY segment
                    ORDER BY players[1] DESC, first
                    LIMIT {insights.BREAKDOWN_SEGMENTS}""",
                b.values,
            )
        ]

    b = Binder()
    scope = Scope(b, game_id, start, end, query.get("filters"))
    (anonymous,) = clickhouse.read(
        f"SELECT count() FROM {scope.from_sql} WHERE {scope.where} AND NOT {IDENTIFIED}",
        b.values,
    ).result_rows[0]

    result = []
    for index, step in enumerate(steps):
        previous = reached[index - 1] if index else reached[0]
        last = index == count - 1
        result.append(
            {
                **step,
                "players": reached[index],
                "of_first": round(100 * reached[index] / reached[0], 1) if reached[0] else 0,
                "of_previous": round(100 * reached[index] / previous, 1) if previous else 0,
                "time_from_previous": _times(gaps[index]),
                "dropped": dropped_counts[index] if not last else 0,
                "dropped_sample": dropped.get(index, []) if not last else [],
            }
        )
    threshold = storage.analytics_thresholds(game_id)["funnels_min_players"]
    return {
        "steps": result,
        "time_to_complete": _times(totals["complete"]),
        "breakdown": breakdown,
        "segments": segments,
        "segments_total": totals["segments_total"] if breakdown else 0,
        "context": {
            "identified_players": reached[0] if reached else 0,
            "anonymous_events": anonymous,
            "minimum_players": threshold,
            "low_sample": bool(reached and 0 < reached[0] < threshold),
        },
    }
