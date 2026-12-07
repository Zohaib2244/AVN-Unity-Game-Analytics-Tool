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

PAYLOAD = ("payload", "$.params")  # (column, JSON path of the parameters in it)


def param_path(param, document=PAYLOAD):
    if '"' in param or "\\" in param:
        raise ValueError("Parameter names can't contain quotes")
    return f'{document[1]}."{param}"'


VALUE_AGGS = ("value_last", "value_first", "value_common")
VALUE_MARK = "\x1f"  # between an event's time and the JSON of its value in a keyed value
# Text that is only a number: shown and sorted as that number.
INTEGER_TEXT = re.compile(r"-?[0-9]+\Z")
NUMBER_TEXT = re.compile(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?\Z")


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


def sql_text(value):
    """CAST(value AS TEXT) as SQLite writes it, for values made text outside SQL."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, float):
        text = f"{value:.15g}"
        return text if any(c in text for c in ".en") else f"{text}.0"
    return str(value)
