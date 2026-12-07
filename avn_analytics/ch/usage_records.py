"""Usage logs and whole-day folds in ClickHouse."""

from collections import Counter
from threading import RLock

from .records import stamp

lock = RLock()
KEYS = ("game_id", "surface", "what", "source", "outcome")
LOG_COLUMNS = (
    "at",
    "surface",
    "actor",
    "game_id",
    "what",
    "shape",
    "ms",
    "outcome",
    "source",
    "rows_read",
)


def flush(records, batch):
    with lock:
        records.write(
            "usage_log",
            [{"id": stamp(), **dict(zip(LOG_COLUMNS, row, strict=True))} for row in batch],
        )


def maintain(records, cutoff):
    from ..usage import _p95

    with lock:
        first = records.query("SELECT minOrNull(toDate(at)) AS day FROM usage_log")[0]["day"]
        if first is None or first >= cutoff:
            return 0
        daily = {
            tuple(row[key] for key in KEYS): row for row in records.rows("usage_daily", day=first)
        }
        groups = records.query(
            """SELECT game_id, surface, what, source, outcome, ms, count() AS n,
                      sumOrNull(rows_read) AS rows_read, max(id) AS through
               FROM usage_log WHERE toDate(at) = %s
               GROUP BY game_id, surface, what, source, outcome, ms""",
            [first],
        )
        # Discard already folded rows before aggregating their histogram: a group can
        # contain both a retained row from an interrupted fold and a new late row.
        maximum = max(row["through"] for row in groups)
        count = sum(row["n"] for row in groups)
        if any(row["folded_through"] for row in daily.values()):
            groups = records.query(
                f"""SELECT {", ".join("l." + key for key in KEYS)}, l.ms AS ms, count() AS n,
                           sumOrNull(l.rows_read) AS rows_read, max(l.id) AS through
                    FROM usage_log l {_daily_join()} WHERE toDate(l.at) = %s
                        AND l.id > ifNull(d.folded_through, 0)
                    GROUP BY l.game_id, l.surface, l.what, l.source, l.outcome, l.ms""",
                [first],
            )
        counts, steps, watermarks = {}, {}, {}
        for row in groups:
            key = tuple(row[column] for column in KEYS)
            counts.setdefault(key, Counter())[row["ms"]] = row["n"]
            if row["rows_read"] is not None:
                steps[key] = steps.get(key, 0) + row["rows_read"]
            watermarks[key] = max(watermarks.get(key, 0), row["through"])
        folded = []
        for key, values in counts.items():
            previous = daily.get(key, {})
            old_steps, new_steps = previous.get("rows_read"), steps.get(key)
            folded.append(
                {
                    "day": first,
                    **dict(zip(KEYS, key, strict=True)),
                    "count": previous.get("count", 0) + values.total(),
                    "total_ms": previous.get("total_ms", 0)
                    + sum(ms * n for ms, n in values.items()),
                    "p95_ms": max(previous.get("p95_ms", 0), _p95(values)),
                    "rows_read": None
                    if old_steps is None and new_steps is None
                    else (old_steps or 0) + (new_steps or 0),
                    "folded_through": watermarks[key],
                }
            )
        records.write("usage_daily", folded)
        records.delete("usage_log", "toDate(at) = %s AND id <= %s", [first, maximum])
        return count


def _daily_join():
    equal_keys = " AND ".join(f"l.{key} = d.{key}" for key in KEYS)
    return f"LEFT JOIN usage_daily d FINAL ON toDate(l.at) = d.day AND {equal_keys}"


def read(records, since, detailed_since, background):
    keys = ", ".join(f"l.{key} AS {key}" for key in KEYS)
    with lock:
        groups = records.query(
            f"""SELECT {keys}, count() AS count, sum(l.ms) AS total_ms,
                       sumOrNull(l.rows_read) AS rows_read
                FROM usage_log l {_daily_join()}
                WHERE l.at >= parseDateTime64BestEffort(%s, 6, 'UTC')
                  AND l.id > ifNull(d.folded_through, 0)
                GROUP BY l.game_id, l.surface, l.what, l.source, l.outcome""",
            [since],
        )
        daily = records.query(
            "SELECT * EXCEPT (row_version, folded_through) FROM usage_daily FINAL WHERE day >= %s",
            [since[:10]],
        )
        # Preserve the detailed latency and actor lists from the remaining log rows.
        slow = records.query(
            f"""SELECT game_id, surface, what, min(ms) AS p95_ms FROM (
             SELECT l.game_id AS game_id, l.surface AS surface, l.what AS what, l.ms AS ms,
                    cume_dist() OVER (PARTITION BY l.game_id, l.surface, l.what
                                      ORDER BY l.ms) AS rank
             FROM usage_log l {_daily_join()}
             WHERE l.at >= parseDateTime64BestEffort(%s, 6, 'UTC')
                  AND l.id > ifNull(d.folded_through, 0)
             ) WHERE rank >= 0.95 GROUP BY game_id, surface, what""",
            [since],
        )
        actors = records.query(
            f"""SELECT actor, surface, what, count FROM (
             SELECT l.actor AS actor, l.surface AS surface, l.what AS what,
                    sum(count()) OVER (PARTITION BY l.actor, l.surface) AS count,
                    row_number() OVER (PARTITION BY l.actor, l.surface
                                      ORDER BY count() DESC, l.what) AS rank
             FROM usage_log l {_daily_join()}
             WHERE l.at >= parseDateTime64BestEffort(%s, 6, 'UTC') AND l.surface != %s
               AND l.id > ifNull(d.folded_through, 0)
             GROUP BY l.actor, l.surface, l.what
             ) WHERE rank = 1 ORDER BY count DESC, actor, surface LIMIT 30""",
            [detailed_since, background],
        )
    percentiles = {(row["game_id"], row["surface"], row["what"]): row["p95_ms"] for row in slow}
    return groups, daily, percentiles, actors
