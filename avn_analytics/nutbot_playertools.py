"""NutBot's level-attempt, player and query tools (see level_attempts.py, player_tools.py and
counting.py)."""

from . import churn_risk, counting, level_attempts, level_difficulty, player_tools, separators
from .nutbot_base import RANGE_PROPS, STEP_SCHEMA, ToolError, _tool
from .segments import SEGMENT_SCHEMA, SegmentedTools
from .ch.pages import churn as ch_churn
from .ch.pages import counting as ch_counting
from .ch.pages import levels_difficulty as ch_levels_difficulty
from .ch.pages import player as ch_player
from .ch.pages import separators as ch_separators
from .ch.tool_reads import level_attempts
from .ch.tool_reads import level_designs

PLAYER_ONLY_RANGE = {key: RANGE_PROPS[key] for key in ("start", "end")}
PLAYER = {
    "type": "string",
    "description": "The player id exactly as other tools show it (find_players, get_player_events).",
}
RANGE_NOTE = "start and end are the days of the level starts."

COUNT_TEST = {
    "type": "object",
    "description": "One parameter test on the event.",
    "properties": {
        "param": {"type": "string", "description": "Parameter name, e.g. STATE or LEVEL_NUMBER."},
        "op": STEP_SCHEMA["properties"]["op"],
        "value": {"type": ["string", "number", "boolean"]},
    },
    "required": ["param"],
    "additionalProperties": False,
}

PLAYER_TOOLS = [
    _tool(
        "get_level_attempts",
        "Every try at one level number, joined by ATTEMPT_ID: how the attempts ended (completed, failed, left, open), completion rate, median and 90th-percentile seconds of completed attempts, median moves left, the share that used a revive or a power-up, ads per attempt, banner revenue and what players chose next (next level, restart, revive, double reward, home, abandoned). Also the most recent attempts as rows (player, try number, result, seconds, moves, revives, power-ups, ads, what they chose next, why they left), newest first, so you can read individual tries; pass an attempt_id to get_player_raw_events to see every event of one. Use it after get_level_progress shows a level stands out. "
        + RANGE_NOTE
        + " Says so when the game sends no attempt ids.",
        {
            **RANGE_PROPS,
            "level": {"type": "integer", "description": "The level number (LEVEL_NUMBER)."},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": level_attempts.MAX_ROWS,
                "description": "How many recent attempts to list. Default 20.",
            },
            "result": {
                "type": "string",
                "enum": list(level_attempts.RESULTS),
                "description": "List only attempts that ended this way (the summary still covers all).",
            },
            "segment": SEGMENT_SCHEMA,
        },
        required=("level",),
    ),
    _tool(
        "get_level_designs",
        "Level designs (LEVEL_ID) instead of level numbers. The game reuses one design at many level numbers, so the per-level table splits a design across numbers; this pools every try at each design: attempts, players, completion rate, share who left, median seconds of completed attempts, how many level numbers use it (with some of them), and the shares flagged hard or boss. Sort by lowest completion (default), most attempts or slowest. Use it to find designs that are too hard or too easy wherever they appear. "
        + RANGE_NOTE,
        {
            **RANGE_PROPS,
            "sort": {
                "type": "string",
                "enum": list(level_attempts.DESIGN_SORTS),
                "description": "completion_asc (hardest first, default), attempts_desc or seconds_desc.",
            },
            "min_attempts": {
                "type": "integer",
                "minimum": 1,
                "description": "Skip designs with fewer attempts than this. Default 30.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": level_attempts.MAX_DESIGNS,
                "description": "How many designs to return. Default 20.",
            },
            "segment": SEGMENT_SCHEMA,
        },
    ),
    _tool(
        "get_level_outliers",
        'Levels that stand out from the levels around them: a much higher fail rate (Failed / finished tries) or a much bigger share of players whose furthest level is this one. Each level is compared with the median of the levels within 3 numbers either side; it is listed only when it is clearly higher both in points and as a multiple, with a sentence per reason ("45% of finished tries fail; levels around it about 10%"). The newest levels players have reached are left out of the stop comparison. Use it first to find which levels to look at, then get_level_attempts on one. '
        + RANGE_NOTE,
        {
            **RANGE_PROPS,
            "min_attempts": {
                "type": "integer",
                "minimum": 1,
                "description": "Judge only levels with at least this many tries. Default 30.",
            },
            "segment": SEGMENT_SCHEMA,
        },
    ),
    _tool(
        "get_who_stays",
        "What separates players who come back (or pay) from those who don't, from what they did in their first days. The players are those who opened the game for the first time in start to end and whose day is over. outcome: day_1, day_3 or day_7 (any event that day; default day_7) or pays (bought something in the first 7 days). Each fact (sent an event, sent it several times, played two sessions, or who they are: country, platform, version, device tier, RAM, model, OS, install source) is compared between the players who have it and those who don't, and listed in more_likely or less_likely with both rates, counts and a sentence, only when both sides are large enough and the gap is clear. Purchases and what followed them are left out when the outcome is pays. This is association, never cause: say so. Use it to find what to look at, then get_level_attempts, get_behaviour or compare_player_groups to dig in. Each finding may carry a `chip` for the Players page. start and end are the dates of the first open.",
        {
            **RANGE_PROPS,
            "outcome": {
                "type": "string",
                "enum": list(separators.OUTCOMES),
                "description": "day_7 by default.",
            },
            "window_days": {
                "type": "integer",
                "minimum": 1,
                "maximum": separators.MAX_WINDOW,
                "description": "How many first days of play to compare. Default 1; not more than the outcome's day.",
            },
        },
    ),
    _tool(
        "get_churn_risk",
        "Players who have gone quiet for longer than they usually do, with a sentence each and the early behaviour they lacked. Each player's usual gap is the median number of days between two days they started a session (players with at least 3 days played); slipping = away 2x that and 3+ days (still worth reaching), gone = 5x and 7+ days; away more than 60 days is long gone and not listed. Measured as of the last day the game sent data, test builds left out. state: any (default), slipping or gone. The list is ranked slipping first, then the most engaged. It is a habit comparison, not a prediction: say so. The Players page can hold the same group (chip At risk) and the page offers a CSV. No dates: it is always as of now.",
        {
            "state": {
                "type": "string",
                "enum": list(churn_risk.CHOICES),
                "description": "any by default.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": churn_risk.MAX_LISTED,
                "description": "How many players to list. Default 25.",
            },
        },
    ),
    _tool(
        "get_player_profile",
        "Who one player is, in a single call: first and last seen, where they came from (media source, campaign, channel, creative, organic or not), their device (tier, RAM, CPU cores, model, OS), their latest saved state (highest level, coin balances, power-up stock, purchased, subscribed, ads removed), what their ads earned (full-screen plus banner, and impressions by format), how their sessions ended (previous exit reasons at launch, levels ended by the app being killed) and a summary of their play (levels, ads, sessions, coins, power-ups). Attribution, device and the saved state look at everything the player ever sent; ad money and exits count only start to end.",
        {**PLAYER_ONLY_RANGE, "player": PLAYER},
        required=("player",),
    ),
    _tool(
        "get_player_raw_events",
        "A player's raw events in the order they happened, each with its time, name and parameters exactly as sent, a page at a time (next_offset gives the next page). Narrow by event name, or by AD_ID or ATTEMPT_ID to follow one ad or one level attempt through everything it sent. Use it to check what really happened once another tool points at a player, an ad or an attempt. Defaults to the dashboard's range; widen start and end to reach older events.",
        {
            **PLAYER_ONLY_RANGE,
            "player": PLAYER,
            "event": {"type": "string", "description": "Only events with this exact name."},
            "ad_id": {"type": "string", "description": "Only events whose AD_ID is this."},
            "attempt_id": {
                "type": "string",
                "description": "Only events whose ATTEMPT_ID is this (a level attempt).",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "Events to skip. Default 0.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": player_tools.MAX_EVENTS,
                "description": "Events per page, at most 100 (fewer if they are long). Default 50.",
            },
        },
        required=("player",),
    ),
    _tool(
        "count_events",
        "Count any event, for questions no other tool answers: how many times it was sent, by how many players or in how many sessions, or the sum, average, minimum, maximum, median or 90th percentile of one numeric parameter. Narrow with up to 6 parameter tests (eq, ne, gt, gte, lt, lte, contains, exists) and split by up to 2 of day, country, platform, app_version, build or param:NAME (a parameter's value). Returns each group's value with the events and players it rests on, plus the total. Event and parameter names are exact (list_events shows them; parameters are usually UPPERCASE).",
        {
            **RANGE_PROPS,
            "event": {"type": "string", "description": "Exact event name, e.g. LEVEL_ANALYSIS."},
            "where": {
                "type": "array",
                "items": COUNT_TEST,
                "maxItems": counting.MAX_TESTS,
                "description": 'Parameter tests, all of which must pass, e.g. [{"param": "STATE", "op": "eq", "value": "Failed"}].',
            },
            "metric": {
                "type": "string",
                "enum": list(counting.METRICS),
                "description": "What to report per group. Default count. sum, avg, min, max, median and p90 need param.",
            },
            "param": {
                "type": "string",
                "description": "The numeric parameter for sum, avg, min, max, median and p90. Values that aren't numbers are ignored and counted in `ignored`.",
            },
            "group_by": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": counting.MAX_GROUPS,
                "description": "Up to 2 of day, country, platform, app_version, build, or param:NAME (e.g. param:LEVEL_ID).",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": counting.MAX_LIMIT,
                "description": "How many groups to return. Default 50.",
            },
            "order": {
                "type": "string",
                "enum": list(counting.ORDERS),
                "description": "value_desc (default), value_asc, or group (by the group values).",
            },
            "segment": SEGMENT_SCHEMA,
        },
        required=("event",),
    ),
]
PLAYER_LABELS = {
    "get_level_attempts": "Reading a level's attempts",
    "get_level_designs": "Comparing level designs",
    "get_level_outliers": "Finding levels that stand out",
    "get_who_stays": "Comparing players who stay with those who leave",
    "get_churn_risk": "Finding players who have gone quiet",
    "get_player_profile": "Reading a player's profile",
    "get_player_raw_events": "Reading a player's raw events",
    "count_events": "Counting events",
}
PLAYER_READ_ONLY = tuple(PLAYER_LABELS)


def _need(args, key, words):
    value = args.get(key)
    if value is None or value == "":
        raise ToolError(f"Pass {key}: {words}")
    return value


class PlayerTools(SegmentedTools):
    """Handlers (tool_<name>) of PLAYER_TOOLS; NutBot supplies storage and the range helpers."""

    def tool_get_level_attempts(self, run, game_id, args):
        level = _need(args, "level", "the level number.")
        start, end = self._range(run, args)
        return self._read(
            level_attempts,
            self.storage,
            game_id,
            start,
            end,
            self._segment_filters(run, args),
            level,
            args.get("limit") or 20,
            args.get("result"),
        )

    def tool_get_level_designs(self, run, game_id, args):
        start, end = self._range(run, args)
        return self._read(
            level_designs,
            self.storage,
            game_id,
            start,
            end,
            self._segment_filters(run, args),
            args.get("sort"),
            args.get("min_attempts"),
            args.get("limit") or 20,
        )

    def tool_get_level_outliers(self, run, game_id, args):
        start, end = self._range(run, args)
        return self._read(
            ch_levels_difficulty.find,
            self.storage,
            game_id,
            start,
            end,
            self._segment_filters(run, args),
            args.get("min_attempts") or level_difficulty.MIN_ATTEMPTS,
        )

    def tool_get_who_stays(self, run, game_id, args):
        start, end = self._range(run, args)
        return self._read(
            ch_separators.analyse,
            self.storage,
            game_id,
            start,
            end,
            self._segment_filters(run, args),
            args.get("outcome") or "day_7",
            args.get("window_days") or 1,
        )

    def tool_get_churn_risk(self, run, game_id, args):
        return self._read(
            ch_churn.at_risk,
            self.storage,
            game_id,
            args.get("state") or "any",
            args.get("limit") or 25,
        )

    def tool_get_player_profile(self, run, game_id, args):
        player = _need(args, "player", "the player id.")
        start, end = self._range(run, args)
        return self._read(ch_player.profile, self.storage, game_id, str(player), start, end)

    def tool_get_player_raw_events(self, run, game_id, args):
        player = _need(args, "player", "the player id.")
        start, end = self._range(run, args)
        return self._read(
            ch_player.raw_events,
            self.storage,
            game_id,
            str(player),
            start,
            end,
            args.get("event"),
            args.get("ad_id"),
            args.get("attempt_id"),
            args.get("offset") or 0,
            args.get("limit") or 50,
        )

    def tool_count_events(self, run, game_id, args):
        event = _need(args, "event", "the exact event name.")
        start, end = self._range(run, args)
        return self._read(
            ch_counting.count_events,
            self.storage,
            game_id,
            start,
            end,
            self._segment_filters(run, args),
            event,
            args.get("where"),
            args.get("metric"),
            args.get("param"),
            args.get("group_by"),
            args.get("limit") or 50,
            args.get("order"),
        )
