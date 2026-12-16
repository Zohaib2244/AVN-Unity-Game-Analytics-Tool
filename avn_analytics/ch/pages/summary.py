"""The game Overview (`insights/summary`, insights.summary) from ClickHouse.

The SQLite page copies the events from the earliest moment it reads (the period before this one,
or the 30 days active users look back over) into a temporary table and counts that table a dozen
times. ClickHouse groups the period totals and daily activity together, and counts the session
starts and breakdowns separately. insights.summary_answer turns them into the page.
"""

from ...insights import (
    SCOPED_DIMENSIONS,
    active_bounds,
    active_numbers,
    summary_answer,
    summary_periods,
)
from .. import sessions
from ..filters import IDENTIFIED, Binder, Scope, local_day, param
from . import exact, rows

BREAKDOWN_ROWS = 15


def languages(clickhouse, game_id, start, end, filters):
    """Players by the language their device was set to at their newest session start in the range.

    The SDK sends a language tag ("pt-BR", "zh-Hans-CN"). Regions are dropped (Country shows
    them), except that Chinese keeps its script, since the two are translated separately. Players
    whose build doesn't send the tag are "unknown"."""
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    tag = param(b, "language")
    found = rows(
        clickhouse,
        f"""SELECT multiIf(NOT match(language, '^[a-z]{{2,3}}$') OR language = 'und', 'unknown',
                           language != 'zh', language,
                           has(parts, 'hant') OR (NOT has(parts, 'hans')
                               AND hasAny(parts, ['tw', 'hk', 'mo'])), 'zh-Hant', 'zh-Hans')
                       AS value,
                   count() AS players
            FROM (SELECT splitByChar('-', replaceAll(lower(trimBoth(
                             argMax({tag}, (events.client_time, events.event_id)))), '_', '-'))
                             AS parts,
                         parts[1] AS language
                  FROM {scope.from_sql}
                  WHERE {scope.where} AND {IDENTIFIED} AND events.name = 'session_start'
                  GROUP BY events.player)
            GROUP BY value ORDER BY players DESC, value""",
        b.values,
    )
    known = [row for row in found if row["value"] != "unknown"]
    return known[:BREAKDOWN_ROWS] + [row for row in found if row["value"] == "unknown"]


def summary(clickhouse, storage, game_id, start, end, filters, timezone_offset_minutes=0):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    previous_start, earliest = summary_periods(start, end)
    month, week = active_bounds(end)
    offset = timezone_offset_minutes

    # The total group also counts the unfiltered events. Each day group supplies the chart
    # and the DAU used by the active-user figures.
    b = Binder()
    scope = Scope(b, game_id, earliest, end, filters)
    every = Scope(b, game_id, earliest, end)
    first, since, before = b.time(start), b.time(month), b.time(previous_start)
    current = f"t >= {first}"
    now_ = f"({current} AND picked)"
    then = f"(t >= {before} AND t < {first} AND picked)"
    active = "(identified AND picked)"
    who = "player"
    found = rows(
        clickhouse,
        f"""SELECT grouping(day) AS total, {local_day(b, offset, "t")} AS day,
                   countIf({now_}) AS events,
                   uniqExactIf({who}, {now_} AND identified) AS players,
                   countIf({now_} AND identified) AS identified_events,
                   countIf({now_} AND NOT identified) AS anonymous_events,
                   countIf({then}) AS previous_events,
                   uniqExactIf({who}, {then} AND identified) AS previous_players,
                   uniqExactIf({who}, {now_} AND identified AND name = 'first_open')
                       AS new_players,
                   uniqExactIf({who}, {active} AND t >= {b.time(week)}) AS wau,
                   uniqExactIf({who}, {active} AND t >= {since}) AS mau,
                   countIf({current}) AS raw_events
            FROM (SELECT events.player AS player, events.client_time AS t, events.name AS name,
                         {IDENTIFIED} AS identified, toUInt8({scope.where}) AS picked
                  FROM {scope.from_sql} WHERE {every.where})
            GROUP BY GROUPING SETS ((), (day)) ORDER BY total DESC, day""",
        b.values,
    )
    counts, *activity_days = found

    # Sessions: each counts once, on the day it began (its first event read).
    b = Binder()
    scope = Scope(b, game_id, earliest, end, filters)
    first, before = b.time(start), b.time(previous_start)
    inside = f"started >= {first}"
    (started,) = rows(
        clickhouse,
        f"""SELECT countIf({inside}) AS sessions,
                   countIf(started >= {before} AND started < {first}) AS previous,
                   sumMapIf([{local_day(b, offset, "started")}], [toUInt64(1)], {inside}) AS days
            FROM (SELECT min(events.client_time) AS started FROM {scope.from_sql}
                  WHERE {scope.where} AND {IDENTIFIED} AND events.session_id != ''
                  GROUP BY events.session_id)""",
        b.values,
    )
    per_day = {day.isoformat(): count for day, count in zip(*started["days"], strict=True)}

    days, daily = [], {}
    for row in activity_days:
        day = row["day"].isoformat()
        if row["mau"]:
            daily[day] = row["mau"]
        if row["events"]:
            days.append(
                {
                    "day": day,
                    "events": row["events"],
                    "players": row["players"],
                    "sessions": per_day.get(day, 0),
                }
            )

    # The breakdowns and the busiest events: one pass, every dimension's top rows. Rows that tie
    # come last value first, as SQLite's ORDER BY ... LIMIT returns them.
    b = Binder()
    scope = Scope(b, game_id, start, end, filters, environment=True)
    pairs = ", ".join(f"({b.text(name)}, {scope.dimension(name)})" for name in SCOPED_DIMENSIONS)
    breakdowns = {name: [] for name in SCOPED_DIMENSIONS}
    top_events = []
    for row in rows(
        clickhouse,
        f"""SELECT kv.1 AS dimension, kv.2 AS value, count() AS events,
                   uniqExactIf(player, identified) AS players
            FROM (SELECT [{pairs}, ('name', events.name)] AS pairs, events.player AS player,
                         {IDENTIFIED} AS identified
                  FROM {scope.from_sql} WHERE {scope.where})
            ARRAY JOIN pairs AS kv
            GROUP BY dimension, value
            ORDER BY dimension, if(dimension = 'name', 0, players) DESC, events DESC,
                     value DESC
            LIMIT {b.integer(BREAKDOWN_ROWS)} BY dimension""",
        b.values,
    ):
        dimension = row.pop("dimension")
        if dimension == "name":
            top_events.append({"name": row.pop("value"), **row})
        else:
            breakdowns[dimension].append(row)

    totals = {
        "events": counts["events"],
        "players": counts["players"],
        "sessions": started["sessions"],
        "identified_events": counts["identified_events"],
        "anonymous_events": counts["anonymous_events"],
    }
    previous = {
        "events": counts["previous_events"],
        "players": counts["previous_players"],
        "sessions": started["previous"],
    }
    return summary_answer(
        storage,
        game_id,
        start,
        end,
        timezone_offset_minutes,
        totals=totals,
        previous=previous,
        new_players=counts["new_players"],
        raw_events=counts["raw_events"],
        days=days,
        breakdowns=breakdowns,
        languages=languages(clickhouse, game_id, start, end, filters),
        top_events=top_events,
        active=active_numbers(daily, counts["wau"], counts["mau"], end, offset),
        playtime=sessions.playtime(clickhouse, game_id, start, end, filters),
    )
