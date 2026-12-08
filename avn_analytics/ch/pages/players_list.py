"""The Players list (`insights/players`, insights.players) from ClickHouse.

Every identified player active in the range under the filters, one grouped query: events,
sessions, first and last seen, platform, newest version, country, environment, whether they
have an account, the condition counts and the metric columns. Session lengths are each
session's length and outcome from ch/sessions.py, over the same events the SQLite page steps
(the range's, under the filters), averaged over the finished ones and added up per player. The
list is sorted and paged in SQL; only the page's rows (and their highest level and last event)
reach Python, and insights.player_listing_answer words the page.

Value columns (a parameter's latest, first or most common value) are picked in SQL as the JSON
the game sent and worded by rules.metric_value, as SQLite does; a column with any text in it is
text on every row. Money sorts join lifetime metrics and the campaign's cost per install to
the matching players before ranking.
"""

import json

from fastapi import HTTPException

from ... import insights, player_chips, rules, segments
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


def supports(**_question):
    """Whether this page can answer the question (else the route asks SQLite): every one now."""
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


# A value as the game sent it (JSON text), wrapped so the JSON functions read any kind of value.
def _sent(b, of):
    return f"JSONExtractRaw(events.raw, 'params', {b.text(of)})"


def _present(b, of):
    """The event has the parameter with a value other than JSON null (json_extract IS NOT NULL)."""
    return f"({sql.has(b, of)} AND JSONType(events.raw, 'params', {b.text(of)}) != 'Null')"


def _value_of(metric):
    of = metric.get("of") or metric.get("param")
    if not of:
        raise ValueError("Choose which parameter to show")
    rules.param_path(of)
    return of


def _metric_sql(b, metric, scope):
    """(SQL aggregate, kind) of a metric column (rules.metric_sql). A value column ("value") is
    the JSON text of the chosen event's value; value_common is joined in by _common_sql."""
    condition = sql.rule_sql(b, metric)
    agg = metric.get("agg") or "count"
    if agg in ("value_last", "value_first"):
        of = _value_of(metric)
        # The latest (first) event that has the value; at the same time, the larger (smaller)
        # JSON text, as SQLite's keyed text (time, then the value) compares.
        function = "argMaxIf" if agg == "value_last" else "argMinIf"
        sent = _sent(b, of)
        picked = (
            f"{function}({sent}, (events.client_time, {sent}), {condition} AND {_present(b, of)})"
        )
        return f"nullIf({picked}, '')", "value"
    if agg == "value_common":
        _value_of(metric)
        return "NULL", "value"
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


def _common_sql(b, metric, scope, name):
    """Per player, the value seen most often on the metric's events (rules.CommonValue): ties go
    to the value seen latest, then to the larger JSON text."""
    of = _value_of(metric)
    return f"""
        SELECT player AS {name}_player, argMax(value, (times, latest, value)) AS {name} FROM (
            SELECT events.player AS player, {_sent(b, of)} AS value, count() AS times,
                   max(events.client_time) AS latest
            FROM {scope.from_sql}
            WHERE {scope.where} AND {IDENTIFIED} AND {sql.rule_sql(b, metric)}
                AND {_present(b, of)}
            GROUP BY player, value)
        GROUP BY player"""


NUMBER_TEXT = r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$"


def _value_columns(column, name):
    """SQL columns of a value column's JSON text: {name}_text (1 when rules.metric_value makes it
    text), {name}_number (its number) and {name}_sort (its text as SQLite's CAST writes it, for
    a column that is text; numbers other than whole ones may read differently, see
    DIFFERENCES.md)."""
    wrapped = f"concat('{{\"v\":', {column}, '}}')"
    kind = f"JSONType({wrapped}, 'v')"
    text = f"JSONExtractString({wrapped}, 'v')"
    sent_as_text = f"({kind} = 'String' AND match({text}, '{NUMBER_TEXT}'))"
    number = (
        f"if({kind} IN ('Int64', 'UInt64', 'Double'), toFloat64OrNull({column}),"
        f" if({sent_as_text}, toFloat64OrNull({text}), NULL))"
    )
    numeric = f"isNotNull({number}) AND isFinite(assumeNotNull({number}))"
    whole = f"({numeric} AND {number} = round({number}) AND abs({number}) < 1e15)"
    shown = (
        f"multiIf({column} IS NULL, NULL,"
        f" {whole} AND ({kind} IN ('Int64', 'UInt64') OR match({text}, '^-?[0-9]+$')),"
        f" toString(toInt64({number})),"
        f" {whole}, concat(toString(toInt64({number})), '.0'),"
        f" {numeric}, toString({number}),"
        f" {kind} = 'String', {text}, {column})"
    )
    return (
        f"toUInt8({column} IS NOT NULL AND NOT ({numeric})) AS {name}_text,"
        f" if({numeric}, {number}, NULL) AS {name}_number, {shown} AS {name}_sort"
    )


def _search(text):
    """SQLite's `player LIKE %text%` (ASCII case-insensitive, % and _ wildcards, no escape)."""
    return "%" + text.replace("\\", "\\\\") + "%"


def _lengths_sql(b, game_id, start, end, chosen, players=None):
    """Length and outcome over precisely the filtered events in the range."""
    # sessions_sql widens the range by a day at either end.
    pad_us = int(sessions.EDGE.total_seconds() * 1e6)
    inner = (
        sql.timestamp_text(sql.micros(start) + pad_us),
        sql.timestamp_text(sql.micros(end) - pad_us),
    )
    if players is not None:
        chosen = {
            **(chosen or {}),
            "segments": [*(chosen or {}).get("segments", []), {"players": players}],
        }
    table = sessions.sessions_sql(b, game_id, *inner, chosen, everything=True, by_player=True)
    return f"""
        SELECT player AS l_player,
               toNullable(if(countIf(status = 'closed') = 0, NULL,
                  sumKahanIf(seconds_raw, status = 'closed') / countIf(status = 'closed')))
                   AS avg_session_seconds,
               toNullable(sumKahan(seconds_raw)) AS total_play_seconds
        FROM ({table})
        GROUP BY player"""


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
    """insights.players from ClickHouse."""
    game = storage.get_game(game_id)
    if sort.startswith("metric") and sort[6:].isdigit() and int(sort[6:]) < len(metrics):
        order_by = f"m{int(sort[6:])}"
    elif sort in SORTS:
        order_by = SORTS[sort]
    elif sort in insights.VALUE_SORTS:
        order_by = "money_sort"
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
    valued = [n for n, kind in enumerate(kinds) if kind == "value"]
    common = [n for n in valued if metrics[n].get("agg") == "value_common"]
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
    level_column = f", max({level}) AS level_sort" if sort == "level" else ""
    grouped = f"""
        SELECT events.player AS player, count() AS events, uniqExact({SESSION}) AS sessions,
               min(events.client_time) AS first_seen, max(events.client_time) AS last_seen,
               max(nullIf(events.platform, '')) AS platform,
               argMaxIf({version}, ({version_key_sql(version)}, {version}), isNotNull({version}))
                   AS app_version,
               max(events.country) AS country,
               max({scope.dimension("environment")}) AS environment,
               toUInt8(max(isNotNull(events.user_id))) AS has_user_id {level_column}
               {"".join(columns)}
        FROM {scope.from_sql} WHERE {scope.where} AND {IDENTIFIED}
        GROUP BY player {having_sql}"""
    length_sort = sort in ("session_length", "playtime")
    length_columns, length_join = "", ""
    if length_sort:
        lengths = _lengths_sql(b, game_id, start, end, chosen)
        length_columns = ", l.avg_session_seconds, l.total_play_seconds"
        length_join = f"LEFT JOIN ({lengths}) AS l ON l.l_player = p.player"
    # A player without a session gets the Nullable columns' default from the join: NULL.
    joins = "".join(
        f""" LEFT JOIN ({_common_sql(b, metrics[n], scope, f"c{n}")}) AS k{n}
             ON k{n}.c{n}_player = p.player"""
        for n in common
    )
    commons = "".join(f", nullIf(k{n}.c{n}, '') AS j{n}" for n in common)
    version_sort = (
        f", {version_key_sql('p.app_version')} AS version_sort" if sort == "version" else ""
    )
    sampled = f"CRC32(player) < {b.integer(sample_below)}" if sample_below is not None else ""
    money_columns, money_join = "", ""
    if sort in insights.VALUE_SORTS:
        cohort = f"SELECT player FROM ({grouped}) {'WHERE ' + sampled if sampled else ''}"
        worth = _value_sort_sql(b, clickhouse, storage, game_id, game, cohort, sort)
        if worth:
            money_join = f"LEFT JOIN ({worth}) AS m ON m.value_player = p.player"
            money_columns = ", m.money_sort AS money_sort"
        else:
            money_columns = ", NULL AS money_sort"
    listed = f"""
        SELECT p.*, count() OVER () AS total {length_columns} {version_sort} {commons}
               {money_columns}
        FROM ({grouped}) AS p {length_join} {joins} {money_join}"""
    if valued:
        # A value column with any text is text on every row (as SQLite shows and sorts it).
        described = ", ".join(
            _value_columns(f"j{n}" if n in common else f"m{n}", f"v{n}") for n in valued
        )
        anytext = ", ".join(f"max(v{n}_text) OVER () AS v{n}_anytext" for n in valued)
        listed = f"SELECT *, {anytext} FROM (SELECT *, {described} FROM ({listed}))"
    ordering = f"{order_by} IS NULL, {order_by} {direction}"
    if order_by.startswith("m") and order_by[1:].isdigit() and int(order_by[1:]) in valued:
        n = int(order_by[1:])
        value = f"j{n}" if n in common else f"m{n}"
        # The column is all text or all numbers (anytext is the same on every row).
        ordering = (
            f"{value} IS NULL, if(v{n}_anytext = 1, v{n}_sort, '') {direction},"
            f" if(v{n}_anytext = 1, NULL, v{n}_number) {direction}"
        )
    # Two plain reads rather than one with two scalar subqueries: each subquery would carry the
    # environment join and its own pipeline under FINAL.
    (anonymous,) = rows(
        clickhouse,
        f"""SELECT count() AS events FROM {scope.from_sql}
            WHERE {scope.where} AND NOT {IDENTIFIED}""",
        b.values,
    )
    tie = "player" if sort in insights.VALUE_SORTS else "last_seen DESC, player"
    found = rows(
        clickhouse,
        f"""SELECT * FROM ({listed}) {"WHERE " + sampled if sampled else ""}
            ORDER BY {ordering}, {tie}
            LIMIT {b.integer(limit)} OFFSET {b.integer(offset)}""",
        b.values,
    )
    total = (
        found[0]["total"]
        if found
        else clickhouse.read(f"SELECT count() FROM ({grouped})", b.values).result_rows[0][0]
    )
    if found and not length_sort:
        lengths_b = Binder()
        lengths = _lengths_sql(
            lengths_b, game_id, start, end, chosen, [row["player"] for row in found]
        )
        lengths_by_player = {
            row["l_player"]: row for row in rows(clickhouse, lengths, lengths_b.values)
        }
        for row in found:
            row.update(lengths_by_player.get(row["player"], {}))
    page = []
    for row in found:
        item = {
            "player": row["player"],
            "events": row["events"],
            "sessions": row["sessions"],
            "avg_session_seconds": row.get("avg_session_seconds"),
            "total_play_seconds": row.get("total_play_seconds"),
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
            if kind == "value":
                sent = row[f"j{position}"] if position in common else value
                value = rules.metric_value(f"{rules.VALUE_MARK}{sent}") if sent else None
                if row[f"v{position}_anytext"]:
                    value = rules.sql_text(value)
            item[f"m{position}"] = time_text(value) if kind == "time" else value
        page.append(item)
    highest, last_events = _progress(clickhouse, scope, [item["player"] for item in page])
    return insights.player_listing_answer(
        page, total, anonymous["events"], metrics, highest, last_events
    )


def _value_sort_sql(b, clickhouse, storage, game_id, game, cohort, sort):
    """The wallet metrics as player_chips.values_answer rounds and ranks them."""
    if sort == "paid_back" and not storage.settings.cost_api_url:
        return None
    lifetime = summary_sql(b, game_id, cohort=cohort)
    if sort == "campaign":
        return f"SELECT player AS value_player, campaign_max AS money_sort FROM ({lifetime})"
    micros = sql.python_round("ad_revenue + banner_revenue", segments.MONEY_DECIMALS)
    earned = sql.python_round(micros, 4)
    if sort == "earned":
        return f"SELECT player AS value_player, {earned} AS money_sort FROM ({lifetime})"
    first, last = clickhouse.read(
        f"SELECT minOrNull(toDate(open_time)), maxOrNull(toDate(open_time)) FROM ({lifetime})",
        b.values,
    ).result_rows[0]
    if first is None:
        return None
    cpis = player_chips.cost_per_install(storage, game, first.isoformat(), last.isoformat())
    if not cpis:
        return None
    values = b(
        [(network, campaign, day, cost) for (network, campaign, day), cost in cpis.items()],
        "Array(Tuple(String, String, String, Float64))",
    )
    paid = sql.python_round("(earned / nullIf(cost, 0))", 4)
    return f"""
        SELECT p.player AS value_player, {paid} AS money_sort
        FROM (
            SELECT player, media_source, campaign_max, toDate(open_time) AS installed,
                   {earned} AS earned FROM ({lifetime})
        ) AS p
        LEFT JOIN (
            SELECT t.1 AS source, t.2 AS campaign, toDate(t.3) AS day, t.4 AS cost
            FROM (SELECT arrayJoin({values}) AS t)
        ) AS c ON c.source = p.media_source AND c.campaign = p.campaign_max
              AND c.day = p.installed
    """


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
    highest, latest = {}, {}
    for row in rows(
        clickhouse,
        f"""SELECT events.player AS player, max({level}) AS level,
                   argMax((events.name, events.event_id), (events.client_time, events.event_id))
                       AS last
            FROM {scope.from_sql}
            WHERE {scope.where} AND events.player IN {b.texts(ids)}
            GROUP BY player""",
        b.values,
    ):
        if row["level"] is not None:
            highest[row["player"]] = int(row["level"])
        name, eid = row["last"]
        latest[eid] = (row["player"], name)
    if not latest:
        return highest, {}
    b = Binder()
    last_events = {}
    for eid, params in clickhouse.read(
        f"""SELECT event_id, JSONExtractRaw(raw, 'params')
            FROM events PREWHERE game_id = {b.game(scope.game_id)}
                AND event_id IN {b.texts(latest)}""",
        b.values,
    ).result_rows:
        player, name = latest[eid]
        last_events[player] = insights.last_event(
            name, (json.loads(params) or {}) if params else {}
        )
    return highest, last_events
