"""The game Overview (`insights/summary`, insights.summary) from ClickHouse.

The SQLite page copies the events from the earliest moment it reads (the period before this one,
or the 30 days active users look back over) into a temporary table and counts that table a dozen
times. Here the same counts are four grouped queries over the filtered events plus the session
lengths of ch/sessions.py; insights.summary_answer turns them into the page.
"""

from ...insights import (
    SCOPED_DIMENSIONS,
    active_bounds,
    active_numbers,
    summary_answer,
    summary_periods,
)
from .. import sessions
from ..filters import IDENTIFIED, Binder, Scope, local_day
from . import exact, rows

BREAKDOWN_ROWS = 15


def summary(clickhouse, storage, game_id, start, end, filters, timezone_offset_minutes=0):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    previous_start, earliest = summary_periods(start, end)
    month, week = active_bounds(end)
    offset = timezone_offset_minutes

    # Totals of this period and the one before, new players, WAU and MAU, events of the range.
    b = Binder()
    scope = Scope(b, game_id, earliest, end, filters)
    every = Scope(b, game_id, start, end)
    first, since, before = b.time(start), b.time(month), b.time(previous_start)
    now_ = f"events.client_time >= {first}"
    then = f"events.client_time >= {before} AND events.client_time < {first}"
    who = "events.player"
    (counts,) = rows(
        clickhouse,
        f"""SELECT countIf({now_}) AS events,
                   uniqExactIf({who}, {now_} AND {IDENTIFIED}) AS players,
                   countIf({now_} AND {IDENTIFIED}) AS identified_events,
                   countIf({now_} AND NOT {IDENTIFIED}) AS anonymous_events,
                   countIf({then}) AS previous_events,
                   uniqExactIf({who}, {then} AND {IDENTIFIED}) AS previous_players,
                   uniqExactIf({who}, {now_} AND {IDENTIFIED} AND events.name = 'first_open')
                       AS new_players,
                   uniqExactIf({who}, {IDENTIFIED} AND events.client_time >= {b.time(week)})
                       AS wau,
                   uniqExactIf({who}, {IDENTIFIED} AND events.client_time >= {since}) AS mau,
                   (SELECT count() FROM events WHERE {every.where}) AS raw_events
            FROM {scope.from_sql} WHERE {scope.where}""",
        b.values,
    )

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

    # Players per viewer's day: of the range (the daily series) and of the last 30 days (DAU).
    b = Binder()
    scope = Scope(b, game_id, min(start, month), end, filters)
    first, since = b.time(start), b.time(month)
    now_ = f"events.client_time >= {first}"
    days, daily = [], {}
    for row in rows(
        clickhouse,
        f"""SELECT {local_day(b, offset)} AS day, countIf({now_}) AS events,
                   uniqExactIf(events.player, {now_} AND {IDENTIFIED}) AS players,
                   uniqExactIf(events.player, events.client_time >= {since} AND {IDENTIFIED})
                       AS active
            FROM {scope.from_sql} WHERE {scope.where} GROUP BY day ORDER BY day""",
        b.values,
    ):
        day = row["day"].isoformat()
        if row["active"]:
            daily[day] = row["active"]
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
        top_events=top_events,
        active=active_numbers(daily, counts["wau"], counts["mau"], end, offset),
        playtime=sessions.playtime(clickhouse, game_id, start, end, filters),
    )
