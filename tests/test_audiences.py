"""Audience previews and generations on ClickHouse."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from stores import make_storage

from avn_analytics import audiences, remote_config
from avn_analytics.experiment_models import AudienceIn, AudienceRules, EventCondition
from avn_analytics.models import Batch, GameCreate

ACTOR = "Test lead"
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
        storage,
        game_id,
        AudienceIn(name="Payers", description="Players who paid", rules={"payer": True}),
        ACTOR,
        manages=True,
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
        remote_config.BUYERS,
    }
    # This game already has an audience of buyers, so it gets no ready-made one beside it.
    assert [row["name"] for row in audiences.list_audiences(storage, game_id)] == ["Payers"]
    assert not audiences.memberships(storage, game_id, snapshot, "free-2")
    with pytest.raises(HTTPException, match="Another audience"):
        audiences.save(
            storage,
            game_id,
            AudienceIn(name="payers", description="Duplicate name", rules={}),
            ACTOR,
            manages=True,
        )


def test_every_game_gets_one_audience_of_players_who_buy(storage):
    game_id = _game(storage)
    bought = {"STATE": "Purchased", "PRICE": 1.99}
    _send(
        storage,
        game_id,
        [
            _event("buyer", "IAP_ANALYSIS", NOW - timedelta(days=2), bought),
            _event("free", "session_start", NOW - timedelta(days=2)),
        ],
    )
    audiences.refresh_step(storage, game_id, NOW, force=True)
    (buyers,) = audiences.list_audiences(storage, game_id)
    assert buyers["name"] == "Players who buy" and buyers["rules"] == {"payer": True}
    assert buyers["members"] == 1 and not buyers["protected"] and buyers["description"]
    audiences.refresh_step(storage, game_id, NOW, force=True)
    assert len(audiences.list_audiences(storage, game_id)) == 1
    # Deleted is deleted: the background pass doesn't bring it back.
    audiences.delete(storage, game_id, buyers["id"], ACTOR)
    audiences.refresh_step(storage, game_id, NOW, force=True)
    assert audiences.list_audiences(storage, game_id) == []


def test_custom_event_conditions_count_windows_and_parameter_operators_match_preview(storage):
    game_id = _game(storage)
    events = []
    for player, count, base_day in (("often", 3, 1), ("once", 1, 1), ("old", 2, 8)):
        for index in range(count):
            events.append(
                _event(
                    player,
                    "ShopPurchase",
                    NOW - timedelta(days=base_day, minutes=index),
                    {"SKU": "sku-A" if index < count - 1 else "sku-B", "AMOUNT": index + 4},
                )
            )
    events.append(_event("unrelated", "session_start", NOW - timedelta(days=1)))
    _send(storage, game_id, events)

    cases = [
        ({"event": "ShopPurchase", "min_count": 2, "days": 3}, 1),
        ({"event": "ShopPurchase", "min_count": 2, "days": 3, "missing": True}, 3),
        ({"event": "ShopPurchase", "param": "AMOUNT", "op": "gt", "value": "4", "min_count": 2}, 1),
        (
            {"event": "ShopPurchase", "param": "AMOUNT", "op": "gte", "value": "5", "min_count": 2},
            1,
        ),
        ({"event": "ShopPurchase", "param": "AMOUNT", "op": "lt", "value": "6"}, 3),
        ({"event": "ShopPurchase", "param": "AMOUNT", "op": "lte", "value": "4"}, 3),
        ({"event": "ShopPurchase", "param": "SKU", "values": ["sku-A"]}, 2),
        ({"event": "ShopPurchase", "param": "SKU", "values": ["sku-A"], "min_count": 2}, 1),
        ({"event": "ShopPurchase", "param": "SKU", "op": "neq", "values": ["sku-A"]}, 3),
        ({"event": "ShopPurchase", "param": "SKU", "op": "contains", "value": "sku-"}, 3),
    ]
    for condition, expected in cases:
        rules = AudienceRules.model_validate({"events": [condition]})
        preview = audiences.preview(storage, game_id, rules, now=NOW)
        assert preview["players_30d"] == expected, condition

    rules = AudienceRules.model_validate({"events": [cases[0][0]]})
    saved = audiences.save(
        storage,
        game_id,
        AudienceIn(name="Frequent shop buyers", description="Shop regulars", rules=rules),
        ACTOR,
        manages=True,
    )
    assert audiences.refresh_step(storage, game_id, NOW, force=True)
    member = next(
        item for item in audiences.list_audiences(storage, game_id) if item["id"] == saved["id"]
    )
    assert member["members"] == audiences.preview(storage, game_id, rules, now=NOW)["players_30d"]


def test_custom_event_condition_defaults_and_validation():
    old = EventCondition.model_validate({"event": "ShopPurchase"})
    assert old.min_count == 1 and old.days == 30 and old.op == "eq"
    assert (
        AudienceRules.model_validate({"events": [{"event": "ShopPurchase"}]}).events[0].days == 30
    )
    with pytest.raises(ValueError, match="less than or equal to 30"):
        EventCondition.model_validate({"event": "ShopPurchase", "days": 31})
    with pytest.raises(ValueError, match="need a number"):
        EventCondition.model_validate(
            {"event": "ShopPurchase", "param": "AMOUNT", "op": "gt", "value": "high"}
        )
