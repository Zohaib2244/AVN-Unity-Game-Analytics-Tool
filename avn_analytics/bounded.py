"""Tier 3: the NutBot / MCP questions that need ordered raw facts across many players.

Most answers come from small kept summaries (tier 1) or from one player's own events (tier 2).
A few questions have no summary: a funnel or journeys over any events, how players behave,
free-form player conditions, a cohort comparison. They have to replay events in Python, so their
cost grows with the range. This module keeps them honest:

- the range is cut to the last AVN_FREEFORM_MAX_DAYS days (and the answer says so);
- the work runs under a read budget of its own (a child of the caller's: it ends a margin before
  the caller's budget, so the honest answer is sent while the caller's is unspent), and is
  checked again once the work is done (a Python loop is not interrupted by SQLite);
- when it can't finish, or the existing size caps (AVN_MAX_SCAN_EVENTS and friends) say the input
  is too big, the tool answers `{"available": false, "reason": ..., "hint": ...}` in words the
  agent passes on, instead of a hard error or a hang.

Pages keep their own HTTP behaviour; only the tool layer (nutbot.py `_answer_tool`, which MCP
shares) calls this.
"""

import json
import time
import zlib
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from fastapi import HTTPException

from . import readbudget, usage
from .nutbot_base import _day

# Tools that always need ordered raw facts.
ALWAYS = frozenset(
    {
        "run_funnel",
        "get_journeys",
        "list_journey_players",
        "get_behaviour",
        "compare_player_groups",
    }
)
# Tools that are only free-form when the question says so (see `freeform`); the words in
# `WHEN` are what their descriptions tell the agent.
SOMETIMES = frozenset({"count_events", "find_players", "compare_cohorts"})
# Read the kept player table (no cut range), but a heavy read or a sample still runs under the
# budget and states what it did.
BUDGETED = frozenset({"compare_player"})
TOOLS = ALWAYS | SOMETIMES | BUDGETED
WHEN = {
    "count_events": "a parameter test (where), a parameter, or grouping by a parameter",
    "find_players": "conditions, metrics, a search, or a campaign / earned / paid_back sort",
    "compare_cohorts": "a group has conditions or a search",
}

# find_players sorts that read every matching player's whole history one by one (campaign,
# earned and paid back come from the cost and revenue reads).
VALUE_SORTS = ("campaign", "earned", "paid_back")
HEAVY_SORTS = VALUE_SORTS
# find_players with one of the VALUE_SORTS reads each matching player in turn; past this many
# matching players it says so instead.
MAX_VALUE_SORT_PLAYERS = 20_000

# Seconds the caller keeps after a tier 3 read gives up (at most; a tenth of what is left when
# it starts, if less), to send the honest answer before its own budget is spent too.
MARGIN_SECONDS = 2


def seconds(settings):
    """How long one such question may run."""
    return settings.read_deadline_seconds


def _listed(value):
    if isinstance(value, str):
        return [value]
    return value if isinstance(value, list) else []


def _cohort(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def freeform(name, args):
    """Does this call need ordered raw facts across many players, so its range is cut?"""
    if name in ALWAYS:
        return True
    if name == "count_events":
        grouped = any(str(item).startswith("param:") for item in _listed(args.get("group_by")))
        if not (args.get("where") or args.get("param") or grouped):
            return False
        return not _kept_count(args)
    if name == "find_players":
        return bool(
            args.get("conditions")
            or args.get("metrics")
            or args.get("search")
            or str(args.get("sort") or "") in HEAVY_SORTS
        )
    if name == "compare_cohorts":
        return any(
            _cohort(args.get(key)).get("conditions") or _cohort(args.get(key)).get("search")
            for key in ("a", "b")
        )
    return False


def _kept_count(args):
    """Can the kept per-player-day rows answer this count_events exactly (then it is not cut)?
    Judged from the question alone; malformed arguments count as free-form (the tool says why)."""
    from . import counting

    try:
        tests = counting._tests(args.get("where"))
        groups = counting._groups(args.get("group_by"))
    except (ValueError, TypeError):
        return False
    if args.get("param") or not isinstance(args.get("event"), str):
        return False
    return counting.kept_answerable(args["event"], tests, groups, args.get("metric") or "count")


def unavailable(reason, hint, *, outcome="too_many", **more):
    """The answer of a question that could not be answered here (not an error). The usage log
    records why it was refused (`timeout` or `too_many`)."""
    usage.note(outcome=outcome)
    return {"available": False, "reason": reason, "hint": hint, **more}


def clamp_range(args, defaults, limit):
    """(arguments with the range cut to `limit` days, what was cut or None, days read).

    The range is the one `NutBot._range` will read: start and end days from the arguments or the
    run's defaults, end inclusive. The last `limit` days are kept: the newest data is what a
    question about now is about."""
    start = _day(args.get("start"), date.fromisoformat(defaults["start"]))
    end = _day(args.get("end"), date.fromisoformat(defaults["end"]))
    days = (end - start).days + 1
    if end < start or days <= limit:
        return args, None, max(days, 1)
    kept = end - timedelta(days=limit - 1)
    note = {
        "asked": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "used": {"start": kept.isoformat(), "end": end.isoformat(), "days": limit},
        "why": (
            f"A question that needs ordered raw events across many players reads at most the "
            f"last {limit} days (AVN_FREEFORM_MAX_DAYS)."
        ),
    }
    return {**args, "start": kept.isoformat(), "end": end.isoformat()}, note, limit


@contextmanager
def budget(settings):
    """A budget for the work that ends a margin before the caller's own (MCP request, NutBot tool
    call) and at the latest after `seconds(settings)`, so the honest answer is sent while the
    caller's is unspent. It shares the caller's "nobody waits any more" signal; its VM steps go
    to the caller's count."""
    outer = readbudget.current()
    deadline = None
    if outer is not None and outer.deadline is not None:
        left = max(0.0, outer.deadline - time.monotonic())
        deadline = outer.deadline - min(MARGIN_SECONDS, left / 10)
    inner = readbudget.Budget(
        seconds(settings), outer.abandoned if outer is not None else None, deadline=deadline
    )
    try:
        with readbudget.use(inner, readbudget.what()):
            yield inner
    finally:
        if outer is not None:
            outer.steps += inner.steps


def _hint(days):
    return (
        f"Narrow the date range to {max(1, days // 2)} days or fewer, or add a filter "
        f"(version, country, platform), then ask again."
    )


def answer(settings, name, args, defaults, call, *, history_bounds=None, clickhouse=None):
    """Run `call(arguments)` for a tier 3 tool; returns its result or an unavailable answer.

    `call` is the tool handler with the arguments it should use. HTTP errors that are not about
    size or time (a bad argument) pass through unchanged."""
    if clickhouse is not None:
        from .ch import QueryStopped

        try:
            return call(args)
        except QueryStopped as error:
            return unavailable(
                f"ClickHouse stopped this read ({error.reason}).",
                "Narrow the date range or add a version, country or platform filter, "
                "then ask again.",
                outcome="timeout" if error.reason in ("timeout", "cancelled") else "too_many",
            )
    if name not in TOOLS:
        return call(args)
    cut = None
    days = 1
    if freeform(name, args):
        args, cut, days = clamp_range(args, defaults, settings.freeform_max_days)
        if history_bounds:
            history_from, safe = history_bounds
            if name in ("compare_cohorts", "compare_player_groups") or args.get("scope") in (
                "first_session",
                "first_seen",
            ):
                return unavailable(
                    "This comparison needs lifetime events that have moved to the archive.",
                    "Use an analysis backed by retained summaries.",
                    history_from=history_from,
                )
            moment = datetime.fromisoformat(safe)
            first = moment.date() + timedelta(days=bool(moment.time().isoformat() != "00:00:00"))
            start = _day(args.get("start"), date.fromisoformat(defaults["start"]))
            end = _day(args.get("end"), date.fromisoformat(defaults["end"]))
            if first > end:
                return unavailable(
                    "This range is outside the live event window.",
                    "Choose more recent days.",
                    history_from=history_from,
                )
            if first > start:
                cut = {
                    "asked": (cut or {}).get(
                        "asked", {"start": start.isoformat(), "end": end.isoformat()}
                    ),
                    "used": {"start": first.isoformat(), "end": end.isoformat()},
                    "why": "Earlier events are in the archive.",
                }
                args = {**args, "start": first.isoformat()}
                days = (end - first).days + 1
    else:
        _, _, days = clamp_range(args, defaults, 366)
    try:
        with budget(settings):
            readbudget.check()
            result = call(args)
            readbudget.check()
    except HTTPException as error:
        outcome = usage.outcome_for(error.status_code, str(error.detail))
        if outcome not in ("timeout", "too_many"):
            raise
        reason = (
            f"This needs ordered raw events across many players and did not finish in "
            f"{seconds(settings)} seconds."
            if outcome == "timeout"
            else str(error.detail)
        )
        return unavailable(
            reason, _hint(days), outcome=outcome, **({"range_cut": cut} if cut else {})
        )
    if cut and isinstance(result, dict):
        result = {**result, "range_cut": cut}
        if history_bounds and cut["why"] == "Earlier events are in the archive.":
            result["history_from"] = history_bounds[0]
    return result


# ---- a stated sample of players

HASH_SPACE = 2**32


def player_hash(player):
    """A fixed number in [0, 2**32) for a player id: the same on every server and in every
    process (Python's own hash() changes per process)."""
    return zlib.crc32(str(player).encode())


def sample_threshold(total, wanted):
    """Keep players whose hash is below this so that about `wanted` of `total` remain (None =
    keep everyone). A larger crowd lowers it, so the smaller sample is part of the old one."""
    if total <= wanted:
        return None
    return max(1, int(HASH_SPACE * wanted / total))


def sample_note(threshold, size, total):
    return {
        "sampled": True,
        "sample_size": size,
        "players_in_range": total,
        "how_chosen": (
            f"a random sample of about 1 in {max(1, round(HASH_SPACE / threshold))} players, "
            "picked by a fixed hash of the player id (not the most active players)"
        ),
    }


def sample_listing(read, wanted):
    """(listing, note): every player of a `read(limit, sort, below)` listing when `wanted` or
    fewer match (exactly what the plain read gives, note None), else a random sample.

    `below` is None (everyone) or a sample_threshold: only players whose hash is below it are
    listed, so heavy players are not over-represented. `listing["total"]` still counts every
    matching player."""
    listing = read(wanted, "events", None)
    total = listing["total"]
    threshold = sample_threshold(total, wanted)
    if threshold is None:
        return listing, None
    # Room for the spread of a random sample; the size actually used is what the note states.
    listing = read(wanted * 2, "player", threshold)
    return listing, sample_note(threshold, len(listing["players"]), total)


def too_many_for_value_sort(count):
    return unavailable(
        f"Sorting by campaign, earned or paid back reads every matching player's history, and "
        f"{count} players match (the most it does is {MAX_VALUE_SORT_PLAYERS}).",
        "Add conditions or a search, or narrow the date range, so fewer players match; or "
        "sort by last_seen, events or sessions instead.",
    )
