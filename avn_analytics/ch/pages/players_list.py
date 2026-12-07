"""The Players list (`insights/players`, insights.players) from ClickHouse.

Every identified player active in the range under the filters, one grouped query: events,
sessions, first and last seen, platform, newest version, country, environment, whether they
have an account, the condition counts and the metric columns. Session lengths are each
session's length and outcome from ch/sessions.py, over the same events the SQLite page steps
(the range's, under the filters), averaged over the finished ones and added up per player. The
list is sorted and paged in SQL; only the page's rows (and their highest level and last event)
reach Python, and insights.player_listing_answer words the page.

Value columns and money sorts are computed in SQL before paging.
"""

import json

from fastapi import HTTPException

from ... import costs, insights, rules
from .. import filters as sql
from .. import sessions
from ..filters import IDENTIFIED, SESSION, Binder, Scope
from ..players import summary_sql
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


def supports(**_options):
    """All Players page question shapes are supported."""
    return True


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
    if agg in rules.VALUE_AGGS:
        of = metric.get("of") or metric.get("param")
        if not of:
            raise ValueError("Choose which parameter to show")
        rules.param_path(of)
        token = f"JSONExtractRaw(events.raw, 'params', {b.text(of)})"
        present = f"{token} NOT IN ('', 'null')"
        keyed = f"(events.client_time, {token})"
        if agg == "value_common":
            values = f"groupArrayIf({keyed}, {condition} AND {present})"
            tokens = f"arrayDistinct(arrayMap(x -> x.2, {values}))"
            ranked = (
                f"arraySort(t -> (arrayCount(x -> x.2 = t, {values}), "
                f"arrayMax(arrayMap(x -> x.1, arrayFilter(x -> x.2 = t, {values}))), t), {tokens})"
            )
            return f"nullIf(arrayElement({ranked}, -1), '')", "value"
        function = "minOrNullIf" if agg == "value_first" else "maxOrNullIf"
        return f"({function}({keyed}, {condition} AND {present})).2", "value"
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
):
    """insights.players for the questions `supports` accepts."""
    storage.get_game(game_id)
    if sort.startswith("metric") and sort[6:].isdigit() and int(sort[6:]) < len(metrics):
        order_by = f"m{int(sort[6:])}"
    elif sort in insights.VALUE_SORTS:
        order_by = "money_value"
    elif sort in SORTS:
        order_by = SORTS[sort]
    else:
        raise HTTPException(400, "Unknown sort")
    direction = "ASC" if order == "asc" else "DESC"
    clickhouse = exact(clickhouse)
    b = Binder()
    chosen = filters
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
    if sort in insights.VALUE_SORTS:
        lifetime = summary_sql(b, game_id)
        if sort == "campaign":
            worth = "v.campaign_max"
        elif sort == "earned":
            worth = "round(round(v.ad_revenue + v.banner_revenue, 6), 4)"
        else:
            cpi = _cpi_sql(b, clickhouse, storage, game_id)
            earned = "round(round(v.ad_revenue + v.banner_revenue, 6), 4)"
            worth = f"if(isNull({cpi}), NULL, round({earned} / ({cpi}), 4))"
        listed = (
            f"SELECT p.*, {worth} AS money_value FROM ({listed}) AS p "
            f"LEFT JOIN ({lifetime}) AS v ON v.player = p.player"
        )
    order_sql = f"{order_by} IS NULL, {order_by} {direction}, last_seen DESC, player"
    if sort in insights.VALUE_SORTS:
        order_sql = f"{order_by} IS NULL, {order_by} {direction}, player"
    elif sort.startswith("metric") and kinds[int(sort[6:])] == "value":
        # SQLite orders numbers before text, with text that is only a number made numeric.
        text = f"if(startsWith({order_by}, '\"'), JSONExtractString({order_by}), {order_by})"
        number = f"toFloat64OrNull({text})"
        order_sql = (
            f"{order_by} IS NULL, isNull({number}) {direction}, "
            f"{number} {direction}, if(isNull({number}), {text}, '') {direction}, "
            "last_seen DESC, player"
        )
    # Two plain reads rather than one with two scalar subqueries: each subquery would carry the
    # environment join and its own pipeline under FINAL.
    (total,) = rows(clickhouse, f"SELECT count() AS total FROM ({grouped})", b.values)
    (anonymous,) = rows(
        clickhouse,
        f"""SELECT count() AS events FROM {scope.from_sql}
            WHERE {scope.where} AND NOT {IDENTIFIED}""",
        b.values,
    )
    found = rows(
        clickhouse,
        f"""SELECT * FROM ({listed})
            ORDER BY {order_sql}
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
            item[f"m{position}"] = (
                time_text(value)
                if kind == "time"
                else rules.metric_value("x" + rules.VALUE_MARK + value)
                if kind == "value" and value is not None
                else value
            )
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


def _cpi_sql(b, clickhouse, storage, game_id):
    """A cost-record lookup, joined by media source, campaign and install day."""
    game = storage.get_game(game_id)
    if not storage.settings.cost_api_url:
        return "CAST(NULL AS Nullable(Float64))"
    c = Binder()
    first, last = clickhouse.read(
        f"SELECT minOrNull(client_time), maxOrNull(client_time) FROM events "
        f"WHERE game_id = {c.game(game_id)} AND name = 'first_open'",
        c.values,
    ).result_rows[0]
    if first is None:
        return "CAST(NULL AS Nullable(Float64))"
    costs.ensure(storage, game, first.date().isoformat(), last.date().isoformat())
    parts = {}
    for row in costs.rows(storage, game, first.date().isoformat(), last.date().isoformat()):
        key = (row["network"], row["campaign"], row["day"])
        spend, bought = parts.get(key, (0.0, 0))
        parts[key] = spend + row["cost"], bought + row["installs"]
    branches = []
    for (source, campaign, day), (spend, bought) in parts.items():
        if spend and bought:
            branches.extend(
                [
                    f"(v.media_source, v.campaign_max, toString(toDate(v.open_time))) = "
                    f"({b.text(source)}, {b.text(campaign)}, {b.text(day)})",
                    repr(spend / bought),
                ]
            )
    return (
        f"multiIf({', '.join(branches)}, NULL)" if branches else "CAST(NULL AS Nullable(Float64))"
    )
