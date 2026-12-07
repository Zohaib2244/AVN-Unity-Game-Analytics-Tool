"""Test helpers for the ported pages (tests/test_ch_pages_*.py): the same admin routes asked of
one app reading SQLite and one reading ClickHouse (AVN_READS), over the ch_games test games."""

from contextlib import contextmanager
from dataclasses import replace

from fastapi.testclient import TestClient
from golden import golden

from avn_analytics.api import create_app

AUTH = {"Authorization": "Bearer " + "x" * 40}


@contextmanager
def both_apps(ch_games):
    """(sqlite client, clickhouse client): admin apps on the test games' data directory, the
    second reading ClickHouse (the database ch_games loaded)."""
    clickhouse = ch_games.clickhouse._settings
    settings = replace(
        ch_games.storage.settings,
        clickhouse_url=clickhouse.clickhouse_url,
        clickhouse_password=clickhouse.clickhouse_password,
        clickhouse_read_password=clickhouse.clickhouse_read_password,
        clickhouse_database=clickhouse.clickhouse_database,
        query_seconds=clickhouse.query_seconds,
        query_memory=clickhouse.query_memory,
    )
    with (
        TestClient(create_app(settings, admin=True)) as sqlite,
        TestClient(create_app(replace(settings, reads="clickhouse"), admin=True)) as reads,
    ):
        yield sqlite, reads


def same_answer(clients, path, **params):
    """GET path on both apps; both answers (asserting both succeeded)."""

    def ask(client):
        response = client.get(path, params=params, headers=AUTH)
        assert response.status_code == 200, response.text
        return response.json()

    sqlite, reads = clients
    return [golden(lambda: ask(sqlite)), ask(reads)]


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
