"""The NutBot / MCP questions that read ordered events across many players.

A few questions have no page behind them: a funnel or journeys over any events, how players
behave, free-form player conditions, a cohort comparison. ClickHouse answers them from the events
directly, under the read user's query limits (AVN_QUERY_SECONDS, AVN_QUERY_MEMORY, a row cap).
When a limit stops the read, the tool answers `{"available": false, "reason": ..., "hint": ...}`
in words the agent passes on, instead of a hard error.

Only the tool layer (nutbot.py `_answer_tool`, which MCP shares) calls `answer`. It also holds the
stated random sample of players some tools list (`sample_listing`).
"""

import zlib

from . import usage

# Tools that always read ordered events across many players.
ALWAYS = frozenset(
    {
        "run_funnel",
        "get_journeys",
        "list_journey_players",
        "get_behaviour",
        "compare_player_groups",
    }
)
# Tools that only do so when the question says so; the words are what their descriptions tell
# the agent.
WHEN = {
    "count_events": "a parameter test (where), a parameter, or grouping by a parameter",
    "find_players": "conditions, metrics, a search, or a campaign / earned / paid_back sort",
    "compare_cohorts": "a group has conditions or a search",
}

# find_players sorts that read every matching player's history (campaign, earned and paid back
# come from the cost and revenue reads); past this many matching players it says so instead.
VALUE_SORTS = ("campaign", "earned", "paid_back")
MAX_VALUE_SORT_PLAYERS = 20_000


def unavailable(reason, hint, *, outcome="too_many", **more):
    """The answer of a question that could not be answered here (not an error). The usage log
    records why it was refused (`timeout` or `too_many`)."""
    usage.note(outcome=outcome)
    return {"available": False, "reason": reason, "hint": hint, **more}


def answer(call, args):
    """Run `call(args)` for a tool; returns its result, or an unavailable answer when ClickHouse
    stopped the read at one of its limits."""
    from .ch import QueryStopped

    try:
        return call(args)
    except QueryStopped as error:
        return unavailable(
            f"ClickHouse stopped this read ({error.reason}).",
            "Narrow the date range or add a version, country or platform filter, then ask again.",
            outcome="timeout" if error.reason in ("timeout", "cancelled") else "too_many",
        )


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
