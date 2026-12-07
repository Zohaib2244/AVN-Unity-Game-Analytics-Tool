from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from fastapi import HTTPException

from avn_analytics.auth import Accounts
from avn_analytics.models import GameCreate
from avn_analytics.storage import Storage


@pytest.fixture
def records_storage(clickhouse_settings, clickhouse):
    settings = replace(clickhouse_settings, records_store="clickhouse", admin_email="admin@test")
    storage = Storage(settings, clickhouse=clickhouse)
    storage.initialize()
    Accounts(storage, settings).initialize()
    return storage


def game_create():
    return GameCreate(name="Test", bundle_id="com.avn.test", platform="android")


def test_game_registration_is_unique_under_concurrent_writes(records_storage):
    barrier = Barrier(2)

    def register():
        barrier.wait(timeout=10)
        try:
            return records_storage.register_game(game_create())
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: register(), range(2)))
    games = records_storage.list_games()
    assert len(games) == 1
    winner = next(result for result in results if isinstance(result, dict))
    assert 409 in results
    assert records_storage.authorize_ingest(winner["key"]["api_key"]) == games[0]["id"]


def test_registration_crash_leaves_key_unusable(records_storage, monkeypatch):
    write = records_storage.records.write

    def crash(table, rows, **kwargs):
        if table == "games":
            raise RuntimeError("injected crash")
        return write(table, rows, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(records_storage.records, "write", crash)
        with pytest.raises(RuntimeError, match="injected crash"):
            records_storage.register_game(game_create())

    assert records_storage.list_games() == []
    (key,) = records_storage.records.rows("api_keys")
    with pytest.raises(HTTPException) as error:
        records_storage.authorize_ingest(key["api_key"])
    assert error.value.status_code == 401
    assert records_storage.register_game(game_create())["id"] != key["game_id"]
