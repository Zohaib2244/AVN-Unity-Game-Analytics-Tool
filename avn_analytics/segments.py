"""Player segments for agent tools: keep only players who have (or lack) a kind of event.

A segment is "players who sent EVENT with PARAM equal to one of VALUES" (or, with `missing`, players
who never did). The player's install source is the usual case: ATTRIBUTION_ANALYSIS sent when the
attribution service answers, with MEDIA_SOURCE, CAMPAIGN, CHANNEL and so on. The event may be
outside the date range (an install is days before the play), so the test looks at every event the
player ever sent.

Segments are not part of the dashboard's Filters model: only the tools that say they take a
`segment` read it, and `insights.where` applies it as one more condition on the player.
"""

import json
import re

from .nutbot_base import ToolError

ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
# Plain words an agent can use for the attribution event's parameters.
ATTRIBUTION_FIELDS = {
    "media_source": "MEDIA_SOURCE",
    "campaign": "CAMPAIGN",
    "channel": "CHANNEL",
    "creative": "AD",
    "site": "SITE_ID",
    "attribution_status": "AF_STATUS",
}
# Money is compared at USD micro (six decimals) wherever a sum meets a threshold, on the kept rows
# and on the facts alike: a total built from per-chunk sums and one built by a single sum() differ
# in the last binary digit (1.3900000000000001 against 1.39), which must not move a player across
# a threshold. Displayed money rounds the same (player_chips.player_values).
MONEY_DECIMALS = 6


def money(value):
    """A money value (or a threshold) at USD micro."""
    return None if value is None else round(float(value), MONEY_DECIMALS)


def money_sql(expression):
    """The SQL of `money` for an expression."""
    return f"round({expression}, {MONEY_DECIMALS})"


NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
MAX_VALUES = 50
MAX_SEGMENTS = 6

SEGMENT_SCHEMA = {
    "type": "object",
    "description": (
        "Keep only players of one segment. Use install source words (media_source, campaign, "
        "channel, creative, site, attribution_status = Organic or Non-organic; each a list of "
        "values), unattributed=true for players with no attribution record, or event_param for "
        "any event: {event, param, values} keeps players who ever sent that event with one of "
        "those values; add missing=true to keep players who never did."
    ),
    "properties": {
        **{key: {"type": "array", "items": {"type": "string"}} for key in ATTRIBUTION_FIELDS},
        "unattributed": {"type": "boolean"},
        "event_param": {
            "type": "object",
            "properties": {
                "event": {"type": "string"},
                "param": {"type": "string"},
                "values": {"type": "array", "items": {"type": "string"}},
                "missing": {"type": "boolean"},
            },
            "required": ["event"],
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def _name(value, what):
    value = str(value or "")
    if not NAME.match(value):
        raise ToolError(f"{what} must be a plain name such as MEDIA_SOURCE.")
    return value


def _values(value):
    if not isinstance(value, (list, tuple)) or not value or len(value) > MAX_VALUES:
        raise ToolError(f"Give 1 to {MAX_VALUES} values.")
    return [str(item)[:128] for item in value]


def parse(argument):
    """A tool's `segment` argument as a list of conditions, or [] when there is none."""
    if not argument:
        return []
    if not isinstance(argument, dict):
        raise ToolError('segment is an object such as {"media_source": ["unityads_int"]}.')
    found = []
    for key, param in ATTRIBUTION_FIELDS.items():
        if argument.get(key):
            found.append({"event": ATTRIBUTION, "param": param, "values": _values(argument[key])})
    if argument.get("unattributed"):
        found.append(
            {"event": ATTRIBUTION, "param": "STATE", "values": ["Install"], "missing": True}
        )
    custom = argument.get("event_param")
    if custom:
        condition = {"event": _name(custom.get("event"), "event")}
        if custom.get("param") or custom.get("values"):
            condition["param"] = _name(custom.get("param"), "param")
            condition["values"] = _values(custom.get("values"))
        condition["missing"] = bool(custom.get("missing"))
        found.append(condition)
    unknown = set(argument) - set(ATTRIBUTION_FIELDS) - {"unattributed", "event_param"}
    if unknown:
        raise ToolError(f"Unknown segment key: {sorted(unknown)[0]}.")
    if not found:
        raise ToolError("The segment names nothing to keep.")
    if len(found) > MAX_SEGMENTS:
        raise ToolError(f"Use at most {MAX_SEGMENTS} segment conditions.")
    return found


def _aggregate_clause(condition, source, *, rolled=False):
    """Players whose events (all of them, or only these names and parameter values) give a
    per-player measure between min and max (player_chips.py builds these)."""
    args, filters = [], [f"{source.player} IS NOT NULL"]
    if condition.get("events"):
        filters.append(f"name IN ({','.join('?' * len(condition['events']))})")
        args += condition["events"]
    for param, values in condition.get("tests") or []:
        filters.append(f"CAST({source.param(param)} AS TEXT) IN ({','.join('?' * len(values))})")
        args += values
    if condition.get("rule"):
        from .rules import condition_sql

        sql, values = condition_sql(condition["rule"], (source.params, "$"))
        filters.append(sql)
        args += values
    measure = condition["aggregate"]
    params = condition.get("params") or []
    first, last = ("first_ts", "last_ts") if rolled else ("client_ts", "client_ts")
    if measure == "count":
        expression = "sum(events)" if rolled else "count(*)"
    elif measure == "sum":
        expression = money_sql(
            "sum("
            + " + ".join(f"coalesce(CAST({source.param(param)} AS REAL), 0)" for param in params)
            + ")"
        )
    elif measure == "max":
        expression = f"max(CAST({source.param(params[0])} AS REAL))"
    elif measure == "days":
        expression = f"count(DISTINCT substr({first}, 1, 10))"
    elif measure == "sessions":
        expression = f"count(DISTINCT {source.session})"
    elif measure == "first_seen":
        expression = f"min({first})"
    elif measure == "last_seen":
        expression = f"max({last})"
    else:
        raise ValueError("Unknown measure.")
    having, having_args = [], []
    scale = money if measure == "sum" else (lambda value: value)
    if condition.get("min") is not None:
        having.append(f"{expression} >= ?")
        having_args.append(scale(condition["min"]))
    if condition.get("max") is not None:
        # first and last seen give a day after the range, so the upper end is exclusive
        having.append(f"{expression} {'<' if measure in ('first_seen', 'last_seen') else '<='} ?")
        having_args.append(scale(condition["max"]))
    inner = (
        f"SELECT {source.player} FROM {source.table} WHERE {' AND '.join(filters)} "
        f"GROUP BY {source.player}" + (f" HAVING {' AND '.join(having)}" if having else "")
    )
    operator = "NOT IN" if condition.get("missing") else "IN"
    if condition.get("zero_when_missing") and not condition.get("min"):
        # "earned at most $X" keeps players who never earned anything too: everyone except those
        # who earned more.
        over = (
            f"SELECT {source.player} FROM {source.table} WHERE {' AND '.join(filters)} "
            f"GROUP BY {source.player} HAVING {expression} > ?"
        )
        return f"{source.player} NOT IN ({over})", [*args, scale(condition["max"])]
    return f"{source.player} {operator} ({inner})", [*args, *having_args]


def _marks(values):
    return ",".join("?" * len(values))


def _kept_values(src, param, values, through, state=None):
    """Players who sent `src` with this parameter (and STATE) among the values: the kept
    (player, event, STATE, parameter, value) pairs plus the facts newer than `through`. Returns
    the SELECT and its arguments."""
    marks = _marks(values)
    kept = [src, param, *values]
    live = [src, *values]
    if state:
        kept.append(state)
        live.append(state)
    sql = (
        f"SELECT player FROM main.player_values WHERE src=? AND param=? AND value IN ({marks})"
        + (" AND state=?" if state else "")
        + f" UNION SELECT player FROM analytics_facts WHERE id > {int(through)} AND name=?"
        f" AND CAST(json_extract(params, '$.{param}') AS TEXT) IN ({marks})"
        + (" AND CAST(json_extract(params, '$.STATE') AS TEXT)=?" if state else "")
        + " AND player IS NOT NULL"
    )
    return sql, [*kept, *live]


def _between(expression, condition, high_strict=False, scale=lambda value: value):
    """HAVING terms (joined by AND) and arguments for the condition's min and max."""
    terms, args = [], []
    if condition.get("min") is not None:
        terms.append(f"{expression} >= ?")
        args.append(scale(condition["min"]))
    if condition.get("max") is not None:
        terms.append(f"{expression} {'<' if high_strict else '<='} ?")
        args.append(scale(condition["max"]))
    return " AND ".join(terms) or "1", args


def _per_player(kept, tail, having, args):
    sql = (
        f"SELECT player FROM (SELECT player, v FROM ({kept}) UNION ALL"
        f" SELECT player, v FROM ({tail})) GROUP BY player HAVING {having}"
    )
    return sql, list(args)


def kept_clause(condition, through, player="player"):
    """SQL and arguments for a condition when player_lifetime's rows can answer it exactly
    (together with the facts newer than `through`), else None. Same players as clause() gives from
    the facts: the install-source conditions, the earned / highest level / install day / last seen
    chips and the ad format, network and creative chips. Anything else (a count of some event,
    days active, sessions...) needs the events themselves."""
    from . import player_lifetime as lifetime

    if "aggregate" in condition:
        return _kept_aggregate(condition, int(through), player, lifetime)
    if (
        condition.get("event") == ATTRIBUTION
        and condition.get("param") in lifetime.ATTRIBUTION_PARAMS
        and condition.get("values")
        and "aggregate" not in condition
    ):
        inner, args = _kept_values(ATTRIBUTION, condition["param"], condition["values"], through)
        return f"{player} {'NOT IN' if condition.get('missing') else 'IN'} ({inner})", args
    return None


def _kept_aggregate(condition, through, player, lifetime):
    measure = condition["aggregate"]
    tests = condition.get("tests") or []
    events = condition.get("events") or []
    if condition.get("rule") or condition.get("missing"):
        return None
    params = condition.get("params") or []
    if measure == "count" and events == [lifetime.AD] and len(tests) == 2:
        (state_key, states), (key, values) = tests
        if (
            state_key == "STATE"
            and len(states) == 1
            and states[0] in lifetime.AD_STATES
            and key in lifetime.AD_PARAMS
            and condition.get("min") == 1
            and condition.get("max") is None
        ):
            inner, args = _kept_values(lifetime.AD, key, values, through, state=states[0])
            return f"{player} IN ({inner})", args
        return None
    live = f"FROM analytics_facts WHERE id > {through} AND player IS NOT NULL"
    if measure == "first_seen" and events == [lifetime.FIRST_OPEN] and not tests:
        having, args = _between(lifetime.us_text("min(v)"), condition, high_strict=True)
        kept = "SELECT player, open_us AS v FROM main.player_summary WHERE open_us IS NOT NULL"
        tail = f"SELECT player, client_us AS v {live} AND name='{lifetime.FIRST_OPEN}'"
        sql, args = _per_player(kept, tail, having, args)
        return f"{player} IN ({sql})", args
    if measure == "last_seen" and not events and not tests:
        having, args = _between(lifetime.us_text("max(v)"), condition, high_strict=True)
        kept = "SELECT player, last_us AS v FROM main.player_summary"
        tail = f"SELECT player, client_us AS v {live}"
        sql, args = _per_player(kept, tail, having, args)
        return f"{player} IN ({sql})", args
    if (
        measure == "max"
        and events == [lifetime.LEVEL]
        and params == ["LEVEL_NUMBER"]
        and tests == [["STATE", ["Started"]]]
    ):
        having, args = _between("max(v)", condition)
        kept = (
            "SELECT player, started_level AS v FROM main.player_summary"
            " WHERE started_level IS NOT NULL"
        )
        tail = (
            "SELECT player, CAST(json_extract(params, '$.LEVEL_NUMBER') AS REAL) AS v "
            f"{live} AND name='{lifetime.LEVEL}'"
            " AND CAST(json_extract(params, '$.STATE') AS TEXT) IN ('Started')"
        )
        sql, args = _per_player(kept, tail, having, args)
        return f"{player} IN ({sql})", args
    if (
        measure == "sum"
        and events == [lifetime.AD, lifetime.LEVEL]
        and params == ["REVENUE", "BANNER_REVENUE"]
        and not tests
    ):
        kept = "SELECT player, earned AS v FROM main.player_summary WHERE earned IS NOT NULL"
        tail = (
            "SELECT player, coalesce(CAST(json_extract(params, '$.REVENUE') AS REAL), 0)"
            f" + coalesce(CAST(json_extract(params, '$.BANNER_REVENUE') AS REAL), 0) AS v {live}"
            f" AND name IN ('{lifetime.AD}', '{lifetime.LEVEL}')"
        )
        if condition.get("zero_when_missing") and not condition.get("min"):
            # "earned at most $X" is everyone except those who earned more
            sql, args = _per_player(
                kept, tail, f"{money_sql('sum(v)')} > ?", [money(condition["max"])]
            )
            return f"{player} NOT IN ({sql})", args
        having, args = _between(money_sql("sum(v)"), condition, scale=money)
        sql, args = _per_player(kept, tail, having, args)
        return f"{player} IN ({sql})", args
    return None


def summarised(conditions, source):
    """Whether every segment condition is answered from the kept player rows for this source (so
    the read needs no table of events for them, and the hourly rows stay exact)."""
    if not conditions:
        return True
    if source.players_through is None:
        return False
    return all(
        "players" in condition
        or kept_clause(condition, source.players_through, source.player) is not None
        for condition in conditions
    )


def clause(condition, source, *, rolled=False):
    """SQL and arguments keeping events of the players this condition describes."""
    if source.players_through is not None and "players" not in condition:
        kept = kept_clause(condition, source.players_through, source.player)
        if kept is not None:
            return kept
    if "aggregate" in condition:
        return _aggregate_clause(condition, source, rolled=rolled)
    if source.params == "NULL" and "players" not in condition:
        # The hourly rows keep no parameters: only the kept player rows (needing the cursor of
        # the read's snapshot, insights.rolled) can answer an event or parameter segment there.
        raise ValueError("a player segment reached the hourly rows without the player cursor")
    if "players" in condition:
        return f"{source.player} IN (SELECT value FROM json_each(?))", [
            json.dumps(condition["players"])
        ]
    args = [condition["event"]]
    match = ""
    if condition.get("param"):
        marks = ",".join("?" * len(condition["values"]))
        match = f" AND CAST({source.param(condition['param'])} AS TEXT) IN ({marks})"
        args += condition["values"]
    inner = (
        f"SELECT {source.player} FROM {source.table} "
        f"WHERE name=?{match} AND {source.player} IS NOT NULL"
    )
    operator = "NOT IN" if condition.get("missing") else "IN"
    return f"{source.player} {operator} ({inner})", args


class SegmentedTools:
    """For tool mixins whose handlers honour a `segment` argument."""

    def _segment_filters(self, run, args):
        """The usual filters, plus the segment the agent asked for (see parse)."""
        filters = self._filters(run, args)
        conditions = parse(args.get("segment"))
        return {**filters, "segments": conditions} if conditions else filters
