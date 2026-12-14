"""Audience previews and generations on ClickHouse."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from stores import make_storage

from avn_analytics import audiences, remote_config
from avn_analytics.experiment_models import AudienceIn
from avn_analytics.models import Batch, GameCreate

ACTOR = "lead@example.com"
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


@pytest.fixture
def storage(tmp_path):
    return make_storage(tmp_path, read_cache_seconds=0, remote_config=True)


def _game(storage):
    return storage.register_game(
        GameCreate(name="Tests", bundle_id=f"com.avn.{uuid4().hex[:8]}", platform="android")
    )["id"]


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _send(storage, game_id, events):
    for start in range(0, len(events), 400):
        storage.ingest(game_id, Batch.model_validate({"events": events[start : start + 400]}))


def _event(player, name, moment, params=None):
    return {
        "event_id": str(uuid4()),
        "name": name,
        "params": params or {},
        "device_id": player,
        "session_id": f"{player}-{moment:%d}",
        "app_version": "1.0",
        "build": "1",
        "platform": "android",
        "environment": "production",
        "client_ts": _stamp(moment),
    }


def test_behaviour_audiences_and_protected_players_are_worked_out_by_the_worker(storage):
    game_id = _game(storage)
    start = NOW - timedelta(days=3)
    events = []
    for index in range(6):
        player = f"payer-{index}" if index < 2 else f"free-{index}"
        events.append(_event(player, "session_start", start))
        if index < 2:
            events.append(
                _event(
                    player,
                    "IAP_ANALYSIS",
                    start + timedelta(minutes=1),
                    {"STATE": "Purchased", "PRICE": 1.99},
                )
            )
    _send(storage, game_id, events)
    payers = audiences.save(
        storage, game_id, AudienceIn(name="Payers", rules={"payer": True}), ACTOR, manages=True
    )
    preview = audiences.preview(
        storage, game_id, AudienceIn(name="x", rules={"payer": False}).rules, now=NOW
    )
    assert preview["players_30d"] == 4 and preview["payers"] == 0
    assert audiences.refresh_step(storage, game_id, NOW, force=True)
    assert audiences.protected_summary(storage, game_id)["players"] == 2
    assert audiences.list_audiences(storage, game_id)[0]["members"] == 2
    snapshot = {
        "audiences": audiences.static_rules(storage, game_id, {payers["id"]}),
        "settings": remote_config.settings(storage, game_id),
        "experiments": [{"id": "test"}],
    }
    assert audiences.memberships(storage, game_id, snapshot, "payer-0") == {
        payers["id"],
        remote_config.PROTECTED,
    }
    assert not audiences.memberships(storage, game_id, snapshot, "free-2")
    with pytest.raises(HTTPException, match="Another audience"):
        audiences.save(storage, game_id, AudienceIn(name="payers", rules={}), ACTOR, manages=True)
