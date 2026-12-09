"""Grouping the rarely reached levels of a very long game into ranges, for the website's views.

A game can run to tens of thousands of levels while nearly all its players stop in the first
thousand: past that, each level has a handful of players, and a per-level answer is megabytes of
rows nobody can read. The website's Levels chart and Occurrence & drop tab ask for `group_tail`:
levels past a cut are counted as ranges of a fixed width (a range is read as one level that spans
`low`..`high`), the levels up to the cut keep their own rows. NutBot, MCP and every other reader
leave it off and get one row per level.

The rule (`plan`), from the number of distinct players who started each level:

- A game with at most `ROWS_MAX` levels is never grouped: its answer is the per-level answer.
- Otherwise the levels up to the last well-reached one (at least the game's minimum players, the
  same confidence minimum that marks a level "small sample") keep their own rows, but at most
  `OWN_MAX` of them: the cut is that level, so every level past it is one the page would call a
  small sample, or one beyond the first `OWN_MAX` levels.
- The levels past the cut fall into aligned ranges `[k * width, (k + 1) * width - 1]` (the first
  one starting after the cut) of the smallest width in 10, 20, 50, 100, 200, 500, 1,000 ... that
  leaves at most `RANGES_MAX` of them. A range holds the levels nobody reached too, so its label
  names the whole range.

The plan only decides where the ranges start: every number inside a range or a level's row is
counted exactly whatever the plan is. So the plan is kept (`PlanCache`, `AVN_LEVEL_PLAN_SECONDS`,
30 minutes by default) and shared by the chart and the features tab of a page, which ask for the
same selection; a plan up to that old can be a few levels off the one fresh events would give.

So an answer has at most `OWN_MAX + RANGES_MAX` rows whatever the game's length. A range counts
as one level: its players are the distinct players who started any level in it, "continued"
means the player then started the first level after the range, and so on (the same SQL as a
level's, over each player's rows grouped by range: `ch/pages/level_progress_sql.py`).
"""

from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from itertools import count
from threading import Event, Lock
from time import monotonic

OWN_MAX = 1000
RANGES_MAX = 500
ROWS_MAX = OWN_MAX + RANGES_MAX


def widths():
    """10, 20, 50, 100, 200, 500, 1,000, ... the range widths in order."""
    for power in count(1):
        for step in (1, 2, 5):
            yield step * 10**power


@dataclass(frozen=True)
class Tail:
    """Levels up to `cut` keep their rows; the levels above it are grouped in ranges of `width`."""

    cut: int
    width: int

    def low(self, level):
        """The first level of the range that holds `level` (the level itself up to the cut)."""
        if level <= self.cut:
            return level
        return max(level - level % self.width, self.cut + 1)

    def high(self, low):
        """The last level of the range starting at `low` (the level itself up to the cut)."""
        return low if low <= self.cut else low - low % self.width + self.width - 1

    def low_sql(self, expr):
        """SQL: `low` of a (nullable) level expression. positiveModulo floors like Python's `%`
        (ClickHouse's `%` truncates toward zero), so negative levels land in the same range."""
        return (
            f"if(isNull({expr}), NULL, if({expr} <= {self.cut}, {expr},"
            f" greatest({expr} - positiveModulo({expr}, {self.width}), {self.cut + 1})))"
        )

    def high_sql(self, expr):
        """SQL: `high` of a range's first level (a non-null expression)."""
        return (
            f"if({expr} <= {self.cut}, {expr},"
            f" {expr} - positiveModulo({expr}, {self.width}) + {self.width - 1})"
        )

    def describe(self):
        return {"above": self.cut, "width": self.width}


def plan(players_by_level, minimum):
    """The Tail for a game, or None when it needs none (see the module notes).

    `players_by_level` is {level: distinct players who started it}; `minimum` is the game's
    minimum players for a level to count."""
    observed = sorted(level for level, players in players_by_level.items() if players > 0)
    if len(observed) <= ROWS_MAX:
        return None
    well_reached = max(
        (level for level in observed if players_by_level[level] >= minimum), default=None
    )
    own = bisect_right(observed, well_reached) if well_reached is not None else 0
    own = min(own, OWN_MAX)
    cut = observed[own - 1] if own else observed[0] - 1
    above = observed[own:]
    for width in widths():
        if len({max(level - level % width, cut + 1) for level in above}) <= RANGES_MAX:
            return Tail(cut, width)
    raise AssertionError("unreachable: widths() grows without bound")


class PlanCache:
    """Plans (a Tail or None) kept for a while, one computation per key at a time.

    The caller's key must hold everything the plan depends on (`ch/pages/levels.py` uses the
    plan query's text and bound values, which include the game, the dates, the filters and the
    segments, and the minimum players), so nothing is shared across games or selections. Two
    reads of the same page that ask at once wait for one computation; a failed computation is not
    kept, and each waiter then tries for itself. `seconds` 0 keeps nothing but still shares
    computations that run at the same time."""

    def __init__(self, seconds, entries=512, clock=monotonic):
        self.seconds = seconds
        self.entries = entries
        self._clock = clock
        self._items = OrderedDict()  # key -> (expires, plan)
        self._running = {}  # key -> Event set when its computation ends
        self._lock = Lock()

    def get(self, key, compute):
        """The plan for `key`: the kept one, one another thread is computing, else compute()."""
        while True:
            with self._lock:
                item = self._items.get(key)
                if item is not None and item[0] > self._clock():
                    self._items.move_to_end(key)
                    return item[1]
                self._items.pop(key, None)
                flight = self._running.get(key)
                if flight is None:
                    flight = self._running[key] = _Flight()
                    break
            flight.done.wait()
            if flight.finished:
                return flight.plan
        try:
            flight.plan = plan = compute()
            flight.finished = True
            if self.seconds > 0:
                with self._lock:
                    self._items[key] = (self._clock() + self.seconds, plan)
                    while len(self._items) > self.entries:
                        self._items.popitem(last=False)
            return plan
        finally:
            with self._lock:
                del self._running[key]
            flight.done.set()


class _Flight:
    """One computation in progress: waiters read `plan` once `done` is set and `finished`."""

    def __init__(self):
        self.done = Event()
        self.finished = False
        self.plan = None
