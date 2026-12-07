"""The Events page (`insights/events`, events.overview) and one event's detail
(`insights/events/detail`, events.detail) from ClickHouse.

SQLite answers the all-time parts (every event name's totals and players, every parameter ever
sent and its JSON types) from the kept event_stats rows and the range parts from scope_events.
Here both are grouped queries over the events; events.overview_answer / detail_answer shape the
page, so both paths word and order it the same way.

Parameter types are JSON types (text or number). ClickHouse keeps parameter values as text, so a
parameter's types are read from each event's raw envelope (`JSONExtractKeysAndValuesRaw`), as
SQLite's json_each read them from the stored JSON.
"""

import json
from collections import defaultdict

from fastapi import HTTPException

from ...events import SAMPLES, TOP_VALUES, detail_answer, overview_answer
from ...insights import HIDDEN_PARAMS
from ..filters import IDENTIFIED, SESSION, Binder, Scope, local_day
from . import exact, rows, time_text

# A parameter's JSON type from its token in the raw envelope, as json_each typed it: text
# ('"...'), a number, or anything else (true, false, null, an object or a list), which the pages
# leave out.
TOKEN_KIND = "multiIf(startsWith(kv.2, '\"'), 'string', match(kv.2, '^-?[0-9]'), 'number', '')"
PAIRS = "JSONExtractKeysAndValuesRaw(events.raw, 'params')"


def _client_text(row, moment="client_time", raw="client_ts_raw"):
    """The client time as SQLite stored it: the original text of a time that did not parse."""
    return row[raw] if row.get(raw) is not None else time_text(row[moment])


def observed_params(clickhouse, game_id):
    """events._observed_params over the whole history: name -> key -> {types, count}."""
    b = Binder()
    seen = defaultdict(dict)
    for row in rows(
        clickhouse,
        f"""SELECT events.name AS name, kv.1 AS key, {TOKEN_KIND} AS kind, count() AS count
            FROM events ARRAY JOIN {PAIRS} AS kv
            WHERE events.game_id = {b.game(game_id)} AND notEmpty(events.params)
            GROUP BY name, key, kind ORDER BY name, key, kind""",
        b.values,
    ):
        if row["key"] in HIDDEN_PARAMS or not row["kind"]:
            continue
        item = seen[row["name"]].setdefault(row["key"], {"types": [], "count": 0})
        item["count"] += row["count"]
        if row["kind"] not in item["types"]:
            item["types"].append(row["kind"])
    return seen


def overview(clickhouse, storage, game_id, start, end, filters, timezone_offset_minutes=0):
    """events.overview."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    ever = {}
    for row in rows(
        clickhouse,
        f"""SELECT name, count() AS events, uniqExactIf(player, player != '') AS players,
                   argMin((client_time, client_ts_raw), client_time) AS first,
                   argMax((client_time, client_ts_raw), client_time) AS last
            FROM events WHERE game_id = {b.game(game_id)} GROUP BY name""",
        b.values,
    ):
        ever[row["name"]] = {
            "name": row["name"],
            "events": row["events"],
            "players": row["players"],
            "first_seen": _client_text(dict(zip(("t", "r"), row["first"], strict=True)), "t", "r"),
            "last_seen": _client_text(dict(zip(("t", "r"), row["last"], strict=True)), "t", "r"),
        }

    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    ranged = {
        row["name"]: {**row, "last_seen": time_text(row["last_seen"])}
        for row in rows(
            clickhouse,
            f"""SELECT events.name AS name, count() AS events,
                       uniqExactIf(events.player, {IDENTIFIED}) AS players,
                       uniqExact({SESSION}) AS sessions,
                       max(events.client_time) AS last_seen
                FROM {scope.from_sql} WHERE {scope.where} GROUP BY name""",
            b.values,
        )
    }
    series = defaultdict(dict)
    for row in rows(
        clickhouse,
        f"""SELECT events.name AS name, {local_day(b, timezone_offset_minutes)} AS day,
                   count() AS events
            FROM {scope.from_sql} WHERE {scope.where} GROUP BY name, day""",
        b.values,
    ):
        series[row["name"]][row["day"].isoformat()] = row["events"]
    params = observed_params(clickhouse, game_id)
    return overview_answer(
        storage, game_id, start, end, timezone_offset_minutes, ever, ranged, series, params
    )


def _shown(kind, whole, text):
    """A parameter value as SQLite's json_each gave it to Python, as text: JSON integers as
    integers, other numbers as Python floats (text is the value's shortest decimal)."""
    if kind != "number":
        return text
    return str(int(text)) if whole else str(float(text))


def detail(clickhouse, storage, game_id, name, start, end, filters, timezone_offset_minutes=0):
    """events.detail."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    definition = storage.get_dictionary(game_id).get(name) or {}
    version = "if(events.app_version = '', 'unknown', events.app_version)"

    b = Binder()
    game, named = b.game(game_id), b.text(name)
    versions = [
        {**row, "last_seen": _client_text(row, "last", "last_raw")}
        for row in rows(
            clickhouse,
            f"""SELECT {version} AS version, count() AS events,
                       uniqExactIf(events.player, {IDENTIFIED}) AS players,
                       max(events.client_time) AS last,
                       argMax(events.client_ts_raw, events.client_time) AS last_raw
                FROM events WHERE events.game_id = {game} AND events.name = {named}
                GROUP BY version""",
            b.values,
        )
    ]
    for row in versions:
        del row["last"], row["last_raw"]
    if not versions and not definition:
        raise HTTPException(404, "No such event")
    every_version = [
        row["version"]
        for row in rows(
            clickhouse,
            f"SELECT DISTINCT {version} AS version FROM events WHERE events.game_id = {game}",
            b.values,
        )
    ]

    b = Binder()
    scope = Scope(b, game_id, start, end, filters, environment=True)
    where = f"{scope.where} AND events.name = {b.text(name)}"
    series = {
        row["day"].isoformat(): row
        for row in rows(
            clickhouse,
            f"""SELECT {local_day(b, timezone_offset_minutes)} AS day, count() AS events,
                       uniqExactIf(events.player, {IDENTIFIED}) AS players
                FROM {scope.from_sql} WHERE {where} GROUP BY day""",
            b.values,
        )
    }
    groups = {}
    for dimension, limit in (("environment", None), ("country", 8)):
        groups[dimension] = rows(
            clickhouse,
            f"""SELECT {scope.dimension(dimension)} AS value, count() AS events,
                       uniqExactIf(events.player, {IDENTIFIED}) AS players
                FROM {scope.from_sql} WHERE {where}
                GROUP BY value ORDER BY events DESC, value DESC
                {f"LIMIT {limit}" if limit else ""}""",
            b.values,
        )

    # Every parameter value of the range's events: per (key, JSON type, value) once, then the
    # parameter totals and the most common values from that, as the SQLite page does. Numbers
    # are grouped by value (1.50 and 1.5 are one value, as in SQLite).
    # The token gives the JSON type only: ClickHouse re-writes numbers in it (0.0 as 0). The
    # value is the parameter's text as sent.
    sent = "events.params[kv.1]"
    value = f"if(kind = 'number' AND NOT whole, toString(toFloat64OrNull({sent})), {sent})"
    values_sql = f"""
        SELECT kv.1 AS key, {TOKEN_KIND} AS kind, match({sent}, '^-?[0-9]+$') AS whole,
               {value} AS value, count() AS count
        FROM {scope.from_sql} ARRAY JOIN {PAIRS} AS kv
        WHERE {where} AND notEmpty(events.params)
        GROUP BY key, kind, whole, value"""
    params = {}
    for row in rows(
        clickhouse,
        f"""SELECT key, kind, sum(count) AS count, uniqExact(whole, value) AS distinct_values
            FROM ({values_sql}) GROUP BY key, kind ORDER BY key, kind""",
        b.values,
    ):
        if row["key"] in HIDDEN_PARAMS or not row["kind"]:
            continue
        item = params.setdefault(
            row["key"], {"key": row["key"], "types": [], "count": 0, "distinct": 0, "values": []}
        )
        item["count"] += row["count"]
        item["distinct"] = max(item["distinct"], row["distinct_values"])
        if row["kind"] not in item["types"]:
            item["types"].append(row["kind"])
    top = defaultdict(list)
    for row in rows(
        clickhouse,
        f"""SELECT key, kind, whole, value, sum(count) AS count FROM ({values_sql})
            WHERE kind != '' GROUP BY key, kind, whole, value
            ORDER BY count DESC, key, kind = 'string', toFloat64OrZero(value), value
            LIMIT 600""",
        b.values,
    ):
        if row["key"] in params and len(top[row["key"]]) < TOP_VALUES:
            shown = _shown(row["kind"], row["whole"], row["value"])[:80]
            top[row["key"]].append({"value": shown, "count": row["count"]})
    for key, item in params.items():
        item["values"] = top[key]
        item["description"] = (definition.get("params") or {}).get(key, "")

    samples = [
        {
            "client_ts": _client_text(row),
            "version": envelope.get("app_version"),
            "environment": row["environment"],
            "params": envelope.get("params") or {},
        }
        for row in rows(
            clickhouse,
            f"""SELECT events.client_time AS client_time, events.client_ts_raw AS client_ts_raw,
                       {scope.dimension("environment")} AS environment, events.raw AS raw
                FROM {scope.from_sql} WHERE {where}
                ORDER BY events.client_time DESC, events.event_id LIMIT {SAMPLES}""",
            b.values,
        )
        for envelope in [json.loads(row["raw"])]
    ]
    return detail_answer(
        storage,
        game_id,
        name,
        start,
        end,
        timezone_offset_minutes,
        versions=versions,
        every_version=every_version,
        series=series,
        environments=groups["environment"],
        countries=groups["country"],
        params=params,
        samples=samples,
    )


def activity(
    clickhouse, storage, game_id, name, start, end, filters, tree=None, timezone_offset_minutes=0
):
    from ... import events as old
    from ..filters import condition_sql

    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    active = rows(
        clickhouse,
        f"""SELECT uniqExactIf(events.player, events.player != '') AS n
                    FROM {scope.from_sql} WHERE {scope.where}""",
        b.values,
    )[0]["n"]
    predicate = condition_sql(b, tree) if tree else "1"
    where = f"{scope.where} AND events.name={b.text(name)} AND ({predicate})"
    totals = rows(
        clickhouse,
        f"""SELECT count() AS events,uniqExactIf(events.player, events.player != '') AS players,
                    countIf(events.player != '') AS identified_events
                    FROM {scope.from_sql} WHERE {where}""",
        b.values,
    )[0]
    found = rows(
        clickhouse,
        f"""SELECT toString({local_day(b, timezone_offset_minutes)}) AS day,
                            count() AS events,uniqExactIf(events.player, events.player != '')
                AS players
                    FROM {scope.from_sql} WHERE {where} GROUP BY day""",
        b.values,
    )
    return old.activity_answer(
        totals, active, {v["day"]: v for v in found}, start, end, timezone_offset_minutes
    )
