"""The game's history: release notes from the editor, builds seen, config versions and notes."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_backend import AUTH, TOKEN, event, register, send

from avn_analytics import features, releases, remote_config
from avn_analytics.api import create_app
from avn_analytics.config import Settings


@pytest.fixture
def apps(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_config, "SNAPSHOT_CHECK_SECONDS", 0)
    monkeypatch.setattr(features, "CACHE_SECONDS", 0)
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN)
    with TestClient(create_app(settings, admin=True)) as admin:
        with TestClient(create_app(settings)) as ingest:
            yield admin, ingest


def plugin(admin):
    response = admin.post("/v1/connect/token", headers=AUTH)
    assert response.status_code == 201, response.text
    return {"X-AVN-Provision-Token": response.json()["token"]}


def release(ingest, headers, **fields):
    body = {
        "platform": "android",
        "bundle_id": "com.avn.test",
        "app_version": "1.1",
        "build": "2",
        **fields,
    }
    return ingest.post("/v1/releases", headers=headers, json=body)


def play(ingest, game, version, build, players, **extra):
    now = datetime.now(UTC).isoformat()
    events = [
        {
            "event_id": str(uuid4()),
            "name": "session_start",
            "params": {},
            "device_id": f"{version}-{index}",
            "session_id": f"{version}-{index}",
            "app_version": version,
            "build": build,
            "platform": "android",
            "client_ts": now,
            **extra,
        }
        for index in range(players)
    ]
    sent = ingest.post(
        "/v1/events", headers={"X-API-Key": game["key"]["api_key"]}, json={"events": events}
    )
    assert sent.status_code == 200, sent.text


def history(admin, game):
    response = admin.get(f"/v1/games/{game['id']}/history", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_release_notes_need_the_connect_token_and_a_connected_game(apps):
    admin, ingest = apps
    register(admin)
    headers = plugin(admin)
    assert release(ingest, {"X-AVN-Provision-Token": "nope"}).status_code == 401
    assert release(ingest, {}).status_code == 401
    assert release(ingest, headers, bundle_id="com.avn.unknown").status_code == 404
    assert release(ingest, headers, platform="ios").status_code == 404
    first = release(ingest, headers, notes="Fewer ads", changes=["feat: a", "  ", "b" * 900])
    assert first.status_code == 200, first.text
    assert first.json()["updated"] is False
    again = release(ingest, headers, bundle_id="COM.AVN.TEST", notes="x" * 5000)
    assert again.json() == {**first.json(), "updated": True}
    assert release(ingest, headers, app_version="").status_code == 400


def test_the_timeline_joins_builds_release_notes_config_and_notes(apps):
    admin, ingest = apps
    game = register(admin)
    headers = plugin(admin)
    play(ingest, game, "1.0", "1", 4)
    play(ingest, game, "1.1", "2", 5)
    play(ingest, game, "9.9", "9", 1)  # one device: a test build
    play(ingest, game, "2.0", "3", 6, environment="development")
    release(ingest, headers, notes="Fewer ads", changes=["feat: longer ad gap"])
    release(ingest, headers, app_version="1.2", build="3", notes="Not out yet")

    switch = f"/v1/games/{game['id']}/features/remote_config"
    admin.put(switch, headers=AUTH, json={"enabled": True})
    base = f"/v1/games/{game['id']}/remote-config"
    spec = {"key": "gap", "type": "int", "default": 60, "description": "Ad gap"}
    admin.put(f"{base}/variables/gap", headers=AUTH, json=spec)
    admin.post(f"{base}/publish", headers=AUTH, json={"note": "first"})
    admin.put(f"{base}/variables/gap", headers=AUTH, json={**spec, "default": 90})
    admin.post(f"{base}/publish", headers=AUTH, json={"note": "players left on ads"})
    admin.put(f"{base}/settings", headers=AUTH, json={"refresh_seconds": 120})  # not history

    notes = f"/v1/games/{game['id']}/history/notes"
    added = admin.post(
        notes,
        headers=AUTH,
        json={"at": datetime.now(UTC).isoformat(), "kind": "ads", "title": "New ad network"},
    )
    assert added.status_code == 201, added.text

    found = history(admin, game)
    assert found["small_builds_left_out"] == 1
    builds = {e["app_version"]: e for e in found["entries"] if e["type"] == "build"}
    assert sorted(builds) == ["1.0", "1.1", "1.2"]
    assert builds["1.0"]["notes"] is None and builds["1.0"]["players"] == 4
    assert builds["1.1"]["notes"] == "Fewer ads"
    assert builds["1.1"]["changes"] == ["feat: longer ad gap"]
    assert builds["1.2"]["players"] == 0
    config = [e for e in found["entries"] if e["type"] == "config"]
    assert [(e["version"], e["note"]) for e in config] == [
        (2, "players left on ads"),
        (1, "first"),
    ]
    change = config[0]["changes"][0]
    assert (change["key"], change["before"], change["after"]) == ("gap", 60, 90)
    assert [e["on"] for e in found["entries"] if e["type"] == "feature"] == [True]
    assert [e["title"] for e in found["entries"] if e["type"] == "note"] == ["New ad network"]
    moments = [datetime.fromisoformat(e["at"]) for e in found["entries"]]
    assert moments == sorted(moments, reverse=True)

    state = admin.app.state
    changed = releases.between(state.clickhouse, state.storage, game["id"], "1.0", "1.1")
    assert changed["release_notes"][0]["notes"] == "Fewer ads"
    assert {e["type"] for e in changed["also_changed"]} == {"config", "note"}
    assert "may not come from the build alone" in changed["caution"]
    assert releases.between(state.clickhouse, state.storage, game["id"], "1.0", "7") is None

    old = releases.timeline(
        state.clickhouse,
        state.storage,
        game["id"],
        end=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
    )
    assert old["entries"] == []

    assert admin.delete(f"{notes}/{added.json()['id']}", headers=AUTH).status_code == 204
    assert admin.delete(f"{notes}/{added.json()['id']}", headers=AUTH).status_code == 404
    assert not [e for e in history(admin, game)["entries"] if e["type"] == "note"]


def test_timeline_compares_only_seen_builds_in_receipt_order(apps):
    admin, ingest = apps
    game = register(admin)
    headers = plugin(admin)
    play(ingest, game, "9.0", "1", 40)
    stopped = [f"stopped_{n:02}" for n in range(32)]
    sent = [
        event(name=name, app_version="9.0", build="1", device_id=device)
        for name in stopped + ["returns"]
        for device in ("9.0-0", "9.0-1")
    ]
    sent += [event(name="too_rare", app_version="9.0", build="1", device_id="9.0-0")]
    assert send(ingest, game, sent).is_success
    assert release(ingest, headers, app_version="preview", build="0").is_success
    play(ingest, game, "tiny", "1", 2, name="added_00")
    play(ingest, game, "development", "1", 25, name="added_01", environment="Development")
    play(ingest, game, "1.0", "2", 20)
    added = [f"added_{n:02}" for n in range(32)]
    sent = [event(name=name, app_version="1.0", build="2", device_id="1.0-0") for name in added]
    assert send(ingest, game, sent).is_success
    play(ingest, game, "1.0", "3", 19)
    play(ingest, game, "1.0", "3", 3, name="returns")
    play(ingest, game, "9.0", "1", 1)  # An older build can still be active.

    found = history(admin, game)
    assert found["small_builds_left_out"] == 1
    builds = {
        (entry["app_version"], entry["build"]): entry
        for entry in found["entries"]
        if entry["type"] == "build"
    }
    assert set(builds) == {("9.0", "1"), ("1.0", "2"), ("1.0", "3"), ("preview", "0")}
    assert builds["1.0", "2"]["events_added"] == added[:30]
    assert builds["1.0", "2"]["events_stopped"] == stopped[:30]
    for key in (("9.0", "1"), ("preview", "0"), ("1.0", "3")):
        assert {"events_added", "events_stopped"}.isdisjoint(builds[key])


def test_dictionary_history_groups_distinct_names_and_keeps_latest_utc_time(apps):
    admin, ingest = apps
    game = register(admin)
    other = register(admin, "com.avn.other")
    play(ingest, game, "1.0", "1", 5)
    play(ingest, game, "1.1", "2", 5)
    state = admin.app.state
    today = datetime.now(UTC)
    last = today.replace(hour=23, minute=59, second=50, microsecond=0)
    day = last - timedelta(hours=4)
    fields = []

    def audit(at, action, detail, *, actor="editor@example.test", gid=game["id"]):
        fields.append(
            {
                "id": len(fields) + 1,
                "at": at.isoformat(),
                "actor": actor,
                "action": f"dictionary.{action}",
                "game_id": gid,
                "detail": detail,
            }
        )

    names = [f"EVENT_{n:02}" for n in range(23)]
    for name in reversed(names):
        audit(day, "set", name)
    audit(last, "set", names[0])
    audit(last - timedelta(days=1), "set", "YESTERDAY")
    audit(day, "set", "DIFFERENT_ACTOR", actor="lead@example.test")
    audit(day, "set", "OTHER_GAME", gid=other["id"])
    audit(day, "delete", "REMOVED")
    audit(day, "confirm", "CONFIRMED")
    audit(day, "mapping", "MAPPED")
    audit(day, "import", "23 events")
    audit(last - timedelta(seconds=1), "import", "another batch")
    audit(day, "import_undo", str(uuid4()))
    audit(today + timedelta(microseconds=1), "confirm", "IN_COMPARISON")
    state.storage.records.write("audit_log", fields)

    found = [entry for entry in history(admin, game)["entries"] if entry["type"] == "dictionary"]
    assert found[0] == {
        "type": "dictionary",
        "at": last.isoformat(timespec="microseconds"),
        "actor": "editor@example.test",
        "action": "edited",
        "names": names[:20],
        "more": 3,
    }
    assert sorted((entry["action"], entry["names"], entry["more"]) for entry in found[1:]) == [
        ("confirmed", ["CONFIRMED", "IN_COMPARISON"], 0),
        ("edited", ["DIFFERENT_ACTOR"], 0),
        ("edited", ["YESTERDAY"], 0),
        ("import_undone", [], 0),
        ("imported", [], 0),
        ("mapped", ["MAPPED"], 0),
        ("removed", ["REMOVED"], 0),
    ]
    changed = releases.between(state.clickhouse, state.storage, game["id"], "1.0", "1.1")
    assert changed["also_changed"] == []
