"""Level difficulty finder: levels that fail or lose players far more than the levels around them.

Built on the level attempts (`level_attempts._build`, joined by ATTEMPT_ID). For each level number:

- fail rate = Failed / (Completed + Failed) attempts;
- stop share = players whose furthest level started in the range is this one / players who
  started it. It includes players who are still playing and simply haven't gone further yet, so
  it is only compared with the neighbouring levels, which carry the same bias; a level fewer than
  MIN_PLAYERS players went beyond (the frontier, where the newest content ends) is left out.

A level is expected to look like its neighbours: the median of the levels within WINDOW numbers
either side that have enough attempts. It is flagged when it is both clearly higher in absolute
terms (MIN_EXCESS) and relative terms (MIN_RATIO). The answer says this as a sentence per level.
"""

from bisect import bisect_left, bisect_right
from itertools import accumulate
from math import sqrt
from statistics import median

from . import level_attempts

WINDOW = 3
MIN_ATTEMPTS = 30
MIN_PLAYERS = 20
MIN_NEIGHBOURS = 2
MIN_EXCESS = 0.10
MIN_RATIO = 1.5
MAX_SHOWN = 20
# Hundreds of levels are compared, so a level is listed only when even the low end of what its own
# tries allow (a wide 99% margin) is clearly above its neighbours: a handful of tries never does.
Z = 2.58
METRICS = {
    "fail_rate": ("fail", "of finished tries fail"),
    "stop_share": ("stop", "of players who reach it go no further"),
}


def _low_end(count, total):
    """The low end of the rate `count` / `total` (Wilson interval); None without a total."""
    if not total:
        return None
    rate = count / total
    spread = Z * sqrt(rate * (1 - rate) / total + Z * Z / (4 * total * total))
    return (rate + Z * Z / (2 * total) - spread) / (1 + Z * Z / total)


def _expected(levels, numbers, index, metric, window):
    """The median of `metric` over the other levels within `window` numbers of this one.

    `levels` is sorted by level and `numbers` holds their level numbers, so the neighbours are
    one slice: a game with tens of thousands of level numbers costs a bisect per level, not a scan
    of every level.
    """
    number = numbers[index]
    low = bisect_left(numbers, number - window)
    high = bisect_right(numbers, number + window)
    values = [
        levels[other][metric]
        for other in range(low, high)
        if other != index and levels[other][metric] is not None
    ]
    return median(values) if len(values) >= MIN_NEIGHBOURS else None


def _pct(value):
    return f"{round(value * 100)}%"


def flag(levels, window=WINDOW, min_excess=MIN_EXCESS, min_ratio=MIN_RATIO):
    """Pure: given rows {"level", "fail_rate", "stop_share", ...} with None where a level has too
    little data, return the flagged levels, most surprising first, each with its reasons."""
    levels = sorted(levels, key=lambda row: row["level"])
    numbers = [row["level"] for row in levels]
    found = []
    for index, row in enumerate(levels):
        reasons = []
        for metric, (short, words) in METRICS.items():
            value = row.get(metric)
            if value is None:
                continue
            expected = _expected(levels, numbers, index, metric, window)
            if expected is None:
                continue
            excess = value - expected
            if excess >= min_excess and value >= expected * min_ratio:
                # rows that carry their counts must also clear the bar at the low end of their rate
                low = _low_end(row.get(f"{short}_count") or 0, row.get(f"{short}_total"))
                if low is not None and not (
                    low - expected >= min_excess and low >= expected * min_ratio
                ):
                    continue
                reasons.append(
                    {
                        "metric": metric,
                        "count": row.get(f"{short}_count"),
                        "value": round(value, 4),
                        "expected": round(expected, 4),
                        "excess": round(excess, 4),
                        "words": f"{_pct(value)} {words}; levels around it about {_pct(expected)}",
                        "short": short,
                    }
                )
        if reasons:
            found.append({**row, "reasons": reasons, "score": max(r["excess"] for r in reasons)})
    found.sort(key=lambda row: (-row["score"], row["level"]))
    return found


def answer(rows, stopped, min_attempts, limit):
    """The finder's answer from each level number's tries ({level, attempts, players, completed,
    failed}, by level) and {furthest level: players} (shared with ch/pages/levels_difficulty)."""
    if not rows:
        return level_attempts._absent("The level starts in this range carry no LEVEL_NUMBER.")
    # players whose furthest level is above each level: one sorted pass instead of a sum per level
    furthest = sorted(stopped)
    after = list(accumulate(stopped[number] for number in reversed(furthest)))[::-1] + [0]
    levels = []
    for row in rows:
        finished = row["completed"] + row["failed"]
        enough = row["attempts"] >= min_attempts and finished
        beyond = after[bisect_right(furthest, row["level"])]
        frontier = beyond < MIN_PLAYERS
        levels.append(
            {
                **row,
                "fail_count": row["failed"],
                "fail_total": finished,
                "stop_count": stopped.get(row["level"], 0),
                "stop_total": row["players"],
                "fail_rate": row["failed"] / finished if enough else None,
                "stop_share": (
                    stopped.get(row["level"], 0) / row["players"]
                    if row["players"] >= MIN_PLAYERS and not frontier
                    else None
                ),
            }
        )
    found = flag(levels)
    judged = sum(1 for row in levels if row["fail_rate"] is not None)
    if found:
        top = found[0]
        summary = f"Level {top['level']} stands out: {top['reasons'][0]['words']}."
        shown = min(len(found), limit)
        if shown > 1:
            summary += f" {shown - 1} more level{'s' if shown > 2 else ''} below."
        if len(found) > shown:
            summary += (
                f" {len(found)} levels stand out in all; the {shown} furthest from their "
                "neighbours are listed."
            )
    else:
        summary = (
            f"No level stands out from the levels around it ({judged} levels had enough tries)."
        )
    return {
        "available": True,
        "summary": summary,
        "means": (
            "fail_rate = Failed / (Completed + Failed) tries; stop_share = players whose "
            "furthest level in the range is this one / players who started it (includes players "
            "still playing, so it is only compared with nearby levels). expected = median of the "
            f"levels within {WINDOW} either side with enough data. count = the failed tries or "
            "the players who stopped. A level is listed when it is "
            f"at least {round(MIN_EXCESS * 100)} points and {MIN_RATIO}x above that."
        ),
        "levels_judged": judged,
        "levels_flagged": len(found),
        "min_attempts": min_attempts,
        "levels": [
            {
                "level": row["level"],
                "attempts": row["attempts"],
                "players": row["players"],
                "fail_rate": None if row["fail_rate"] is None else round(row["fail_rate"], 4),
                "stop_share": None if row["stop_share"] is None else round(row["stop_share"], 4),
                "reasons": row["reasons"],
            }
            for row in found[:limit]
        ],
    }
