"""Free-form event counts and exact numeric statistics, aggregated in ClickHouse."""

from ... import counting as old
from ..filters import SESSION, Binder, Scope, has, rule_number, rule_test_sql
from ..filters import param as parameter
from . import exact, rows


def count_events(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters,
    event,
    where=None,
    metric=None,
    param=None,
    group_by=None,
    limit=50,
    order=None,
):
    metric, order = metric or "count", order or "value_desc"
    if metric not in old.METRICS:
        raise ValueError(f"metric is one of: {', '.join(old.METRICS)}.")
    if order not in old.ORDERS:
        raise ValueError(f"order is one of: {', '.join(old.ORDERS)}.")
    event = str(event or "").strip()
    if not event or len(event) > 128:
        raise ValueError("event is the exact event name (1 to 128 characters).")
    limit = max(1, min(int(limit or 50), old.MAX_LIMIT))
    tests, groups = old._tests(where), old._groups(group_by)
    numeric = metric in old.NUMERIC_METRICS
    if numeric:
        if not param:
            raise ValueError(f"metric {metric} needs param, the numeric parameter to measure.")
        param = old._name(param, "param")
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    clauses = [scope.where, f"events.name = {b.text(event)}"]
    clauses += [rule_test_sql(b, test["param"], test["op"], test["value"]) for test in tests]
    splits = []
    for item in groups:
        if item == "day":
            expression = "toString(toDate(events.client_time))"
        elif item.startswith("param:"):
            expression = f"if({has(b, item[6:])}, {parameter(b, item[6:])}, NULL)"
        else:
            expression = scope.dimension(item)
        splits.append(expression)
    names = [f"g{i}" for i in range(len(groups))]
    select = "".join(f", {value} AS {name}" for name, value in zip(names, splits, strict=True))
    number = rule_number(b, param) if numeric else "CAST(NULL AS Nullable(Float64))"
    hits = f"""SELECT events.player AS player, {SESSION} AS session_id,
                      {number} AS num {select}
               FROM {scope.from_sql} WHERE {" AND ".join(clauses)}"""
    functions = {
        "count": "count()",
        "players": "uniqExactIf(player, player != '')",
        "sessions": "uniqExact(session_id)",
        "sum": "sumOrNull(num)",
        "avg": "avgOrNull(num)",
        "min": "minOrNull(num)",
        "max": "maxOrNull(num)",
        "median": "quantileExactInclusiveOrNull(0.5)(num)",
        "p90": "if(count(num)=0,NULL,arraySort(groupArray(num))[toUInt64(ceil(0.9*count(num)))])",
    }
    shape = f"""count() AS events, uniqExactIf(player, player != '') AS players,
                countIf(isNull(num)) AS ignored, {functions[metric]} AS value"""
    total = rows(clickhouse, f"SELECT {shape} FROM ({hits})", b.values)[0]
    if not total["events"]:
        return {
            "available": False,
            "note": f"No {event} events match in this range with these tests and filters. "
            "Check the event name (list_events), the parameter names and the dates.",
        }
    by = f" GROUP BY {', '.join(names)}" if names else ""
    grouped = f"SELECT {', '.join(names + ['']) if names else ''}{shape} FROM ({hits}){by}"
    groups_total = rows(clickhouse, f"SELECT count() AS n FROM ({grouped})", b.values)[0]["n"]
    ordering = {
        "value_desc": "value DESC NULLS LAST, events DESC, ",
        "value_asc": "value ASC NULLS LAST, events DESC, ",
        "group": "",
    }[order]
    if metric in ("median", "p90"):
        ordering = ordering.replace("events DESC, ", "")
    found = rows(
        clickhouse,
        f"""SELECT * FROM ({grouped}) ORDER BY {ordering}
                    {", ".join(names) or "events"} LIMIT {b.integer(limit)}""",
        b.values,
    )
    result = {
        "available": True,
        "event": event,
        "metric": metric,
        "means": old._means(metric, param, tests, groups),
        "total": {
            key: old._number(total[key])
            for key in (
                ("value", "events", "players", "ignored")
                if numeric
                else ("value", "events", "players")
            )
        },
        "groups": groups_total if groups else None,
        "rows": [
            {
                "group": dict(zip(groups, [row[name] for name in names], strict=True)),
                "value": old._number(row["value"]),
                "events": row["events"],
                "players": row["players"],
                **({"ignored": row["ignored"]} if numeric else {}),
            }
            for row in found
        ],
    }
    if groups_total > len(found):
        result["note"] = f"{groups_total} groups matched; showing {len(found)}."
    return result
