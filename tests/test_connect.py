"""Connect to AVN Analytics: the provisioning token, find-or-create by bundle ID, pending games,
approve / deny / edit, the push notification and its signed links, and the SDK versions."""

import base64
import struct
import time
import zlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from avn_analytics import connect as connect_module
from avn_analytics.api import create_app
from avn_analytics.ch import game_records
from avn_analytics.config import Settings

TOKEN = "test-admin-token-" + "x" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TEAM_DOMAIN = "example.cloudflareaccess.com"
AUDIENCE = "test-audience-tag"
BOSS = "boss@example.com"
PUBLIC = "https://ingest.example.test"
ADMIN_SITE = "https://admin.example.test"
NTFY = "https://ntfy.example.test/avn-requests"


def png(width=64, height=64, damage=False):
    def chunk(kind, data):
        body = kind + data
        crc = zlib.crc32(body) ^ (1 if damage else 0)
        return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height)))
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def b64(data):
    return base64.b64encode(data).decode()


def body(**changes):
    return {
        "requested_by": {"name": "Dana Dev", "email": "dana@example.com", "machine": "DANA-PC"},
        "product_name": "Puzzle Panda",
        "company_name": "Panda Games",
        "android_bundle_id": "com.panda.puzzle",
        "ios_bundle_id": "com.panda.puzzle",
        "app_version": "1.2.0",
        "unity_version": "6000.0.1f1",
        "plugin_version": "0.4.0",
        "sdk_version": "2.1.0",
        **changes,
    }


def event(**overrides):
    return {
        "event_id": str(uuid4()),
        "name": "level_complete",
        "params": {"level": 1},
        "device_id": "install-1",
        "session_id": "s1",
        "app_version": "1.2.0",
        "build": "1",
        "platform": "android",
        "client_ts": "2026-10-04T09:00:00Z",
        **overrides,
    }


class Stack:
    def __init__(self, admin, ingest, settings, as_user, pushes):
        self.admin, self.ingest, self.settings = admin, ingest, settings
        self.as_user, self.pushes = as_user, pushes
        self.connect = ingest.app.state.connect
        self.storage = admin.app.state.storage

    def new_token(self):
        response = self.admin.post("/v1/connect/token", headers=AUTH)
        assert response.status_code == 201, response.text
        return response.json()["token"]

    def call(self, token, payload=None, **headers):
        return self.ingest.post(
            "/v1/connect",
            json=payload if payload is not None else body(),
            headers={"X-AVN-Provision-Token": token, **headers},
        )

    def requests(self):
        response = self.admin.get("/v1/connect", headers=AUTH)
        assert response.status_code == 200, response.text
        return response.json()["requests"]

    def send(self, key, events):
        return self.ingest.post("/v1/events", headers={"X-API-Key": key}, json={"events": events})

    def events_in(self, game_id):
        rows = self.storage.records.query(
            "SELECT count() AS n FROM events WHERE game_id = %s", [game_id]
        )
        return rows[0]["n"]

    def games(self):
        return self.admin.get("/v1/games", headers=AUTH).json()

    def audit(self):
        return self.admin.get("/v1/audit", headers=AUTH).json()


def keys_of(stack, game_id):
    return stack.storage.records.rows("api_keys", game_id=game_id)


def make_stack(tmp_path, monkeypatch, ingest_peer="198.51.100.7", **options):
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ntfy_token = tmp_path / "ntfy-token"
    ntfy_token.write_text("tk_secret\n")
    fields = {
        "data_dir": tmp_path,
        "admin_token": TOKEN,
        "access_team_domain": TEAM_DOMAIN,
        "access_audience": AUDIENCE,
        "admin_email": BOSS,
        "public_ingest_url": PUBLIC,
        "connect_ntfy_url": NTFY,
        "connect_ntfy_token_file": str(ntfy_token),
        "connect_admin_url": ADMIN_SITE,
        **options,
    }
    settings = Settings(**fields)
    pushes = []
    monkeypatch.setattr(
        connect_module,
        "post_json",
        lambda url, payload, token="": pushes.append((url, payload, token)) or 200,
    )

    def as_user(email):
        import jwt

        now = int(time.time())
        claims = {
            "email": email,
            "aud": [AUDIENCE],
            "iss": f"https://{TEAM_DOMAIN}",
            "iat": now,
            "exp": now + 3600,
        }
        token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "k1"})
        return {"Cf-Access-Jwt-Assertion": token, "Cf-Ray": "abc-LHR"}

    admin_app = create_app(settings, admin=True, access_keys={"k1": private.public_key()})
    with TestClient(admin_app, client=("203.0.113.9", 5000)) as admin:
        with TestClient(create_app(settings), client=(ingest_peer, 6000)) as ingest:
            yield Stack(admin, ingest, settings, as_user, pushes)


@pytest.fixture
def stack(tmp_path, monkeypatch):
    yield from make_stack(tmp_path, monkeypatch)


# ---- the token


def test_token_auth(stack):
    assert stack.call("avnp_nope").status_code == 401  # no token made yet
    token = stack.new_token()
    assert token.startswith("avnp_")
    assert stack.ingest.post("/v1/connect", json=body()).status_code == 401  # header missing
    assert stack.call("").status_code == 401
    assert stack.call(token[:-1] + "x").status_code == 401  # wrong
    assert stack.call(token).status_code == 200
    # Rotated: the old text stops working, the new one works.
    fresh = stack.new_token()
    assert fresh != token
    assert stack.call(token).status_code == 401
    assert stack.call(fresh).status_code == 200
    # Revoked: nothing works.
    assert stack.admin.delete("/v1/connect/token", headers=AUTH).status_code == 200
    assert stack.call(fresh).status_code == 401
    assert stack.admin.delete("/v1/connect/token", headers=AUTH).status_code == 404
    names = [item["action"] for item in stack.audit()]
    assert {"connect.token_create", "connect.token_rotate", "connect.token_revoke"} <= set(names)


def test_provision_path_is_the_same_call(stack):
    # /v1/provision is /v1/connect under a path the admin website never uses.
    token = stack.new_token()
    assert stack.ingest.post("/v1/provision", json=body()).status_code == 401
    first = stack.ingest.post(
        "/v1/provision", json=body(), headers={"X-AVN-Provision-Token": token}
    )
    assert first.status_code == 200
    again = stack.call(token).json()
    for platform in ("android", "ios"):
        mine, theirs = first.json()["platforms"][platform], again["platforms"][platform]
        assert first.json()["platforms"][platform]["created"] is True
        assert theirs["created"] is False
        assert (mine["game_id"], mine["api_key"]) == (theirs["game_id"], theirs["api_key"])
    assert stack.admin.post("/v1/provision", json=body()).status_code in (401, 404, 405)


def test_token_text_is_never_in_status_reads(stack):
    token = stack.new_token()
    shown = stack.admin.get("/v1/connect", headers=AUTH).json()
    assert shown["token"]["active"] and shown["token"]["prefix"] == token[:9]
    assert shown["token"]["has_text"] is True
    assert token not in stack.admin.get("/v1/connect", headers=AUTH).text
    assert token not in stack.admin.get("/v1/audit", headers=AUTH).text
    assert shown["endpoint"] == f"{PUBLIC}/v1/provision"
    rows = stack.storage.records.rows("connect_tokens")
    assert len(rows) == 1 and len(rows[0]["token_hash"]) == 64  # the hash still checks requests
    assert stack.call(token).status_code == 200


def test_admin_reads_the_token_text_again(stack):
    token = stack.new_token()
    for _ in range(2):
        response = stack.admin.get("/v1/connect/token", headers=AUTH)
        assert response.status_code == 200 and response.json() == {"token": token}
        assert response.headers["cache-control"] == "no-store"
    reveals = [item for item in stack.audit() if item["action"] == "connect.token_reveal"]
    assert len(reveals) == 2 and token not in repr(reveals)


def test_token_text_is_for_global_admins_only(stack):
    stack.new_token()
    workspace = stack.admin.get("/v1/workspaces", headers=AUTH).json()[0]["id"]
    stack.admin.post(
        "/v1/team",
        headers=AUTH,
        json={"email": "lead@example.com", "role": "lead", "workspace_id": workspace},
    )
    lead = stack.as_user("lead@example.com")
    assert stack.admin.get("/v1/connect/token", headers=lead).status_code == 403
    assert stack.admin.get("/v1/connect/token").status_code == 401
    assert stack.admin.get("/v1/connect/token", headers=stack.as_user(BOSS)).status_code == 200
    # The public ingest app has no such route.
    assert stack.ingest.get("/v1/connect/token", headers=AUTH).status_code in (401, 404, 405)
    assert stack.ingest.get("/v1/connect/token").status_code in (401, 404, 405)
    assert not [item for item in stack.audit() if item["actor"] == "lead@example.com"]


def test_replacing_or_revoking_removes_the_old_text(stack):
    first = stack.new_token()
    second = stack.new_token()
    assert first != second
    assert stack.admin.get("/v1/connect/token", headers=AUTH).json() == {"token": second}
    everything = repr(stack.storage.records.query("SELECT * FROM connect_tokens"))
    assert first not in everything and second in everything
    assert stack.admin.delete("/v1/connect/token", headers=AUTH).status_code == 200
    assert second not in repr(stack.storage.records.query("SELECT * FROM connect_tokens"))
    assert stack.admin.get("/v1/connect/token", headers=AUTH).status_code == 404


def test_a_hash_only_token_reports_no_text(stack):
    token = stack.new_token()
    row = stack.storage.records.rows("connect_tokens")[0]
    stack.storage.records.write("connect_tokens", [{**row, "token": None}])  # made before the text
    assert stack.admin.get("/v1/connect", headers=AUTH).json()["token"]["has_text"] is False
    assert stack.admin.get("/v1/connect/token", headers=AUTH).json() == {"token": None}
    assert stack.call(token).status_code == 200  # still works


def test_token_only_connects(stack):
    token = stack.new_token()
    for path in ("/v1/games", "/v1/overview", "/v1/connect"):
        assert (
            stack.admin.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 401
        )
    assert stack.ingest.post("/v1/events", headers={"X-API-Key": token}, json={}).status_code == 401


def test_only_global_admins_see_requests(stack):
    token = stack.new_token()
    stack.call(token)
    lead = stack.as_user("lead@example.com")
    workspace = stack.admin.get("/v1/workspaces", headers=AUTH).json()[0]["id"]
    add = stack.admin.post(
        "/v1/team",
        headers=AUTH,
        json={"email": "lead@example.com", "role": "lead", "workspace_id": workspace},
    )
    assert add.status_code == 201, add.text
    request_id = stack.requests()[0]["id"]
    for method, path in (
        ("get", "/v1/connect"),
        ("post", "/v1/connect/token"),
        ("delete", "/v1/connect/token"),
        ("post", f"/v1/connect/requests/{request_id}/approve"),
        ("post", f"/v1/connect/requests/{request_id}/deny"),
        ("patch", f"/v1/connect/requests/{request_id}"),
        ("put", f"/v1/connect/requests/{request_id}/icon"),
        ("get", f"/v1/connect/requests/{request_id}/icon"),
    ):
        response = getattr(stack.admin, method)(path, headers=lead)
        assert response.status_code == 403, (method, path, response.status_code)
    assert "pending_requests" not in stack.admin.get("/v1/me", headers=lead).json()
    mine = stack.admin.get("/v1/me", headers=stack.as_user(BOSS)).json()
    assert mine["pending_requests"] == 1
    assert stack.admin.get("/v1/connect", headers=stack.as_user(BOSS)).status_code == 200
    # The pending games are on nobody's list, the lead's included.
    assert stack.admin.get("/v1/games", headers=lead).json() == []


# ---- find or create


def test_creates_pending_games_with_keys(stack):
    token = stack.new_token()
    response = stack.call(token)
    assert response.status_code == 200, response.text
    answer = response.json()
    assert set(answer["platforms"]) == {"android", "ios"}
    assert answer["ingest_url"] == f"{PUBLIC}/v1/events"
    assert answer["api_key_header"] == "X-API-Key"
    android, ios = answer["platforms"]["android"], answer["platforms"]["ios"]
    for item, bundle in ((android, "com.panda.puzzle"), (ios, "com.panda.puzzle")):
        assert item["status"] == "pending" and item["created"] is True
        assert item["bundle_id"] == bundle and item["name"] == "Puzzle Panda"
        assert item["api_key"].startswith("avn_") and len(item["api_key"]) == 4 + 43
        assert item["request_id"] == answer["request_id"]
    assert android["game_id"] != ios["game_id"] and android["api_key"] != ios["api_key"]
    (request,) = stack.requests()
    assert request["status"] == "pending" and request["name"] == "Puzzle Panda"
    assert {item["platform"] for item in request["platforms"]} == {"android", "ios"}
    assert request["requester"] == {
        "name": "Dana Dev",
        "email": "dana@example.com",
        "machine": "DANA-PC",
        "from": "198.51.100.7",
    }
    assert request["versions"] == {
        "app": "1.2.0",
        "unity": "6000.0.1f1",
        "plugin": "0.4.0",
        "sdk": "2.1.0",
    }
    assert stack.games() == []  # nobody's list until approved
    assert stack.admin.get(f"/v1/games/{android['game_id']}", headers=AUTH).status_code == 404


def test_second_call_finds_the_same_games_and_keys(stack):
    token = stack.new_token()
    first = stack.call(token).json()
    second = stack.call(token, body(requested_by={"name": "Someone Else"})).json()
    for platform in ("android", "ios"):
        assert second["platforms"][platform]["game_id"] == first["platforms"][platform]["game_id"]
        assert second["platforms"][platform]["api_key"] == first["platforms"][platform]["api_key"]
        assert second["platforms"][platform]["created"] is False
        assert second["platforms"][platform]["status"] == "pending"
    assert second["request_id"] is None
    assert len(stack.requests()) == 1  # no second request for games that already wait
    keys = keys_of(stack, first["platforms"]["android"]["game_id"])
    assert len(keys) == 1 and keys[0]["api_key"] == first["platforms"]["android"]["api_key"]


def test_one_platform_only(stack):
    token = stack.new_token()
    answer = stack.call(token, body(ios_bundle_id=None)).json()
    assert set(answer["platforms"]) == {"android"}
    (request,) = stack.requests()
    assert [item["platform"] for item in request["platforms"]] == ["android"]
    # The other store later is its own request.
    later = stack.call(token, body(android_bundle_id=None)).json()
    assert set(later["platforms"]) == {"ios"} and later["request_id"]
    assert len(stack.requests()) == 2


def test_per_platform_product_names(stack):
    token = stack.new_token()
    stack.call(token, body(product_names={"ios": "Puzzle Panda HD"}))
    names = {item["platform"]: item["name"] for item in stack.requests()[0]["platforms"]}
    assert names == {"android": "Puzzle Panda", "ios": "Puzzle Panda HD"}


def test_new_games_go_to_the_configured_workspace(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_workspace="Studio B"):
        made = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Studio B"}).json()
        stack.call(stack.new_token())
        assert stack.requests()[0]["workspace_id"] == made["id"]
        assert stack.requests()[0]["workspace"] == "Studio B"


def test_default_workspace_is_the_first(stack):
    stack.call(stack.new_token())
    first = stack.admin.get("/v1/workspaces", headers=AUTH).json()[0]
    assert stack.requests()[0]["workspace_id"] == first["id"]


# ---- validation


@pytest.mark.parametrize(
    "changes",
    [
        {"android_bundle_id": None, "ios_bundle_id": None},
        {"android_bundle_id": "1com.panda"},  # Android segments start with a letter
        {"android_bundle_id": "com.panda-games.puzzle"},  # no hyphens on Android
        {"android_bundle_id": "single"},
        {"ios_bundle_id": "com.panda_games.puzzle"},  # no underscores on iOS
        {"ios_bundle_id": "-com.panda"},
        {"ios_bundle_id": "com..panda"},
        {"product_name": ""},
        {"requested_by": {"email": "dana@example.com"}},
        {"requested_by": {"name": "Dana", "email": "not an email"}},
    ],
)
def test_validation_errors(stack, changes):
    token = stack.new_token()
    response = stack.call(token, body(**changes))
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Invalid request"
    assert stack.requests() == []


def test_valid_store_bundle_ids_and_unknown_fields(stack):
    token = stack.new_token()
    answer = stack.call(
        token,
        body(
            android_bundle_id="com.Panda_Games.puzzle2",
            ios_bundle_id="com.panda-games.Puzzle2",
            something_new={"from": "a newer plugin"},
        ),
    )
    assert answer.status_code == 200, answer.text


# ---- pending games work


def test_pending_keys_take_events(stack):
    token = stack.new_token()
    item = stack.call(token).json()["platforms"]["android"]
    accepted = stack.send(item["api_key"], [event(), event()])
    assert accepted.status_code == 200 and accepted.json()["accepted"] == 2
    assert stack.events_in(item["game_id"]) == 2


# ---- decisions


def test_approve_makes_a_normal_game(stack):
    token = stack.new_token()
    answer = stack.call(token).json()
    request_id = answer["request_id"]
    key = answer["platforms"]["android"]["api_key"]
    stack.send(key, [event()])
    done = stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH)
    assert done.status_code == 200, done.text
    view = done.json()
    assert view["status"] == "approved" and view["decided_via"] == "website"
    assert {item["approval"] for item in view["platforms"]} == {"approved"}
    names = sorted((game["platform"], game["name"]) for game in stack.games())
    assert names == [("android", "Puzzle Panda"), ("ios", "Puzzle Panda")]
    game_id = answer["platforms"]["android"]["game_id"]
    assert stack.admin.get(f"/v1/games/{game_id}", headers=AUTH).status_code == 200
    assert stack.events_in(game_id) == 1  # what came in while waiting is there
    assert stack.send(key, [event()]).status_code == 200  # the same key keeps working
    assert stack.call(token).json()["platforms"]["android"]["status"] == "approved"
    # Approving twice is refused, not repeated.
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH).status_code
        == 409
    )
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/deny", headers=AUTH).status_code == 409
    )
    assert any(item["action"] == "connect.approve" for item in stack.audit())


def test_approve_into_another_workspace(stack):
    token = stack.new_token()
    request_id = stack.call(token).json()["request_id"]
    other = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Elsewhere"}).json()
    done = stack.admin.post(
        f"/v1/connect/requests/{request_id}/approve",
        headers=AUTH,
        json={"workspace_id": other["id"]},
    )
    assert done.status_code == 200 and done.json()["workspace"] == "Elsewhere"
    listed = stack.admin.get("/v1/games", headers=AUTH, params={"workspace": other["id"]}).json()
    assert len(listed) == 2
    missing = stack.admin.post(f"/v1/connect/requests/{uuid4()}/approve", headers=AUTH, json={})
    assert missing.status_code == 404


def test_approve_refuses_a_name_the_workspace_already_has(stack):
    token = stack.new_token()
    stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "puzzle panda", "bundle_id": "com.other.panda", "platform": "android"},
    )
    request_id = stack.call(token).json()["request_id"]
    clash = stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH)
    assert clash.status_code == 409 and "Edit this request" in clash.json()["detail"]
    assert stack.requests()[0]["status"] == "pending"
    edited = stack.admin.patch(
        f"/v1/connect/requests/{request_id}", headers=AUTH, json={"name": "Puzzle Panda 2"}
    )
    assert edited.status_code == 200
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH).status_code
        == 200
    )


def test_deny_switches_keys_off_and_keeps_events(stack):
    token = stack.new_token()
    answer = stack.call(token).json()
    request_id = answer["request_id"]
    key = answer["platforms"]["android"]["api_key"]
    game_id = answer["platforms"]["android"]["game_id"]
    stack.send(key, [event(), event()])
    denied = stack.admin.post(f"/v1/connect/requests/{request_id}/deny", headers=AUTH)
    assert denied.status_code == 200 and denied.json()["status"] == "denied"
    # The normal bad-key answer, so the SDK holds its events.
    rejected = stack.send(key, [event()])
    assert rejected.status_code == 401 and rejected.json()["detail"] == "Invalid API key"
    assert stack.events_in(game_id) == 2  # nothing was deleted
    assert stack.games() == []
    assert stack.admin.get(f"/v1/games/{game_id}", headers=AUTH).status_code == 404
    assert all(key["revoked_at"] for key in keys_of(stack, game_id))
    # Connecting again says so, with no key.
    again = stack.call(token)
    assert again.status_code == 403
    both = again.json()["platforms"]
    assert both["android"]["status"] == "denied" and both["android"]["api_key"] is None
    assert both["android"]["message"] and again.json()["detail"]
    # It stays in the list as history; it can't be denied twice.
    (listed,) = stack.requests()
    assert listed["status"] == "denied" and listed["decided_by"] == "token"
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/deny", headers=AUTH).status_code == 409
    )
    # Changing their mind: approving switches the keys back on.
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH).status_code
        == 200
    )
    assert stack.send(key, [event()]).status_code == 200
    assert stack.events_in(game_id) == 3


def test_mixed_platform_answer(stack):
    token = stack.new_token()
    answer = stack.call(token).json()
    # Deny only makes sense for the whole request, so make the iOS game denied by hand.
    stack.storage.game_records.modify_game(answer["platforms"]["ios"]["game_id"], approval="denied")
    mixed = stack.call(token)
    assert mixed.status_code == 200
    assert mixed.json()["platforms"]["ios"]["status"] == "denied"
    assert mixed.json()["platforms"]["ios"]["api_key"] is None
    assert mixed.json()["platforms"]["android"]["api_key"]


def test_changing_a_pending_game_keeps_it_pending(stack):
    """A game record written back from the public readers must not turn into an approved one."""
    token = stack.new_token()
    answer = stack.call(token, body(ios_bundle_id=None)).json()
    game_id = answer["platforms"]["android"]["game_id"]
    records = stack.storage.game_records
    records.modify_game(game_id, name="Renamed")
    assert records.get_game(game_id)["approval"] == "pending"
    assert game_id not in [game["id"] for game in stack.storage.list_games()]
    # Written back whole from what the readers returned, as a workspace move does.
    row = records.get_game(game_id)
    stack.storage.game_records.records.write("games", [{**row, "name": "Again"}])
    assert records.find_game(game_id)["approval"] == "pending"
    assert stack.send(answer["platforms"]["android"]["api_key"], [event()]).status_code == 200


def test_pending_listed_first_and_history_kept(stack):
    token = stack.new_token()
    first = stack.call(
        token, body(product_name="First", android_bundle_id="com.a.first", ios_bundle_id=None)
    ).json()
    stack.admin.post(f"/v1/connect/requests/{first['request_id']}/deny", headers=AUTH)
    second = stack.call(
        token, body(product_name="Second", android_bundle_id="com.a.second", ios_bundle_id=None)
    ).json()
    third = stack.call(
        token, body(product_name="Third", android_bundle_id="com.a.third", ios_bundle_id=None)
    ).json()
    stack.admin.post(f"/v1/connect/requests/{second['request_id']}/approve", headers=AUTH)
    order = [(item["name"], item["status"]) for item in stack.requests()]
    assert order == [("Third", "pending"), ("Second", "approved"), ("First", "denied")]
    assert third["request_id"] == stack.requests()[0]["id"]


def test_pending_request_shows_events_received(stack):
    token = stack.new_token()
    answer = stack.call(token).json()
    stack.send(answer["platforms"]["android"]["api_key"], [event()])
    (request,) = stack.requests()
    counts = {item["platform"]: item["events"] for item in request["platforms"]}
    assert counts == {"android": 1, "ios": 0} and request["events"] == 1


# ---- edit


def test_edit_name_bundle_ids_and_workspace(stack):
    token = stack.new_token()
    request_id = stack.call(token).json()["request_id"]
    other = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Elsewhere"}).json()
    edited = stack.admin.patch(
        f"/v1/connect/requests/{request_id}",
        headers=AUTH,
        json={
            "name": "Panda Puzzle",
            "android_bundle_id": "com.panda.puzzle2",
            "ios_bundle_id": "com.panda.puzzle3",
            "workspace_id": other["id"],
        },
    )
    assert edited.status_code == 200, edited.text
    view = edited.json()
    assert view["name"] == "Panda Puzzle" and view["workspace"] == "Elsewhere"
    assert {item["platform"]: item["bundle_id"] for item in view["platforms"]} == {
        "android": "com.panda.puzzle2",
        "ios": "com.panda.puzzle3",
    }
    # A later connect with the old bundle ID is a different game, as it should be.
    again = stack.call(token).json()
    assert again["request_id"] and again["request_id"] != request_id
    assert any(item["action"] == "connect.edit" for item in stack.audit())


def test_edit_refusals(stack):
    token = stack.new_token()
    stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "Taken", "bundle_id": "com.taken.game", "platform": "android"},
    )
    request_id = stack.call(token, body(ios_bundle_id=None)).json()["request_id"]
    url = f"/v1/connect/requests/{request_id}"
    assert (
        stack.admin.patch(
            url, headers=AUTH, json={"android_bundle_id": "com.taken.game"}
        ).status_code
        == 409
    )
    assert (
        stack.admin.patch(url, headers=AUTH, json={"ios_bundle_id": "com.x.y"}).status_code == 400
    )
    assert (
        stack.admin.patch(url, headers=AUTH, json={"android_bundle_id": "not valid"}).status_code
        == 400
    )
    assert (
        stack.admin.patch(url, headers=AUTH, json={"workspace_id": str(uuid4())}).status_code == 404
    )
    assert stack.admin.patch(url, headers=AUTH, json={"platform": "ios"}).status_code == 400
    stack.admin.post(f"{url}/approve", headers=AUTH)
    assert stack.admin.patch(url, headers=AUTH, json={"name": "Late"}).status_code == 409


def test_edit_icon(stack):
    token = stack.new_token()
    request_id = stack.call(token).json()["request_id"]
    url = f"/v1/connect/requests/{request_id}/icon"
    assert stack.admin.get(url, headers=AUTH).status_code == 404
    image = png()
    saved = stack.admin.put(url, headers=AUTH, content=image)
    assert saved.status_code == 200 and saved.json()["icon_version"]
    got = stack.admin.get(url, headers=AUTH)
    assert got.status_code == 200 and got.content == image
    assert stack.admin.put(url, headers=AUTH, content=b"GIF89a").status_code == 415
    assert stack.admin.put(url, headers=AUTH, content=png(damage=True)).status_code == 415
    assert stack.admin.put(url, headers=AUTH, content=png(8, 8)).status_code == 400
    assert stack.admin.put(url, headers=AUTH, content=image + b"0" * 600_000).status_code in (
        400,
        413,
    )


# ---- the icon in the connect call


def test_icon_is_stored_for_new_games(stack):
    token = stack.new_token()
    answer = stack.call(token, body(icon=b64(png()))).json()
    assert answer["icon"] == "stored"
    for platform in ("android", "ios"):
        game_id = answer["platforms"][platform]["game_id"]
        assert (stack.settings.data_dir / "icons" / f"{game_id}.png").read_bytes() == png()
    assert stack.requests()[0]["icon_version"]


@pytest.mark.parametrize(
    "icon",
    [
        "not base64 !!",
        b64(b"GIF89a not a png"),
        b64(png(damage=True)),
        b64(png()[:-8]),
        b64(png(8, 8)),
        b64(png()) + "AAAA",
        b64(png(1000, 1000) + b"0" * 600_000),
    ],
)
def test_bad_icons_never_block_the_connect(stack, icon):
    token = stack.new_token()
    response = stack.call(token, body(icon=icon))
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["icon"] == "rejected" and answer["icon_error"]
    assert answer["platforms"]["android"]["api_key"]
    assert not list((stack.settings.data_dir / "icons").glob("*.png"))


def test_existing_icon_is_kept(stack):
    token = stack.new_token()
    first = stack.call(token, body(icon=b64(png(32, 32)))).json()
    second = stack.call(token, body(icon=b64(png(64, 64)))).json()
    assert second["icon"] == "kept"
    game_id = first["platforms"]["android"]["game_id"]
    assert (stack.settings.data_dir / "icons" / f"{game_id}.png").read_bytes() == png(32, 32)


# ---- rate limits


def test_rate_limit_per_token(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_rate_per_minute=3):
        token = stack.new_token()
        codes = [stack.call(token).status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429] or codes[-1] == 429
        limited = stack.call(token)
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1


def test_rate_limit_per_address_counts_wrong_tokens(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_ip_rate_per_minute=4):
        token = stack.new_token()
        codes = [stack.call("avnp_guess" + str(index)).status_code for index in range(5)]
        assert codes[:4] == [401, 401, 401, 401] and codes[4] == 429
        # Only wrong tokens count: the right token still works from that address.
        assert stack.call(token).status_code == 200


# ---- the push


def test_push_has_view_and_signed_buttons(stack):
    token = stack.new_token()
    request_id = stack.call(token).json()["request_id"]
    stack.connect.wait_for_pushes()
    ((url, payload, bearer),) = stack.pushes
    assert url == "https://ntfy.example.test/" and bearer == "tk_secret"
    assert payload["topic"] == "avn-requests"
    assert "Puzzle Panda" in payload["message"] and "Dana Dev" in payload["message"]
    assert "com.panda.puzzle" in payload["message"]
    view, approve, deny = payload["actions"]
    assert view == {
        "action": "view",
        "label": "Open",
        "url": f"{ADMIN_SITE}/requests?request={request_id}",
    }
    for item, name in ((approve, "approve"), (deny, "deny")):
        assert item["action"] == "http" and item["method"] == "POST" and item["clear"] is True
        assert item["url"].startswith(f"{PUBLIC}/v1/connect/actions/{request_id}/{name}/")
    assert len(payload["actions"]) == 3  # nothing else can be done from the phone
    assert payload["click"] == view["url"]


def test_one_push_per_request_not_per_call(stack):
    token = stack.new_token()
    stack.call(token)
    stack.call(token)
    stack.connect.wait_for_pushes()
    assert len(stack.pushes) == 1


def test_push_off_without_a_topic(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_ntfy_url=""):
        assert stack.call(stack.new_token()).status_code == 200
        stack.connect.wait_for_pushes()
        assert stack.pushes == []
        assert stack.admin.get("/v1/connect", headers=AUTH).json()["push"]["ntfy"] is False


def test_push_without_public_url_has_no_buttons_to_press(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, public_ingest_url=""):
        stack.call(stack.new_token())
        stack.connect.wait_for_pushes()
        actions = stack.pushes[0][1]["actions"]
        assert [item["action"] for item in actions] == ["view"]


def test_a_failing_push_never_breaks_the_connect(stack, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("ntfy is down")

    monkeypatch.setattr(connect_module, "post_json", broken)
    response = stack.call(stack.new_token())
    stack.connect.wait_for_pushes()
    assert response.status_code == 200 and response.json()["platforms"]["android"]["api_key"]


def test_ntfy_topic_in_a_sub_path(tmp_path, monkeypatch):
    for stack in make_stack(
        tmp_path, monkeypatch, connect_ntfy_url="https://host.example/ntfy/alerts/"
    ):
        stack.call(stack.new_token())
        stack.connect.wait_for_pushes()
        assert stack.pushes[0][0] == "https://host.example/ntfy"
        assert stack.pushes[0][1]["topic"] == "alerts"


# ---- the signed links


def action(stack, request_id, name, **parts):
    link = stack.connect.action_url(request_id, name, now=parts.pop("now", None))
    path = link.removeprefix(PUBLIC)
    pieces = path.split("/")
    for index, value in parts.items():
        pieces[int(index)] = value
    return stack.ingest.post("/".join(pieces))


def test_signed_approve(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    response = action(stack, request_id, "approve")
    assert response.status_code == 200, response.text
    assert response.json() == {"result": "done", "status": "approved", "request_id": request_id}
    (view,) = stack.requests()
    assert view["status"] == "approved" and view["decided_via"] == "ntfy"
    assert len(stack.games()) == 2
    entry = next(item for item in stack.audit() if item["action"] == "connect.approve")
    assert entry["actor"] == "ntfy" and "via ntfy" in entry["detail"]


def test_signed_deny(stack):
    answer = stack.call(stack.new_token()).json()
    assert action(stack, answer["request_id"], "deny").json()["status"] == "denied"
    key = answer["platforms"]["android"]["api_key"]
    assert stack.send(key, [event()]).status_code == 401
    assert stack.requests()[0]["decided_via"] == "ntfy"


def test_signed_link_is_single_use_and_idempotent(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    link = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC)
    assert stack.ingest.post(link).json()["result"] == "done"
    again = stack.ingest.post(link)  # a retry or a double tap
    assert again.status_code == 200 and again.json()["result"] == "already_done"
    assert len([item for item in stack.audit() if item["action"] == "connect.approve"]) == 1
    # The other button, or anything after a decision made elsewhere, changes nothing.
    other = stack.connect.action_url(request_id, "deny").removeprefix(PUBLIC)
    assert stack.ingest.post(other).status_code == 409
    assert stack.requests()[0]["status"] == "approved"


def test_signed_link_after_a_decision_in_the_website(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    stack.admin.post(f"/v1/connect/requests/{request_id}/deny", headers=AUTH)
    assert action(stack, request_id, "approve").status_code == 409
    assert stack.requests()[0]["status"] == "denied"
    assert action(stack, request_id, "deny").json()["result"] == "already_done"


def test_signed_link_expires(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    old = datetime.now(UTC) - timedelta(days=stack.settings.connect_action_days, seconds=30)
    expired = action(stack, request_id, "approve", now=old)
    assert expired.status_code == 410
    assert stack.requests()[0]["status"] == "pending"
    fresh = stack.connect.action_url(request_id, "approve")
    last = int(fresh.rsplit("/", 2)[-2])
    week = datetime.now(UTC) + timedelta(days=stack.settings.connect_action_days)
    assert abs(last - week.timestamp()) < 5  # seven days by default


def test_signed_link_tampering(stack):
    token = stack.new_token()
    one = stack.call(token).json()["request_id"]
    two = stack.call(
        token, body(product_name="Other", android_bundle_id="com.o.other", ios_bundle_id=None)
    ).json()["request_id"]
    link = stack.connect.action_url(one, "approve").removeprefix(PUBLIC).split("/")
    # parts: "", "v1", "connect", "actions", id, action, expires, signature
    bad_signature = [*link[:-1], link[-1][:-1] + ("0" if link[-1][-1] != "0" else "1")]
    assert stack.ingest.post("/".join(bad_signature)).status_code == 403
    assert stack.ingest.post("/".join([*link[:-1], "0" * 64])).status_code == 403
    assert stack.ingest.post("/".join([*link[:-1], link[-1][:10]])).status_code == 403
    other_request = [*link[:4], two, *link[5:]]  # one's signature on another request
    assert stack.ingest.post("/".join(other_request)).status_code == 403
    other_action = [*link[:5], "deny", *link[6:]]  # approve's signature on deny
    assert stack.ingest.post("/".join(other_action)).status_code == 403
    longer = [*link[:6], str(int(link[6]) + 86400), link[7]]  # a longer life
    assert stack.ingest.post("/".join(longer)).status_code == 403
    assert stack.ingest.post("/".join([*link[:5], "delete", *link[6:]])).status_code == 403
    assert {item["status"] for item in stack.requests()} == {"pending"}


def test_signed_link_for_a_missing_request(stack):
    stack.new_token()
    ghost = str(uuid4())
    assert action(stack, ghost, "approve").status_code == 404
    link = stack.connect.action_url("not-a-uuid", "approve").removeprefix(PUBLIC)
    assert stack.ingest.post(link).status_code == 404


def test_signed_link_is_post_only_and_public_only(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    link = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC)
    assert stack.ingest.get(link).status_code == 405  # a link scanner opening it does nothing
    assert stack.requests()[0]["status"] == "pending"
    assert stack.admin.post(link).status_code in (404, 405)  # not an admin-site route


def test_signed_link_rate_limit_counts_only_wrong_links(tmp_path, monkeypatch):
    monkeypatch.setattr(connect_module, "ACTION_FAILURES_PER_MINUTE", 3)
    for stack in make_stack(tmp_path, monkeypatch):
        request_id = stack.call(stack.new_token()).json()["request_id"]
        good = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC)
        wrong = good[:-1] + ("0" if good[-1] != "0" else "1")
        assert [stack.ingest.post(wrong).status_code for _ in range(4)] == [403, 403, 403, 429]
        # A right link is never refused for what that address did before.
        assert stack.ingest.post(good).json()["result"] == "done"
        for _ in range(5):  # and right links never count
            assert stack.ingest.post(good).status_code == 200


def test_the_signing_key_is_made_once_and_shared(stack):
    first = stack.connect.action_url(str(uuid4()), "approve")
    admin_side = stack.admin.app.state.connect
    assert admin_side._secret() == stack.connect._secret()
    assert len(stack.storage.records.rows("connect_state")) == 1
    assert first


# ---- the SDK and plugin versions


def versions(stack, game_id):
    return stack.admin.get(f"/v1/games/{game_id}", headers=AUTH).json()


def test_sdk_versions_are_kept_per_game(stack):
    game = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "G", "bundle_id": "com.g.game", "platform": "android"},
    ).json()
    key = game["key"]["api_key"]
    assert versions(stack, game["id"])["sdk_version"] is None
    context = {"platform": "android", "sdk_version": "2.1.0", "plugin_version": "0.4.0"}
    sent = stack.ingest.post(
        "/v1/events", headers={"X-API-Key": key}, json={"context": context, "events": [event()]}
    )
    assert sent.status_code == 200, sent.text
    details = versions(stack, game["id"])
    assert details["sdk_version"] == "2.1.0" and details["plugin_version"] == "0.4.0"
    assert details["sdk_seen_at"]
    # Not on the events themselves.
    row = stack.storage.records.query("SELECT raw FROM events WHERE game_id = %s", [game["id"]])
    assert "sdk_version" not in row[0]["raw"] and "plugin_version" not in row[0]["raw"]


def test_sdk_versions_bad_values_never_reject_a_batch(stack):
    game = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "G", "bundle_id": "com.g.game", "platform": "android"},
    ).json()
    context = {"platform": "android", "sdk_version": 12, "plugin_version": "x" * 200, "other": 1}
    sent = stack.ingest.post(
        "/v1/events",
        headers={"X-API-Key": game["key"]["api_key"]},
        json={"context": context, "events": [event()]},
    )
    assert sent.status_code == 200, sent.text
    assert versions(stack, game["id"])["sdk_version"] is None


def test_sdk_versions_written_at_most_once_a_minute(stack, monkeypatch):
    game = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "G", "bundle_id": "com.g.game", "platform": "android"},
    ).json()
    key = game["key"]["api_key"]
    writes = []
    real = stack.storage.records.write

    def counting(table, rows, **options):
        if table == "game_sdk":
            writes.append(rows[0]["sdk_version"])
        return real(table, rows, **options)

    monkeypatch.setattr(stack.ingest.app.state.storage.records, "write", counting)

    def batch(sdk):
        context = {"platform": "android", "sdk_version": sdk}
        return stack.ingest.post(
            "/v1/events", headers={"X-API-Key": key}, json={"context": context, "events": [event()]}
        )

    for sdk in ("1.0", "1.0", "1.1", "1.1"):
        assert batch(sdk).status_code == 200
    assert writes == ["1.0"]  # the change within the minute waits for a later batch
    seen = stack.ingest.app.state.storage._sdk_seen
    seen[game["id"]] = (*seen[game["id"]][:2], time.monotonic() - 61)
    assert batch("1.1").status_code == 200
    assert writes == ["1.0", "1.1"]
    assert versions(stack, game["id"])["sdk_version"] == "1.1"


# ---- review fixes: a denied key stops at once, the address behind the proxy, races, limits


def test_deny_in_the_admin_process_stops_a_hot_key_in_ingest_within_a_second(stack):
    """The ingest process keeps a key's answer for AUTH_CACHE_SECONDS. A deny made in the other
    (admin) process must not wait for it: the shared approval generation says it changed."""
    answer = stack.call(stack.new_token()).json()
    key = answer["platforms"]["android"]["api_key"]
    assert stack.send(key, [event()]).status_code == 200  # the key is now cached in ingest
    assert stack.send(key, [event()]).status_code == 200
    denied = stack.admin.post(f"/v1/connect/requests/{answer['request_id']}/deny", headers=AUTH)
    assert denied.status_code == 200
    time.sleep(game_records.APPROVAL_CHECK_SECONDS + 0.2)
    rejected = stack.send(key, [event()])
    assert rejected.status_code == 401 and rejected.json()["detail"] == "Invalid API key"
    # Approving again switches it back on in the same way.
    stack.admin.post(f"/v1/connect/requests/{answer['request_id']}/approve", headers=AUTH)
    time.sleep(game_records.APPROVAL_CHECK_SECONDS + 0.2)
    assert stack.send(key, [event()]).status_code == 200


def test_a_key_replaced_by_hand_also_stops_in_ingest_quickly(stack):
    answer = stack.call(stack.new_token()).json()
    key = answer["platforms"]["android"]["api_key"]
    game_id = answer["platforms"]["android"]["game_id"]
    for _ in range(2):  # the first batch's own writes move the generation: the second is cached
        assert stack.send(key, [event()]).status_code == 200
    stack.storage.replace_key(game_id)
    time.sleep(game_records.APPROVAL_CHECK_SECONDS + 0.2)
    assert stack.send(key, [event()]).status_code == 401


def test_the_shared_generation_is_read_at_most_once_a_second(stack):
    answer = stack.call(stack.new_token()).json()
    key = answer["platforms"]["android"]["api_key"]
    records = stack.ingest.app.state.storage.records
    for _ in range(3):  # the first answers fill the cache (and the first batch's own writes)
        stack.send(key, [event()])
    reads = []
    original = records.one
    records.one = lambda table, **where: reads.append(table) or original(table, **where)
    try:
        for _ in range(10):
            assert stack.send(key, [event()]).status_code == 200
    finally:
        records.one = original
    assert reads.count("connect_state") <= 1 and "api_keys" not in reads


def request_with(headers, peer="10.0.0.5"):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
        "client": (peer, 1234),
    }
    return Request(scope)


@pytest.mark.parametrize(
    ("headers", "peer", "expected"),
    [
        # Behind Cloudflare and the proxy: the visitor is named by Cloudflare.
        (
            {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "172.18.0.2"},
            "172.18.0.3",
            "203.0.113.7",
        ),
        ({"CF-Connecting-IP": "2001:db8::1"}, "127.0.0.1", "2001:db8::1"),
        # No Cloudflare header: the proxy's own forwarded address, as before.
        ({"X-Forwarded-For": "198.51.100.9, 192.168.1.20"}, "172.18.0.3", "192.168.1.20"),
        ({}, "172.18.0.3", "172.18.0.3"),
        # Not a proxy (a public peer): neither header is believed.
        (
            {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "1.2.3.4"},
            "198.51.100.7",
            "198.51.100.7",
        ),
        # A header that is not an address falls back.
        (
            {"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "192.0.2.4"},
            "10.1.1.1",
            "192.0.2.4",
        ),
    ],
)
def test_client_ip_prefers_the_cloudflare_header_behind_the_proxy(headers, peer, expected):
    from avn_analytics.auth import client_ip

    assert client_ip(request_with(headers, peer)) == expected


def test_failed_tokens_are_counted_per_visitor_behind_the_proxy(tmp_path, monkeypatch):
    # Every call arrives from the proxy's (private) address; the visitor is in CF-Connecting-IP.
    for stack in make_stack(
        tmp_path, monkeypatch, ingest_peer="172.18.0.3", connect_ip_rate_per_minute=3
    ):
        proxy = {"X-Forwarded-For": "172.18.0.1"}
        attacker = {"CF-Connecting-IP": "203.0.113.50", **proxy}
        codes = [stack.call("avnp_wrong" + str(i), **attacker).status_code for i in range(4)]
        assert codes == [401, 401, 401, 429]
        # Another visitor through the same proxy is not locked out, and nor is a right token.
        token = stack.new_token()
        other = {"CF-Connecting-IP": "203.0.113.51", **proxy}
        assert stack.call("avnp_wrong", **other).status_code == 401
        assert stack.call(token, **other).status_code == 200
        assert stack.call(token, **attacker).status_code == 200


def test_the_token_is_checked_before_the_body(stack):
    token = stack.new_token()
    junk = {"product_name": ""}  # would be a 400 on its own
    assert stack.call("avnp_wrong", junk).status_code == 401
    assert stack.call(token, junk).status_code == 400
    assert stack.call("", junk).status_code == 401


def test_a_valid_token_is_not_stopped_by_wrong_tokens_from_its_address(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_ip_rate_per_minute=2):
        token = stack.new_token()
        for _ in range(4):
            stack.call("avnp_guess")
        assert stack.call(token).status_code == 200


def test_signed_link_with_a_non_ascii_signature_is_a_403_not_a_500(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    link = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC).split("/")
    for odd in ("é" * 64, "٣" * 64, "ａ" * 64):
        response = stack.ingest.post("/".join([*link[:-1], odd]))
        assert response.status_code == 403, odd
    # Unicode digits in the expiry are refused too ("²".isdigit() is true).
    assert stack.ingest.post("/".join([*link[:6], "²" * 10, link[7]])).status_code == 403
    assert stack.requests()[0]["status"] == "pending"


def test_decide_gives_up_when_the_request_changed_since_it_was_read(stack, monkeypatch):
    """The tapped link (ingest) and a click (admin) are different processes: the one that read an
    old state of the request must not decide on top of the other's decision."""
    answer = stack.call(stack.new_token()).json()
    request_id = answer["request_id"]
    stale = stack.connect._get(request_id)
    assert stale["status"] == "pending"
    # Meanwhile the owner denies in the website...
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/deny", headers=AUTH).status_code == 200
    )
    # ...and the tapped Approve link reads the request as it was before.
    monkeypatch.setattr(stack.connect, "_get", lambda _id: stale)
    result = action(stack, request_id, "approve")
    assert result.status_code == 409
    monkeypatch.undo()
    (view,) = stack.requests()
    assert view["status"] == "denied" and view["decided_via"] == "website"
    key = answer["platforms"]["android"]["api_key"]
    assert stack.send(key, [event()]).status_code == 401  # still switched off


def test_a_failed_decision_is_not_left_recorded(stack, monkeypatch):
    answer = stack.call(stack.new_token()).json()
    request_id = answer["request_id"]
    records = stack.storage.game_records

    def broken(game_id, **changes):
        raise RuntimeError("storage went away")

    monkeypatch.setattr(records, "modify_game", broken)
    with pytest.raises(RuntimeError):
        stack.admin.app.state.connect.decide(request_id, "approve", "tester")
    monkeypatch.undo()
    (view,) = stack.requests()
    assert view["status"] == "pending" and view["decided_by"] == ""


def test_the_icon_write_never_undoes_a_decision_made_meanwhile(stack, monkeypatch):
    token = stack.new_token()
    records = stack.ingest.app.state.storage.game_records
    real = records.modify_game
    # The first call creates the game; the second brings an icon and finds it (it has none yet).
    first = stack.call(token, body(ios_bundle_id=None)).json()
    game_id = first["platforms"]["android"]["game_id"]

    def denied_meanwhile(game_id, **changes):
        # The owner denies (in the other process) after the connect call read the game and
        # before its icon is saved. Written straight to the records: the two test apps share the
        # in-process lock a real pair of processes does not.
        if "icon_updated_at" in changes:
            row = records.find_game(game_id)
            stack.storage.records.write("games", [{**row, "approval": "denied"}])
        return real(game_id, **changes)

    monkeypatch.setattr(records, "modify_game", denied_meanwhile)
    answer = stack.call(token, body(ios_bundle_id=None, icon=b64(png(32, 32)))).json()
    monkeypatch.undo()
    assert answer["icon"] == "rejected" and "same time" in answer["icon_error"]
    assert records.find_game(game_id)["approval"] == "denied"  # the decision stands
    assert records.find_game(game_id)["icon_updated_at"] is None


def test_modify_game_expect_refuses_a_stale_state(stack):
    answer = stack.call(stack.new_token()).json()
    game_id = answer["platforms"]["android"]["game_id"]
    records = stack.storage.game_records
    records.modify_game(game_id, expect={"approval": "pending"}, name="Fine")
    records.modify_game(game_id, approval="denied")
    with pytest.raises(HTTPException) as refused:
        records.modify_game(game_id, expect={"approval": "pending"}, name="Too late")
    assert refused.value.status_code == 409
    assert records.find_game(game_id)["name"] == "Fine"


def test_rotating_the_action_secret_ends_every_link(stack):
    request_id = stack.call(stack.new_token()).json()["request_id"]
    old = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC)
    assert stack.admin.post("/v1/connect/secret/rotate", headers=AUTH).status_code == 200
    assert stack.ingest.post(old).status_code == 403
    assert stack.requests()[0]["status"] == "pending"
    fresh = stack.connect.action_url(request_id, "approve").removeprefix(PUBLIC)
    assert fresh != old and stack.ingest.post(fresh).json()["result"] == "done"
    entry = next(item for item in stack.audit() if item["action"] == "connect.secret_rotate")
    assert entry["actor"]


def test_only_admins_rotate_the_secret(stack):
    stack.new_token()
    workspace = stack.admin.get("/v1/workspaces", headers=AUTH).json()[0]["id"]
    stack.admin.post(
        "/v1/team",
        headers=AUTH,
        json={"email": "lead@example.com", "role": "lead", "workspace_id": workspace},
    )
    lead = stack.as_user("lead@example.com")
    assert stack.admin.post("/v1/connect/secret/rotate", headers=lead).status_code == 403
    assert stack.ingest.post("/v1/connect/secret/rotate").status_code in (404, 405)


def test_too_many_waiting_requests_refuse_a_new_game(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_max_pending=2):
        token = stack.new_token()

        def one(name, stack=stack, token=token):
            return stack.call(
                token,
                body(product_name=name, android_bundle_id=f"com.cap.{name}", ios_bundle_id=None),
            )

        assert one("a").status_code == 200 and one("b").status_code == 200
        stack.connect.wait_for_pushes()
        sent = len(stack.pushes)
        games = len(stack.storage.list_games(hidden=True))
        keys = len(stack.storage.records.rows("api_keys"))
        refused = one("c")
        assert refused.status_code == 429 and "waiting" in refused.json()["detail"]
        stack.connect.wait_for_pushes()
        assert len(stack.pushes) == sent  # no alert
        assert len(stack.storage.list_games(hidden=True)) == games  # no game
        assert len(stack.storage.records.rows("api_keys")) == keys  # no key
        # A game that exists already still gets its key: nothing new is made.
        assert one("a").status_code == 200
        # Deciding one makes room.
        first = stack.requests()[-1]["id"]
        stack.admin.post(f"/v1/connect/requests/{first}/deny", headers=AUTH)
        assert one("c").status_code == 200


def test_the_pending_cap_is_a_setting(monkeypatch):
    assert Settings(data_dir="/tmp/x").connect_max_pending == 20
    with pytest.raises(ValueError):
        Settings(data_dir="/tmp/x", connect_max_pending=0)
    monkeypatch.setenv("AVN_CONNECT_MAX_PENDING", "5")
    assert Settings.from_env().connect_max_pending == 5


def test_deleting_a_workspace_takes_its_waiting_games_with_it(stack):
    """Waiting and denied games are not on any list, but they are in the workspace."""
    token = stack.new_token()
    workspace = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Second"}).json()[
        "id"
    ]
    home = stack.admin.get("/v1/workspaces", headers=AUTH).json()
    first = next(item["id"] for item in home if item["name"] != "Second")
    answer = stack.call(token).json()  # pending in the default workspace
    android = answer["platforms"]["android"]
    assert stack.storage.game_records.find_game(android["game_id"])["workspace_id"] == first
    # Move choice: waiting games follow, still pending, keys still work.
    gone = stack.admin.delete(
        f"/v1/workspaces/{first}",
        headers=AUTH,
        params={"confirm": next(i["name"] for i in home if i["id"] == first), "move_to": workspace},
    )
    assert gone.status_code == 200, gone.text
    moved = stack.storage.game_records.find_game(android["game_id"])
    assert moved["workspace_id"] == workspace and moved["approval"] == "pending"
    assert stack.send(android["api_key"], [event()]).status_code == 200
    assert stack.requests()[0]["status"] == "pending"


def test_deleting_a_workspace_with_only_waiting_games_moves_them(stack):
    token = stack.new_token()
    other = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Spare"}).json()["id"]
    home = stack.admin.get("/v1/workspaces", headers=AUTH).json()
    first = next(item for item in home if item["id"] != other)
    answer = stack.call(token).json()
    android = answer["platforms"]["android"]
    assert (
        stack.admin.delete(
            f"/v1/workspaces/{first['id']}", headers=AUTH, params={"confirm": first["name"]}
        ).status_code
        == 200
    )
    game = stack.storage.game_records.find_game(android["game_id"])
    assert game["workspace_id"] == other and game["approval"] == "pending"
    assert (
        stack.workspace_exists(game["workspace_id"]) if hasattr(stack, "workspace_exists") else True
    )
    # No game is left pointing at a workspace that is gone.
    names = {item["id"] for item in stack.admin.get("/v1/workspaces", headers=AUTH).json()}
    assert all(row["workspace_id"] in names for row in stack.storage.records.rows("games"))
    assert stack.send(android["api_key"], [event()]).status_code == 200


def test_deleting_a_workspace_with_delete_games_removes_waiting_games_and_their_keys(stack):
    token = stack.new_token()
    other = stack.admin.post("/v1/workspaces", headers=AUTH, json={"name": "Spare"}).json()["id"]
    home = stack.admin.get("/v1/workspaces", headers=AUTH).json()
    first = next(item for item in home if item["id"] != other)
    answer = stack.call(token).json()
    android = answer["platforms"]["android"]
    stack.send(android["api_key"], [event()])
    gone = stack.admin.delete(
        f"/v1/workspaces/{first['id']}",
        headers=AUTH,
        params={"confirm": first["name"], "delete_games": "true"},
    )
    assert gone.status_code == 200, gone.text
    assert stack.storage.game_records.find_game(android["game_id"]) is None
    assert stack.storage.records.rows("api_keys", game_id=android["game_id"]) == []
    time.sleep(game_records.APPROVAL_CHECK_SECONDS + 0.2)
    assert stack.send(android["api_key"], [event()]).status_code == 401  # not even a hot key
    (view,) = stack.requests()  # the request is closed, not left waiting for games that are gone
    assert view["status"] == "denied" and view["decided_via"] == "workspace deleted"


def test_a_new_game_named_like_a_waiting_request_says_so(stack):
    answer = stack.call(stack.new_token(), body(ios_bundle_id=None)).json()
    clash = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "Mine", "bundle_id": "com.panda.puzzle", "platform": "android"},
    )
    assert clash.status_code == 409
    detail = clash.json()["detail"]
    assert "waiting for approval" in detail and "Dana Dev" in detail
    assert answer["request_id"] in detail and "Requests page" in detail
    # A denied one says that; an ordinary duplicate keeps the plain message.
    stack.admin.post(f"/v1/connect/requests/{answer['request_id']}/deny", headers=AUTH)
    assert (
        "denied"
        in stack.admin.post(
            "/v1/games",
            headers=AUTH,
            json={"name": "Mine", "bundle_id": "com.panda.puzzle", "platform": "android"},
        ).json()["detail"]
    )
    stack.admin.post(f"/v1/connect/requests/{answer['request_id']}/approve", headers=AUTH)
    plain = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "Mine", "bundle_id": "com.panda.puzzle", "platform": "android"},
    )
    assert (
        plain.status_code == 409
        and plain.json()["detail"] == "Bundle ID and platform already registered"
    )


@pytest.mark.parametrize("platform", ["android", "ios"])
def test_bundle_ids_are_found_without_regard_to_case(stack, platform):
    token = stack.new_token()
    other = "ios" if platform == "android" else "android"
    first = stack.call(
        token, body(**{f"{other}_bundle_id": None, f"{platform}_bundle_id": "Com.Panda.Puzzle"})
    ).json()
    again = stack.call(
        token, body(**{f"{other}_bundle_id": None, f"{platform}_bundle_id": "com.panda.puzzle"})
    ).json()
    one, two = first["platforms"][platform], again["platforms"][platform]
    assert two["game_id"] == one["game_id"] and two["api_key"] == one["api_key"]
    assert two["created"] is False and two["bundle_id"] == "Com.Panda.Puzzle"  # stored as sent
    assert len(stack.storage.list_games(hidden=True)) == 1
    assert len(stack.requests()) == 1
    # The admin side treats it the same way.
    clash = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": "Mine", "bundle_id": "COM.PANDA.PUZZLE", "platform": platform},
    )
    assert clash.status_code == 409


# ---- a game an admin made: the plugin asks for its key


def admin_game(stack, name="Old Game", bundle="com.old.game", platform="android"):
    response = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": name, "bundle_id": bundle, "platform": platform},
    )
    assert response.status_code == 201, response.text
    return response.json()


def ask(stack, token, bundle="com.old.game", **changes):
    payload = body(ios_bundle_id=None, android_bundle_id=bundle, **changes)
    response = stack.call(token, payload)
    return response, response.json()["platforms"]["android"]


def test_the_icon_never_touches_a_game_an_admin_made(stack):
    token = stack.new_token()
    game = admin_game(stack)
    response, answer = ask(stack, token, icon=b64(png(32, 32)))
    icon_file = stack.settings.data_dir / "icons" / f"{game['id']}.png"
    assert answer["api_key"] and response.json()["icon"] == "kept"
    assert not icon_file.exists()
    assert stack.storage.records.one("games", id=game["id"])["icon_updated_at"] is None
    # A game made through connect does take it.
    made = stack.call(token, body(ios_bundle_id=None, icon=b64(png(32, 32)))).json()
    assert made["icon"] == "stored"
    assert (
        stack.settings.data_dir / "icons" / f"{made['platforms']['android']['game_id']}.png"
    ).exists()


def counts(stack):
    stack.connect.wait_for_pushes()
    records = stack.storage.records
    return {
        "games": len(records.rows("games")),
        "keys": len(records.rows("api_keys")),
        "requests": len(records.rows("connect_requests")),
        "audit": len(stack.audit()),
        "pushes": len(stack.pushes),
        "icons": len(list((stack.settings.data_dir / "icons").iterdir())),
    }


def test_an_admin_made_game_gets_its_key_with_no_request_and_no_alert(stack):
    token = stack.new_token()
    game = admin_game(stack)
    before = counts(stack)
    response, answer = ask(stack, token)
    assert response.status_code == 200
    assert answer["game_id"] == game["id"] and answer["status"] == "approved"
    assert answer["api_key"] == game["key"]["api_key"] and answer["created"] is False
    assert answer["request_id"] is None and answer["request_kind"] is None
    assert response.json()["request_id"] is None and "dry_run" not in response.json()
    stack.connect.wait_for_pushes()
    after = counts(stack)
    assert after["requests"] == before["requests"] and after["pushes"] == before["pushes"] == 0
    assert after["keys"] == before["keys"] and stack.requests() == []
    assert stack.send(answer["api_key"], [event()]).status_code == 200


def test_two_machines_get_the_same_key(stack):
    token = stack.new_token()
    admin_game(stack)
    _, first = ask(stack, token)
    _, other = ask(
        stack,
        token,
        requested_by={"name": "Eve Other", "email": "eve@example.com", "machine": "EVE-PC"},
    )
    assert first["api_key"] and other["api_key"] == first["api_key"]
    assert len(keys_of(stack, first["game_id"])) == 1


def test_a_pending_game_gets_its_key(stack):
    token = stack.new_token()
    first = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    again = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    assert first["status"] == again["status"] == "pending"
    assert again["api_key"] == first["api_key"] and again["created"] is False


def test_denied_and_archived_games_get_no_key(stack):
    token = stack.new_token()
    made = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    stack.admin.post(f"/v1/connect/requests/{made['request_id']}/deny", headers=AUTH)
    response, answer = ask(stack, token, "com.panda.puzzle")
    assert response.status_code == 403
    assert answer["status"] == "denied" and answer["api_key"] is None
    archived = admin_game(stack, name="Shelved", bundle="com.shelved.game")
    stack.admin.patch(f"/v1/games/{archived['id']}", headers=AUTH, json={"archived": True})
    response, answer = ask(stack, token, "com.shelved.game")
    assert response.status_code == 403
    assert answer["status"] == "archived" and answer["api_key"] is None


def test_a_mixed_call_gives_every_found_game_its_key_and_makes_the_new_one(stack):
    token = stack.new_token()
    old = admin_game(stack, bundle="com.old.game", platform="android")
    answer = stack.call(
        token, body(android_bundle_id="com.old.game", ios_bundle_id="com.new.iosgame")
    )
    assert answer.status_code == 200
    platforms = answer.json()["platforms"]
    assert platforms["android"]["status"] == "approved"
    assert platforms["android"]["api_key"] == old["key"]["api_key"]
    assert platforms["ios"]["status"] == "pending" and platforms["ios"]["api_key"]
    assert platforms["ios"]["created"] is True and platforms["ios"]["request_kind"] == "game"
    assert [view["kind"] for view in stack.requests()] == ["game"]
    stack.connect.wait_for_pushes()
    assert len(stack.pushes) == 1


def test_a_game_with_two_active_keys_answers_with_the_newest(stack):
    token = stack.new_token()
    game = admin_game(stack)
    newer = stack.storage.game_records._new_key(game["id"], "whatever")
    _, answer = ask(stack, token)
    assert answer["api_key"] == newer["api_key"] != game["key"]["api_key"]
    assert len(keys_of(stack, game["id"])) == 2  # nothing is revoked or made
    shown = stack.admin.get(f"/v1/games/{game['id']}/key", headers=AUTH).json()
    assert shown["api_key"] == newer["api_key"]
    # Any working key still ingests.
    assert stack.send(game["key"]["api_key"], [event()]).status_code == 200


def test_connect_makes_a_key_only_for_a_game_without_a_working_one(stack):
    token = stack.new_token()
    game = admin_game(stack)
    old = keys_of(stack, game["id"])[0]
    stack.storage.records.write("api_keys", [{**old, "revoked_at": "2026-01-01T00:00:00.000000Z"}])
    _, answer = ask(stack, token)
    assert answer["api_key"] and answer["api_key"] != game["key"]["api_key"]
    assert ask(stack, token)[1]["api_key"] == answer["api_key"]
    assert len(keys_of(stack, game["id"])) == 2


def test_replacing_the_key_switches_the_old_one_off_and_connect_follows(stack):
    token = stack.new_token()
    game = admin_game(stack)
    old = game["key"]["api_key"]
    assert stack.send(old, [event()]).status_code == 200
    replaced = stack.admin.post(f"/v1/games/{game['id']}/key/replace", headers=AUTH)
    assert replaced.status_code == 200
    new = replaced.json()["api_key"]
    assert new != old and replaced.json()["revoked"] == 1
    time.sleep(game_records.APPROVAL_CHECK_SECONDS + 0.2)
    assert stack.send(old, [event()]).status_code == 401
    assert stack.send(new, [event()]).status_code == 200
    _, answer = ask(stack, token)
    assert answer["api_key"] == new
    assert [key["api_key"] for key in keys_of(stack, game["id"]) if not key["revoked_at"]] == [new]
    assert any(item["action"] == "key.replace" for item in stack.audit())


def test_there_is_no_route_to_add_a_second_key(stack):
    game = admin_game(stack)
    base = f"/v1/games/{game['id']}"
    for path in ("/keys", "/key"):
        for method in ("post", "put", "delete"):
            response = stack.admin.request(method, base + path, headers=AUTH, json={"label": "2"})
            assert response.status_code in (404, 405), (method, path)
    assert stack.admin.get(base + "/keys", headers=AUTH).status_code == 404
    assert len(keys_of(stack, game["id"])) == 1


# ---- dry run


def test_dry_run_writes_nothing_and_says_new_for_an_unknown_bundle_id(stack):
    token = stack.new_token()
    before = counts(stack)
    response = stack.call(token, body(dry_run=True))
    assert response.status_code == 200
    answer = response.json()
    assert answer["dry_run"] is True and answer["request_id"] is None
    for platform, bundle in (("android", "com.panda.puzzle"), ("ios", "com.panda.puzzle")):
        entry = answer["platforms"][platform]
        assert entry["status"] == "new" and entry["api_key"] is None
        assert entry["game_id"] is None and entry["bundle_id"] == bundle
        assert entry["created"] is False and entry["message"]
    stack.connect.wait_for_pushes()
    assert counts(stack) == before
    assert stack.requests() == [] and stack.games() == []


def test_dry_run_answers_the_real_state_of_known_games_without_a_key(stack):
    token = stack.new_token()
    real = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    hand = admin_game(stack, bundle="com.old.game")
    denied = stack.call(
        token, body(android_bundle_id="com.denied.game", ios_bundle_id=None)
    ).json()["platforms"]["android"]
    stack.admin.post(f"/v1/connect/requests/{denied['request_id']}/deny", headers=AUTH)
    before = counts(stack)
    asked = stack.call(
        token,
        body(android_bundle_id="com.panda.puzzle", ios_bundle_id="com.new.iosgame", dry_run=True),
    ).json()
    assert asked["dry_run"] is True
    assert asked["platforms"]["android"]["status"] == "pending"
    assert asked["platforms"]["android"]["game_id"] == real["game_id"]
    assert asked["platforms"]["ios"]["status"] == "new"
    for bundle, status in (("com.old.game", "approved"), ("com.denied.game", "denied")):
        sent = body(android_bundle_id=bundle, ios_bundle_id=None, dry_run=True)
        response = stack.call(token, sent)
        entry = response.json()["platforms"]["android"]
        assert entry["status"] == status and entry["api_key"] is None
        assert response.json()["dry_run"] is True
        assert response.status_code == (200 if status == "approved" else 403)
        if status == "approved":
            assert entry["game_id"] == hand["id"]
    stack.admin.patch(f"/v1/games/{hand['id']}", headers=AUTH, json={"archived": True})
    entry = stack.call(
        token, body(android_bundle_id="com.old.game", ios_bundle_id=None, dry_run=True)
    ).json()["platforms"]["android"]
    assert entry["status"] == "archived" and entry["api_key"] is None
    after = counts(stack)
    assert {k: after[k] for k in ("games", "keys", "requests", "pushes")} == {
        k: before[k] for k in ("games", "keys", "requests", "pushes")
    }


def test_dry_run_does_not_touch_the_audit_log_icon_or_the_waiting_cap(tmp_path, monkeypatch):
    for stack in make_stack(tmp_path, monkeypatch, connect_max_pending=1):
        token = stack.new_token()
        stack.call(token, body(ios_bundle_id=None))
        before = counts(stack)
        response = stack.call(
            token,
            body(
                android_bundle_id="com.other.game",
                ios_bundle_id=None,
                dry_run=True,
                icon=b64(png(32, 32)),
            ),
        )
        assert response.status_code == 200 and "icon" not in response.json()
        assert response.json()["platforms"]["android"]["status"] == "new"
        assert counts(stack) == before
        # The real call is refused by the cap, as ever.
        real = stack.call(token, body(android_bundle_id="com.other.game", ios_bundle_id=None))
        assert real.status_code == 429


# ---- old key requests


def old_key_request(stack, token, game, status="pending"):
    stack.call(token, body(android_bundle_id="com.seed.game", ios_bundle_id=None))
    seed = next(
        view for view in stack.requests() if view["platforms"][0]["bundle_id"] == "com.seed.game"
    )
    row = stack.storage.records.one("connect_requests", id=seed["id"])
    request_id = str(uuid4())
    stack.storage.records.write(
        "connect_requests",
        [
            {
                **row,
                "id": request_id,
                "kind": "key",
                "status": status,
                "android_game_id": game["id"],
                "ios_game_id": None,
            }
        ],
    )
    return request_id


def test_old_open_key_requests_are_closed_without_an_alert(stack):
    token = stack.new_token()
    game = admin_game(stack)
    waiting = old_key_request(stack, token, game)
    decided = old_key_request(stack, token, game, status="approved")
    stack.connect.wait_for_pushes()
    pushes = len(stack.pushes)
    assert stack.connect.pending_count() == 1  # the seed game's own request only
    assert stack.connect.close_key_requests() == 1
    row = stack.storage.records.one("connect_requests", id=waiting)
    assert row["status"] == "closed" and row["decided_via"].startswith("Each game has one key")
    assert row["decided_at"] and row["decided_by"] == "system"
    assert stack.storage.records.one("connect_requests", id=decided)["status"] == "approved"
    assert stack.connect.close_key_requests() == 0  # again: nothing left
    assert len(stack.pushes) == pushes
    # The Requests page lists neither as waiting (or at all), and the badge ignores them.
    assert all(view["kind"] != "key" for view in stack.requests())
    assert stack.connect.pending_count() == 1
    # A closed request can't be decided.
    for decision in ("approve", "deny"):
        assert (
            stack.admin.post(f"/v1/connect/requests/{waiting}/{decision}", headers=AUTH).status_code
            == 409
        )
    # The game gets its key from connect as before.
    assert ask(stack, token)[1]["api_key"] == game["key"]["api_key"]


def test_the_servers_start_closes_old_key_requests(stack):
    token = stack.new_token()
    game = admin_game(stack)
    waiting = old_key_request(stack, token, game)
    with TestClient(create_app(stack.settings), client=("198.51.100.8", 6000)):
        pass
    assert stack.storage.records.one("connect_requests", id=waiting)["status"] == "closed"


def test_a_game_made_through_connect_keeps_getting_its_key_at_once(stack):
    token = stack.new_token()
    first = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    again = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    assert first["status"] == again["status"] == "pending"
    assert again["api_key"] == first["api_key"] and again["request_kind"] == "game"
    stack.admin.post(f"/v1/connect/requests/{first['request_id']}/approve", headers=AUTH)
    approved = stack.call(token, body(ios_bundle_id=None)).json()["platforms"]["android"]
    assert approved["status"] == "approved" and approved["api_key"] == first["api_key"]
    assert [view["kind"] for view in stack.requests()] == ["game"]  # no key request


# ---- members with "all games"


def _member(stack, email, **fields):
    workspace = stack.admin.get("/v1/workspaces", headers=AUTH).json()[0]["id"]
    body_ = {"email": email, "role": "member", "workspace_id": workspace, **fields}
    assert stack.admin.post("/v1/team", headers=AUTH, json=body_).status_code == 201
    return workspace


def _patch(stack, email, **fields):
    response = stack.admin.patch(f"/v1/team/{email}", headers=AUTH, json=fields)
    assert response.status_code == 200, response.text


def _names(stack, email):
    return {
        game["name"] for game in stack.admin.get("/v1/games", headers=stack.as_user(email)).json()
    }


def _hand_made(stack, name):
    response = stack.admin.post(
        "/v1/games",
        headers=AUTH,
        json={"name": name, "bundle_id": f"com.test.{name.lower()}", "platform": "android"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_all_games_member_sees_games_made_later_but_a_listed_member_does_not(stack):
    first = _hand_made(stack, "First")
    workspace = _member(stack, "all@example.com", game_ids=[first["id"]])
    _member(stack, "some@example.com", game_ids=[first["id"]])
    _patch(stack, "all@example.com", workspace_id=workspace, all_games=True)
    later = _hand_made(stack, "Later")
    assert _names(stack, "all@example.com") == {"First", "Later"}
    assert _names(stack, "some@example.com") == {"First"}
    mine = stack.as_user("all@example.com")
    assert stack.admin.get(f"/v1/games/{later['id']}/health/live", headers=mine).status_code != 403
    other = stack.as_user("some@example.com")
    live = stack.admin.get("/v1/health/live", headers=other, params={"games": [later["id"]]})
    assert live.json() == {}


def test_all_games_member_sees_a_game_made_by_connect(stack):
    workspace = _member(stack, "all@example.com")
    _member(stack, "some@example.com")
    _patch(stack, "all@example.com", workspace_id=workspace, all_games=True)
    token = stack.new_token()
    assert stack.call(token).status_code == 200
    assert _names(stack, "all@example.com") == set()  # still waiting for the owner
    request_id = stack.requests()[0]["id"]
    assert (
        stack.admin.post(f"/v1/connect/requests/{request_id}/approve", headers=AUTH).status_code
        == 200
    )
    assert _names(stack, "all@example.com") == {"Puzzle Panda"}
    assert _names(stack, "some@example.com") == set()


def test_switching_a_member_back_to_a_list(stack):
    one = _hand_made(stack, "One")
    two = _hand_made(stack, "Two")
    workspace = _member(stack, "m@example.com", game_ids=[one["id"]])
    _patch(stack, "m@example.com", workspace_id=workspace, all_games=True)
    person = next(
        p for p in stack.admin.get("/v1/team", headers=AUTH).json() if p["email"] == "m@example.com"
    )
    assert person["all_games"] == [workspace]
    assert _names(stack, "m@example.com") == {"One", "Two"}
    _patch(stack, "m@example.com", workspace_id=workspace, all_games=False, game_ids=[two["id"]])
    assert _names(stack, "m@example.com") == {"Two"}
    person = next(
        p for p in stack.admin.get("/v1/team", headers=AUTH).json() if p["email"] == "m@example.com"
    )
    assert person["all_games"] == [] and person["game_ids"] == [two["id"]]
    # Existing members are not converted: a plain add stays a list.
    _member(stack, "plain@example.com", game_ids=[one["id"]])
    assert _names(stack, "plain@example.com") == {"One"}


def test_all_games_is_for_members_only_and_shows_on_the_game_access_list(stack):
    game = _hand_made(stack, "One")
    workspace = _member(stack, "m@example.com")
    _member(stack, "n@example.com", all_games=True)
    assert _names(stack, "n@example.com") == {"One"}
    access = stack.admin.get(f"/v1/games/{game['id']}/access", headers=AUTH).json()
    by_email = {row["email"]: row for row in access}
    assert by_email["n@example.com"]["has_access"] == 1 and by_email["n@example.com"]["all_games"]
    assert by_email["m@example.com"]["has_access"] == 0
    _patch(stack, "m@example.com", workspace_id=workspace, role="lead")
    response = stack.admin.patch(
        "/v1/team/m@example.com",
        headers=AUTH,
        json={"workspace_id": workspace, "all_games": True},
    )
    assert response.status_code == 400
