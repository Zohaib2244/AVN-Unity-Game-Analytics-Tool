"""Frozen answers (tests/golden/*.json) that the ClickHouse reads are compared with.

Until v0.2.0 every ClickHouse page and tool was asked the same question as its SQLite function
and the two answers compared. SQLite is gone; the answers it gave on the deterministic test games
(tests/conftest.py `ch_games`, built at fixed times from tests/synthetic.py's ANCHOR) were recorded
once and are kept here. `golden()` returns the next recorded answer of the running test, so a test
reads as before: `expected = golden()`, then the same `differences` and "settled" normalisers
(docs/clickhouse/DIFFERENCES.md) as when both stores were asked.

Values are stored as JSON with a few tags so that Python equality still holds after the round trip
(tuples, sets, dicts with non-text keys, dates).
"""

import base64
import json
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parent / "golden"
RECORD = os.environ.get("AVN_GOLDEN") == "record"

_state = {"node": None, "count": 0}
_files: dict[str, dict] = {}
_dirty: set[str] = set()


def _encode(value):
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, tuple):
        return {"__tuple__": [_encode(item) for item in value]}
    if isinstance(value, set | frozenset):
        return {"__set__": sorted((_encode(item) for item in value), key=repr)}
    if isinstance(value, dict):
        if all(isinstance(key, str) and not key.startswith("__") for key in value):
            return {key: _encode(item) for key, item in value.items()}
        return {"__dict__": [[_encode(key), _encode(item)] for key, item in value.items()]}
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__decimal__": str(value)}
    if isinstance(value, UUID):
        return {"__uuid__": str(value)}
    if isinstance(value, bytes):
        return {"__bytes__": base64.b64encode(value).decode()}
    raise TypeError(f"golden: cannot store {type(value).__name__}")


def _decode(value):
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        (tag, item), *_ = value.items()
        if tag == "__tuple__":
            return tuple(_decode(part) for part in item)
        if tag == "__set__":
            return {_decode(part) for part in item}
        if tag == "__dict__":
            return {_decode(key): _decode(part) for key, part in item}
        if tag == "__datetime__":
            return datetime.fromisoformat(item)
        if tag == "__date__":
            return date.fromisoformat(item)
        if tag == "__decimal__":
            return Decimal(item)
        if tag == "__uuid__":
            return UUID(item)
        if tag == "__bytes__":
            return base64.b64decode(item)
    return {key: _decode(item) for key, item in value.items()}


def start(nodeid):
    """Called by conftest before each test."""
    _state["node"] = nodeid
    _state["count"] = 0


def _file(module):
    if module not in _files:
        path = ROOT / f"{module}.json"
        _files[module] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return _files[module]


def golden(compute=None, label=""):
    """The running test's next recorded answer. While recording (AVN_GOLDEN=record), `compute()`
    gives it and it is kept."""
    node = _state["node"]
    if node is None:
        raise RuntimeError("golden() outside a test")
    _state["count"] += 1
    path, _, name = node.partition("::")
    module = Path(path).stem
    key = f"{name}#{_state['count']}{':' + label if label else ''}"
    answers = _file(module)
    if RECORD:
        if compute is None:
            raise RuntimeError("golden(): nothing to record")
        value = compute()
        answers[key] = _encode(value)
        _dirty.add(module)
        return value
    if key not in answers:
        raise KeyError(f"No golden answer {key!r} in tests/golden/{module}.json")
    return _decode(answers[key])


def save():
    """Write the recorded files (called at the end of a recording session)."""
    ROOT.mkdir(exist_ok=True)
    for module in sorted(_dirty):
        answers = _files[module]
        lines = [
            f"{json.dumps(key)}: {json.dumps(answers[key], separators=(',', ':'))}"
            for key in sorted(answers)
        ]
        (ROOT / f"{module}.json").write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")
