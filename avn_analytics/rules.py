"""Event rules as SQL: "an event, optionally with a parameter test", and what to do with it.

The same small vocabulary is used wherever the dashboard asks "players who did X": a condition
(did / didn't do an event, optionally with a parameter test) filters players, and a metric
(how many times, highest/lowest/total of a parameter, first/last time, or the value of a
parameter on the latest / first / most common matching event) adds a column and a sort key. A
rule may carry further `tests`, all of which must hold. Everything works on one game's events:
the raw events (payload holds the event as JSON, parameters under $.params) or the analytics
facts (params holds the parameters as JSON), picked with `document`: PAYLOAD or PARAMS.
"""

import json
import math
import re

NUMERIC_TYPES = "('integer', 'real')"
PAYLOAD = ("payload", "$.params")  # (column, JSON path of the parameters in it)
PARAMS = ("params", "$")


def param_path(param, document=PAYLOAD):
    if '"' in param or "\\" in param:
        raise ValueError("Parameter names can't contain quotes")
    return f'{document[1]}."{param}"'


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_number(expr):
    """SQL: the extracted value is a number, or text that is only a number."""
    return (
        f"({expr} IS NOT NULL AND (typeof({expr}) IN {NUMERIC_TYPES} OR "
        f"(typeof({expr}) = 'text' AND {expr} <> '' AND trim({expr}, '0123456789.-') = '')))"
    )


def test_sql(param, op, value, document=PAYLOAD):
    """SQL and arguments for one parameter test (op: eq ne gt gte lt lte contains exists)."""
    path = param_path(param, document)
    expr = f"json_extract({document[0]}, ?)"
    if op == "exists":
        return f"{expr} IS NOT NULL", [path]
    number = _number(value)
    if op in ("eq", "ne"):
        if number is not None:
            same = f"({expr} = ? OR CAST({expr} AS TEXT) = ?)"
            args = [path, number, path, str(value)]
        else:
            same = f"CAST({expr} AS TEXT) = ?"
            args = [path, str(value)]
        if op == "eq":
            return same, args
        return f"({expr} IS NOT NULL AND NOT {same})", [path, *args]
    if op == "contains":
        return f"instr(lower(CAST({expr} AS TEXT)), lower(?)) > 0", [path, str(value)]
    if op in ("gt", "gte", "lt", "lte"):
        if number is None:
            raise ValueError("Compare with a number")
        symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        guard = _is_number(expr)
        return (
            f"({guard} AND CAST({expr} AS REAL) {symbol} ?)",
            [path] * (guard.count("?") + 1) + [number],
        )
    raise ValueError(f"Unknown operator {op}")


def condition_sql(rule, document=PAYLOAD):
    """SQL and arguments true for an event matching rule {event, param, op, value}, and every
    one of its further `tests` ({param, op, value}) when it has some."""
    clause, args = "name = ?", [rule["event"]]
    tests = [rule] if rule.get("param") else []
    tests += [test for test in rule.get("tests") or () if test.get("param")]
    for test in tests:
        sql, test_args = test_sql(
            test["param"], test.get("op") or "eq", test.get("value", ""), document
        )
        clause, args = f"{clause} AND {sql}", [*args, *test_args]
    return f"({clause})", args


def count_sql(rule, document=PAYLOAD):
    condition, args = condition_sql(rule, document)
    return f"sum(CASE WHEN {condition} THEN 1 ELSE 0 END)", args


VALUE_AGGS = ("value_last", "value_first", "value_common")
VALUE_MARK = "\x1f"  # between an event's time and the JSON of its value in a keyed value
# Text that is only a number: shown and sorted as that number.
INTEGER_TEXT = re.compile(r"-?[0-9]+\Z")
NUMBER_TEXT = re.compile(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?\Z")


def metric_sql(metric, document=PAYLOAD, time="client_ts", integer_times=False):
    """SQL aggregate (per player) and arguments for a metric.

    The value aggregates (VALUE_AGGS) show the `of` parameter of the player's latest, first or
    most common matching event that has it, as metric_value() turns it out: a number when the
    value is one (or text that is only a number), else text; NULL when no event has it. They
    need the SQL functions of value_functions(). `time` is the event time column, integer
    microseconds when `integer_times`."""
    condition, args = condition_sql(metric, document)
    agg = metric.get("agg") or "count"
    if agg == "count":
        return f"sum(CASE WHEN {condition} THEN 1 ELSE 0 END)", args
    if agg in ("first", "last"):
        function = "min" if agg == "first" else "max"
        return f"{function}(CASE WHEN {condition} THEN client_ts END)", args
    if agg in VALUE_AGGS:
        of = metric.get("of") or metric.get("param")
        if not of:
            raise ValueError("Choose which parameter to show")
        path = param_path(of, document)
        # The time first, at a fixed width, so the largest / smallest keyed value is the latest /
        # first event's; then the value as JSON so its type survives (3 stays a number).
        width = "%020d" if integer_times else "%-40s"
        keyed = f"printf('{width}', {time}) || char(31) || ({document[0]} -> ?)"
        present = f"json_extract({document[0]}, ?) IS NOT NULL"
        if agg == "value_common":
            return (
                f"metric_value(common_value({keyed}) FILTER (WHERE {condition} AND {present}))",
                [path, *args, path],
            )
        function = "min" if agg == "value_first" else "max"
        return (
            f"metric_value({function}(CASE WHEN {condition} AND {present} THEN {keyed} END))",
            [*args, path, path],
        )
    of = metric.get("of") or metric.get("param")
    if agg not in ("max", "min", "sum") or not of:
        raise ValueError("Choose which parameter to total or compare")
    expr = f"json_extract({document[0]}, ?)"
    guard = _is_number(expr)
    return (
        f"{agg}(CASE WHEN {condition} AND {guard} THEN CAST({expr} AS REAL) END)",
        [*args, *([param_path(of, document)] * (guard.count("?") + 1))],
    )


def metric_value(keyed):
    """The value of a keyed value (see metric_sql): a number for a JSON number or for text that
    is only a number (so "3" and 3 sort as numbers), true/false as text, else the text."""
    if keyed is None:
        return None
    try:
        value = json.loads(keyed.split(VALUE_MARK, 1)[1])
    except (IndexError, ValueError):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return value
    if isinstance(value, str):
        if INTEGER_TEXT.match(value) and abs(int(value)) < 2**63:
            return int(value)
        if NUMBER_TEXT.match(value) and math.isfinite(float(value)):
            return float(value)
        return value
    return json.dumps(value, separators=(",", ":"))  # an object or a list, as sent


class CommonValue:
    """Aggregate: the keyed value (see metric_sql) whose value occurs most often; ties go to the
    value seen latest. Returns that value's latest keyed value."""

    def __init__(self):
        self.seen = {}

    def step(self, keyed):
        if keyed is None:
            return
        key, _, value = keyed.partition(VALUE_MARK)
        count, latest = self.seen.get(value, (0, ""))
        self.seen[value] = (count + 1, max(latest, key))

    def finalize(self):
        if not self.seen:
            return None
        value, (_, key) = max(self.seen.items(), key=lambda item: (item[1][0], item[1][1], item[0]))
        return f"{key}{VALUE_MARK}{value}"


def sql_text(value):
    """CAST(value AS TEXT) as SQLite writes it, for values made text outside SQL."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, float):
        text = f"{value:.15g}"
        return text if any(c in text for c in ".en") else f"{text}.0"
    return str(value)


def value_functions(connection):
    """The SQL functions the value aggregates of metric_sql use."""
    connection.create_function("metric_value", 1, metric_value, deterministic=True)
    connection.create_aggregate("common_value", 1, CommonValue)
