"""The Players list (`insights/players`, insights.players) from ClickHouse.

Every identified player active in the range under the filters, one grouped query: events,
sessions, first and last seen, platform, newest version, country, environment, whether they
have an account, the condition counts and the metric columns. Session lengths are each
session's length and outcome from ch/sessions.py, over the same events the SQLite page steps
(the range's, under the filters), averaged over the finished ones and added up per player. The
list is sorted and paged in SQL; only the page's rows (and their highest level and last event)
reach Python, and insights.player_listing_answer words the page.

Value columns (a parameter's latest, first or most common value) and the money sorts (campaign,
earned, paid back) still answer from SQLite (`supports`): they are worked out per player in Python
today and move with the NutBot tools that share them (phase 6).
"""

import json

from fastapi import HTTPException

from ... import insights, rules
from .. import filters as sql
from .. import sessions
from ..filters import IDENTIFIED, SESSION, Binder, Scope
from . import exact, rows, time_text

SORTS = {
    "last_seen": "last_seen",
    "first_seen": "first_seen",
    "events": "events",
    "sessions": "sessions",
    "session_length": "avg_session_seconds",
    "playtime": "total_play_seconds",
    "version": "version_sort",
    "country": "country",
    "level": "level_sort",
    "player": "player",
}


def supports(sort="last_seen", metrics=(), **_options):
    """Whether this page can answer the question (else the route asks SQLite)."""
    return sort not in insights.VALUE_SORTS and not any(
        (metric.get("agg") or "count") in rules.VALUE_AGGS for metric in metrics
    )


def version_key_sql(value):
    """SQL: insights.version_key of a text: its first 8 digit groups as numbers, padded to at
    least four and written 12 wide, then '~' and the lower-cased text."""
    groups = (
        f"arrayMap(x -> if(length(x) >= 12, x, leftPad(x, 12, '0')),"
        f" arrayMap(x -> if(trimLeft(x, '0') = '', '0', trimLeft(x, '0')),"
        f" arrayResize(arraySlice(extractAll({value}, '[0-9]+'), 1, 8),"
        f" greatest(4, length(arraySlice(extractAll({value}, '[0-9]+'), 1, 8))), '0')))"
    )
    return f"concat(arrayStringConcat({groups}, '.'), '~', lowerUTF8({value}))"


def _metric_sql(b, metric, scope):
    """(SQL aggregate, kind) of a metric column (rules.metric_sql without the value columns)."""
    condition = sql.rule_sql(b, metric)
    agg = metric.get("agg") or "count"
    if agg == "count":
        return f"countIf({condition})", "number"
    if agg in ("first", "last"):
        function = "minOrNullIf" if agg == "first" else "maxOrNullIf"
        return f"{function}(events.client_time, {condition})", "time"
    of = metric.get("of") or metric.get("param")
    if agg not in ("max", "min", "sum") or not of:
        raise ValueError("Choose which parameter to total or compare")
    rules.param_path(of)  # the same check of the parameter's name
    number = sql.rule_number(b, of)
    return f"{agg}OrNullIf({number}, {condition} AND isNotNull({number}))", "number"


def _search(text):
    """SQLite's `player LIKE %text%` (ASCII case-insensitive, % and _ wildcards, no escape)."""
    return "%" + text.replace("\\", "\\\\") + "%"


def players(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters=None,
    search="",
    limit=50,
    offset=0,
    sort="last_seen",
    order="desc",
    conditions=(),
    metrics=(),
    sample_below=None,
    only_player=None,
):
    """insights.players for the questions `supports` accepts."""
    storage.get_game(game_id)
    if sort.startswith("metric") and sort[6:].isdigit() and int(sort[6:]) < len(metrics):
        order_by = f"m{int(sort[6:])}"
    elif sort in SORTS:
        order_by = SORTS[sort]
    else:
        raise HTTPException(400, "Unknown sort")
    direction = "ASC" if order == "asc" else "DESC"
    clickhouse = exact(clickhouse)
    b = Binder()
    chosen = filters
    if only_player is not None:
        chosen = {
            **(filters or {}),
            "segments": [*(filters or {}).get("segments", []), {"players": [str(only_player)]}],
        }
    scope = Scope(b, game_id, start, end, chosen, environment=True)

    columns, kinds = [], []
    for position, metric in enumerate(metrics):
        try:
            expression, kind = _metric_sql(b, metric, scope)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        columns.append(f", {expression} AS m{position}")
        kinds.append(kind)
    having = []
    if search:
        having.append(f"player ILIKE {b.text(_search(search))}")
    for rule in conditions:
        try:
            count = f"countIf({sql.rule_sql(b, rule)})"
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if rule.get("does") == "didnt":
            having.append(f"{count} = 0")
        else:
            having.append(f"{count} >= {b.integer(rule.get('min_times') or 1)}")
    having_sql = f"HAVING {' AND '.join(having)}" if having else ""

    version = "nullIf(events.app_version, '')"
    level = (
        f"if({sql.has(b, 'LEVEL_NUMBER')} AND {sql.typed_number(b, 'LEVEL_NUMBER')},"
        f" toFloat64OrNull({sql.param(b, 'LEVEL_NUMBER')}), NULL)"
    )
    grouped = f"""
        SELECT events.player AS player, count() AS events, uniqExact({SESSION}) AS sessions,
               min(events.client_time) AS first_seen, max(events.client_time) AS last_seen,
               max(nullIf(events.platform, '')) AS platform,
               argMaxIf({version}, ({version_key_sql(version)}, {version}), isNotNull({version}))
                   AS app_version,
               max(events.country) AS country,
               max({scope.dimension("environment")}) AS environment,
               toUInt8(max(isNotNull(events.user_id))) AS has_user_id,
               max({level}) AS level_sort
               {"".join(columns)}
        FROM {scope.from_sql} WHERE {scope.where} AND {IDENTIFIED}
        GROUP BY player {having_sql}"""
    # Each session's length and outcome over the range's events under the filters: sessions_sql
    # reads a day either side of what it is given, so it is given the range a day in.
    inner = (
        sql.timestamp_text(sql.micros(start) + int(sessions.EDGE.total_seconds() * 1e6)),
        sql.timestamp_text(sql.micros(end) - int(sessions.EDGE.total_seconds() * 1e6)),
    )
    lengths = f"""
        SELECT player,
               toNullable(if(countIf(status = 'closed') = 0, NULL,
                  sumKahanIf(seconds_raw, status = 'closed') / countIf(status = 'closed')))
                   AS avg_session_seconds,
               toNullable(sumKahan(seconds_raw)) AS total_play_seconds
        FROM ({sessions.sessions_sql(b, game_id, *inner, chosen, everything=True, by_player=True)})
        GROUP BY player"""
    # A player without a session gets the Nullable columns' default from the join: NULL.
    listed = f"""
        SELECT p.*, l.avg_session_seconds AS avg_session_seconds,
               l.total_play_seconds AS total_play_seconds,
               {version_key_sql("p.app_version")} AS version_sort
        FROM ({grouped}) AS p LEFT JOIN ({lengths}) AS l ON l.player = p.player"""
    # Two plain reads rather than one with two scalar subqueries: each subquery would carry the
    # environment join and its own pipeline under FINAL.
    (total,) = rows(clickhouse, f"SELECT count() AS total FROM ({grouped})", b.values)
    (anonymous,) = rows(
        clickhouse,
        f"""SELECT count() AS events FROM {scope.from_sql}
            WHERE {scope.where} AND NOT {IDENTIFIED}""",
        b.values,
    )
    sampled = f"WHERE CRC32(player) < {b.integer(sample_below)}" if sample_below is not None else ""
    found = rows(
        clickhouse,
        f"""SELECT * FROM ({listed}) {sampled}
            ORDER BY {order_by} IS NULL, {order_by} {direction}, last_seen DESC, player
            LIMIT {b.integer(limit)} OFFSET {b.integer(offset)}""",
        b.values,
    )
    page = []
    for row in found:
        item = {
            "player": row["player"],
            "events": row["events"],
            "sessions": row["sessions"],
            "avg_session_seconds": row["avg_session_seconds"],
            "total_play_seconds": row["total_play_seconds"],
            "first_seen": time_text(row["first_seen"]),
            "last_seen": time_text(row["last_seen"]),
            "platform": row["platform"],
            "app_version": row["app_version"],
            "country": row["country"],
            "environment": row["environment"],
            "has_user_id": row["has_user_id"],
        }
        for position, kind in enumerate(kinds):
            value = row[f"m{position}"]
            item[f"m{position}"] = time_text(value) if kind == "time" else value
        page.append(item)
    highest, last_events = _progress(clickhouse, scope, [item["player"] for item in page])
    return insights.player_listing_answer(
        page, total["total"], anonymous["events"], metrics, highest, last_events
    )


def _progress(clickhouse, scope, ids):
    """insights._player_progress for the listed players: highest LEVEL_NUMBER sent as a number,
    and the last event (by time, then event ID) under the range and filters."""
    if not ids:
        return {}, {}
    b = scope.b
    level = (
        f"if({sql.has(b, 'LEVEL_NUMBER')} AND {sql.typed_number(b, 'LEVEL_NUMBER')},"
        f" toFloat64OrNull({sql.param(b, 'LEVEL_NUMBER')}), NULL)"
    )
    highest, last_events = {}, {}
    for row in rows(
        clickhouse,
        f"""SELECT events.player AS player, max({level}) AS level,
                   argMax((events.name, events.raw), (events.client_time, events.event_id))
                       AS last
            FROM {scope.from_sql}
            WHERE {scope.where} AND events.player IN {b.texts(ids)}
            GROUP BY player""",
        b.values,
    ):
        if row["level"] is not None:
            highest[row["player"]] = int(row["level"])
        name, raw = row["last"]
        last_events[row["player"]] = insights.last_event(name, json.loads(raw).get("params") or {})
    return highest, last_events
