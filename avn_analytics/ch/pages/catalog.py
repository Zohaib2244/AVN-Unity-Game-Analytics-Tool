"""Content / catalog (`insights/catalog`, insights.catalog) from ClickHouse.

The event names of the range under the filters, most sent first, each with its parameters (most
sent first) and up to 50 of each parameter's most common values. SQLite groups every (name,
parameter, value) of the range and keeps the first 50 values per parameter in Python; here the
grouping keeps them (`LIMIT 50 BY`), so only those rows leave the server.

ClickHouse keeps every event, so there is no archive cut (SQLite's history.clip) to apply.
Values are shown as SQLite's json_each gave them to Python: text as sent, JSON integers as
integers, other numbers as Python floats (events_page._shown).
"""

from ...insights import HIDDEN_PARAMS
from ..filters import Binder, Scope
from . import exact, rows
from .events_page import PAIRS, TOKEN_KIND, _shown

VALUES_SHOWN = 50


def catalog(clickhouse, storage, game_id, start, end, filters=None):
    """insights.catalog: {"events": [{name, count, params: [{key, count, values}]}]}."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    # Rows that tie on their count come last value first, as SQLite's sorter returns them.
    events = {
        row["name"]: {"name": row["name"], "count": row["count"], "params": {}}
        for row in rows(
            clickhouse,
            f"""SELECT events.name AS name, count() AS count
                FROM {scope.from_sql} WHERE {scope.where}
                GROUP BY name ORDER BY count DESC, name DESC""",
            b.values,
        )
    }
    sent = "events.params[kv.1]"
    pairs = f"""
        SELECT events.name AS name, kv.1 AS key, {TOKEN_KIND} AS kind,
               match({sent}, '^-?[0-9]+$') AS whole,
               if(kind = 'number' AND NOT whole, toString(toFloat64OrNull({sent})), {sent})
                   AS value
        FROM {scope.from_sql} ARRAY JOIN {PAIRS} AS kv
        WHERE {scope.where} AND notEmpty(events.params)
          AND kv.1 NOT IN {b.texts(sorted(HIDDEN_PARAMS))}"""
    totals = {
        (row["name"], row["key"]): row["count"]
        for row in rows(
            clickhouse,
            f"SELECT name, key, count() AS count FROM ({pairs}) GROUP BY name, key",
            b.values,
        )
    }
    found = rows(
        clickhouse,
        f"""SELECT name, key, kind, whole, value, count() AS count FROM ({pairs})
            GROUP BY name, key, kind, whole, value
            ORDER BY name, key, count DESC, kind = 'string' DESC,
                     if(kind = 'string', 0, toFloat64OrZero(value)) DESC, value DESC
            LIMIT {VALUES_SHOWN} BY name, key""",
        b.values,
    )
    for row in found:
        if row["name"] not in events:
            continue
        param = events[row["name"]]["params"].setdefault(
            row["key"], {"key": row["key"], "count": totals[row["name"], row["key"]], "values": []}
        )
        param["values"].append(_shown(row["kind"], row["whole"], row["value"]))
    for event in events.values():
        # Parameters tie on their count in the order SQLite first met them: by their most
        # common value's count, then as above.
        event["params"] = sorted(event["params"].values(), key=lambda item: -item["count"])
    return {"events": list(events.values())}
