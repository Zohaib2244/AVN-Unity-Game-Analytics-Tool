"""Nested event predicates shared by timeline highlights and event activity queries."""

import math
import re


def numeric_value(value):
    """Finite decimal numbers, with identical syntax in the browser and SQLite compiler."""
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        return None
    number = float(text)
    return number if math.isfinite(number) else None
