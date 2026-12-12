"""The game's history: release notes from the editor, builds seen, config versions and notes."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_backend import AUTH, TOKEN, register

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
    spec = {"key": "gap", "type": "int", "default": 60}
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
