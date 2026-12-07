"""Test helpers for the page tests (tests/test_ch_pages_*.py): admin routes asked of an app on the
shared test games (tests/conftest.py ch_games), compared with the answers recorded in
tests/golden."""

from contextlib import contextmanager

from fastapi.testclient import TestClient
from golden import golden

from avn_analytics.api import create_app

AUTH = {"Authorization": "Bearer " + "x" * 40}


@contextmanager
def both_apps(ch_games):
    """(None, client): an admin app on the shared test games' ClickHouse database. The first
    place held the SQLite app the answers were recorded from (tests/golden.py)."""
    with TestClient(create_app(ch_games.storage.settings, admin=True)) as client:
        yield None, client


def same_answer(clients, path, **params):
    """(the recorded answer, the app's answer) of GET path, asserting the app answered."""
    _, reads = clients
    response = reads.get(path, params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    return [golden(), response.json()]


def differences(expected, actual, path=""):
    """Where two JSON answers differ, as short lines (for failure messages). Numbers compare by
    value, as `==` does (0 and 0.0 are the same number)."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        lines = []
        for key in sorted(expected.keys() | actual.keys(), key=str):
            if key not in actual or key not in expected:
                lines.append(f"{path}.{key}: only on one side")
            else:
                lines += differences(expected[key], actual[key], f"{path}.{key}")
        return lines
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            sizes = f"{len(expected)} != {len(actual)} items"
            return [f"{path}: {sizes}: {expected!r:.300} / {actual!r:.300}"]
        pairs = enumerate(zip(expected, actual, strict=True))
        return [line for i, (a, b) in pairs for line in differences(a, b, f"{path}[{i}]")]
    if expected != actual or isinstance(expected, bool) is not isinstance(actual, bool):
        return [f"{path}: {expected!r} != {actual!r}"]
    return []
