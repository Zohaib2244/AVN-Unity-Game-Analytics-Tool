from dataclasses import replace
from datetime import timedelta

import pytest
from test_retention import CLIENT, NOW, OLD, install, refresh, send, step

from avn_analytics import archive_rebuild, history, journeys, level_rows, retention
from avn_analytics import storage as storage_module
from avn_analytics.models import timestamp
from avn_analytics.storage import Storage

START = timestamp(CLIENT - timedelta(hours=1))
END = timestamp(CLIENT + timedelta(hours=1))


def _redeliver(tmp_path, monkeypatch, *, same_receipt=False, move=False):
    storage, game, _ = install(tmp_path)
    event = send(
        storage,
        game,
        monkeypatch,
        OLD,
        0,
        "LEVEL_ANALYSIS",
        {"STATE": "Started", "LEVEL_NUMBER": 1},
    )
    refresh(storage, game)
    while step(storage, game):
        pass
    later = NOW + timedelta(days=91)
    while retention.maintenance(storage, game, later, 45):
        pass
    received = OLD if same_receipt else later
    monkeypatch.setattr(
        storage_module, "timestamp", lambda moment=None: timestamp(moment or received)
    )
    if move:
        event.resolved[0].client_ts = CLIENT + timedelta(minutes=5)
        event.resolved[0].device_id = "moved-player"
    assert storage.ingest(game, event, country="US")["accepted"] == 1
    return storage, game


def test_distinct_archive_receipts_survive_upgrade(tmp_path, monkeypatch):
    storage, game = _redeliver(tmp_path, monkeypatch)
    expected = journeys.level_progress(storage, game, START, END)
    assert expected["levels"][0]["attempts"] == 2
    with storage.connect(storage.game_path(game)) as connection:
        level_rows.SUMMARY._set(connection, version=level_rows.VERSION - 1)
    for _ in range(30):
        if not archive_rebuild.step(storage, game, lambda: False):
            break
    else:
        pytest.fail("The archive replay did not finish")
    assert journeys.level_progress(storage, game, START, END) == expected


@pytest.mark.parametrize("move", [False, True])
def test_replayed_archive_receipt_counts_once_before_and_after_catch_up(
    tmp_path, monkeypatch, move
):
    storage, game = _redeliver(tmp_path, monkeypatch, same_receipt=True, move=move)
    for caught_up in (False, True):
        if caught_up:
            with storage.connect(storage.game_path(game)) as connection:
                level_rows.SUMMARY.refresh(connection)
        result = journeys.level_progress(storage, game, START, END)
        assert result["levels"][0]["attempts"] == 1
        detail = journeys.level_players(storage, game, START, END, {}, 1, group="started")
        assert [player["tries"] for player in detail["players"]] == [1]
        if move:
            assert detail["players"][0]["player"] == "moved-player"


@pytest.mark.parametrize("level_rollup", [False, True])
def test_levels_refuse_event_segments_after_archive(tmp_path, monkeypatch, level_rollup):
    storage, game, _ = install(tmp_path)
    send(storage, game, monkeypatch, OLD, 0, "qualifying_event")
    send(
        storage,
        game,
        monkeypatch,
        NOW,
        10,
        "LEVEL_ANALYSIS",
        {
            "STATE": "Started",
            "LEVEL_NUMBER": 1,
        },
    )
    refresh(storage, game)
    filters = {"segments": [{"event": "qualifying_event"}]}
    assert journeys.level_progress(storage, game, START, END, filters)["levels"]
    while step(storage, game):
        pass
    storage = Storage(replace(storage.settings, level_rollup=level_rollup))
    result = history.answer(lambda: journeys.level_progress(storage, game, START, END, filters))
    assert result["available"] is False
    assert result["reason"] == "This segment needs player history from the archive."
    explicit = {"segments": [{"players": ["device"]}]}
    assert journeys.level_progress(storage, game, START, END, explicit)["levels"]
