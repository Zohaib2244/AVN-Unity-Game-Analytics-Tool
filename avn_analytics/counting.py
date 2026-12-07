"""Count any event: the tool for questions no other tool answers.

One event name, up to six parameter tests (the same operators as everywhere else, from rules.py),
a metric (how many events, players or sessions; or the sum, average, minimum, maximum, median or
90th percentile of a numeric parameter) and up to two ways to split the answer (day, country,
platform, app version, build, or any parameter's value).

Names that end up in SQL (the parameter being measured, the parameters being grouped on) must be
plain names; the operators are a fixed list and every value is a bound argument.
"""

import re

METRICS = ("count", "players", "sessions", "sum", "avg", "min", "max", "median", "p90")
NUMERIC_METRICS = ("sum", "avg", "min", "max", "median", "p90")
OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "contains", "exists")
GROUPS = ("day", "country", "platform", "app_version", "build")
ORDERS = ("value_desc", "value_asc", "group")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
MAX_TESTS = 6
MAX_GROUPS = 2
MAX_LIMIT = 200


def _name(value, what):
    value = str(value or "")
    if not NAME.match(value):
        raise ValueError(f"{what} must be a plain name such as LEVEL_NUMBER.")
    return value


def _tests(where):
    if where is None:
        return []
    if not isinstance(where, list) or len(where) > MAX_TESTS:
        raise ValueError(f"where is a list of at most {MAX_TESTS} tests.")
    tests = []
    for item in where:
        if not isinstance(item, dict):
            raise ValueError('Each test looks like {"param": "STATE", "op": "eq", "value": "x"}.')
        op = item.get("op") or "eq"
        if op not in OPS:
            raise ValueError(f"op is one of: {', '.join(OPS)}.")
        value = item.get("value")
        if op != "exists" and (value is None or isinstance(value, dict | list)):
            raise ValueError(f"The test on {item.get('param')} needs a value.")
        tests.append({"param": _name(item.get("param"), "param"), "op": op, "value": value})
    return tests


def _groups(group_by):
    if group_by is None:
        return []
    if isinstance(group_by, str):
        group_by = [group_by]
    if not isinstance(group_by, list) or len(group_by) > MAX_GROUPS:
        raise ValueError(f"group_by is a list of at most {MAX_GROUPS} items.")
    found = []
    for item in group_by:
        item = str(item)
        if item.startswith("param:"):
            _name(item[6:], "param:NAME")
        elif item not in GROUPS:
            raise ValueError(f"group_by items are {', '.join(GROUPS)} or param:NAME.")
        if item in found:
            raise ValueError("Each group_by item can be used once.")
        found.append(item)
    return found


def _number(value, digits=6):
    return round(value, digits) if isinstance(value, int | float) else value


def _means(metric, param, tests, groups):
    what = {
        "count": "the number of events",
        "players": "the number of distinct players who sent one",
        "sessions": "the number of distinct sessions with one",
        "sum": f"the sum of {param}",
        "avg": f"the average of {param}",
        "min": f"the smallest {param}",
        "max": f"the largest {param}",
        "median": f"the median of {param}",
        "p90": f"the 90th percentile of {param} (90% of values are at or below it)",
    }[metric]
    text = f"value is {what} among the matching events"
    if groups:
        text += ", for each " + " and ".join(groups)
    text += ". events and players are how many events and distinct players each row rests on."
    if metric in NUMERIC_METRICS:
        text += f" ignored counts matching events with no numeric {param}, left out of the value."
    if tests:
        text += " Only events that pass every test in where are counted."
    return text
