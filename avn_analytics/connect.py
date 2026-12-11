"""Connect to AVN Analytics: the Unity editor plugin finds or creates a game by bundle ID and
gets its ingest keys, so a developer never has to ask the owner for one (docs/connect.md).

- One global provisioning token (`avnp_…`), made, rotated and revoked by an admin. Its hash
  checks requests; its text is kept beside it (like game API keys) so an admin can copy it again,
  and is dropped when the token is replaced or revoked. It does this one call and nothing else.
- A game that does not exist yet is made at once, with a working key, but waits for the owner:
  its events are stored as normal while it is pending. Approving makes it a normal game in a
  workspace; denying switches its keys off (events stay) and hides it.
- A game an admin made by hand is not the plugin's to take a key for. The plugin asks (a "key
  request", linked to that game): the owner approves or denies it, and approving never changes the
  game itself. After an approval the plugin's next call gets the game's `connect` key.
- Every new request pushes a notification (ntfy) with Open, Approve and Deny buttons. Approve and
  Deny are signed, short-lived links to the public ingest app, valid for that one request.

The ingest app creates requests, games and keys and answers the signed links; the admin app
decides in the website and manages the token (docs/clickhouse/RECORDS.md, 4.8).
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException

from .ch.records import registry_lock
from .models import GameCreate, timestamp
from .storage import MAX_ICON_BYTES, png_problem

logger = logging.getLogger(__name__)

PLATFORMS = ("android", "ios")
TOKEN_PREFIX = "avnp_"
ACTIONS = {"approve": "approved", "deny": "denied"}
NTFY_TIMEOUT_SECONDS = 5
ACTION_FAILURES_PER_MINUTE = 10  # wrong links per address; right ones are never counted
SIGNATURE = re.compile(r"[0-9a-fA-F]{64}")


class Window:
    """Requests per minute for any key; the count restarts every minute."""

    def __init__(self):
        self._lock = threading.Lock()
        self._minute = -1
        self._counts = {}

    def hit(self, key, limit):
        """0 when allowed (and counted), else the seconds until the minute turns."""
        now = time.time()
        with self._lock:
            minute = int(now // 60)
            if minute != self._minute:
                self._minute, self._counts = minute, {}
            count = self._counts.get(key, 0)
            if count >= limit:
                return max(1, 60 - int(now % 60))
            self._counts[key] = count + 1
            return 0


def post_json(url, payload, token=""):
    """One JSON POST (ntfy). Kept apart so tests can stand in for the network."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(  # noqa: S310 (the URL is the owner's own setting)
        url, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(request, timeout=NTFY_TIMEOUT_SECONDS) as response:  # noqa: S310
        return response.status


def _digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def decode_icon(text):
    """(PNG bytes, None) for a good icon, else (None, why). A bad icon never stops a connect."""
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None, "The icon is not valid base64"
    if len(data) > MAX_ICON_BYTES:
        return None, "Icon too large; use a PNG under 512 KB"
    if problem := png_problem(data):
        return None, problem
    return data, None


class Connect:
    def __init__(self, storage, accounts, settings):
        self.storage = storage
        self.accounts = accounts
        self.settings = settings
        self._failures = Window()  # wrong tokens and wrong links, per address
        self._by_token = Window()
        self._pushes = []

    @property
    def records(self):
        return self.storage.records

    # ---- the provisioning token (admin app)

    def _tokens(self):
        return sorted(self.records.rows("connect_tokens"), key=lambda row: row["created_at"])

    def token_view(self):
        rows = self._tokens()
        active = next((row for row in reversed(rows) if row["revoked_at"] is None), None)
        return {
            "active": active is not None,
            "prefix": active["prefix"] if active else None,
            "created_at": active["created_at"] if active else None,
            "created_by": active["created_by"] if active else None,
            "has_text": bool(active and active.get("token")),
            "earlier": len(rows) - (1 if active else 0),
        }

    def issue_token(self, actor):
        """Make the token (the one before it, if any, stops working) and return its text.
        The text stays readable by an admin (`token_text`) until the token is replaced."""
        raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with registry_lock:
            now = timestamp()
            old = [row for row in self._tokens() if row["revoked_at"] is None]
            rotated = bool(old)
            self.records.write(
                "connect_tokens",
                [
                    {
                        "id": str(uuid4()),
                        "token_hash": _digest(raw),
                        "token": raw,
                        "prefix": raw[: len(TOKEN_PREFIX) + 4],
                        "created_at": now,
                        "created_by": getattr(actor, "email", str(actor)),
                        "revoked_at": None,
                        "revoked_by": "",
                    },
                    *[
                        {
                            **row,
                            "token": None,
                            "revoked_at": now,
                            "revoked_by": getattr(actor, "email", ""),
                        }
                        for row in old
                    ],
                ],
            )
            self._drop_old_text()
        self.accounts.audit(actor, "connect.token_rotate" if rotated else "connect.token_create")
        return {"token": raw, **self.token_view()}

    def revoke_token(self, actor):
        with registry_lock:
            old = [row for row in self._tokens() if row["revoked_at"] is None]
            if not old:
                raise HTTPException(404, "There is no active token")
            self.records.write(
                "connect_tokens",
                [
                    {
                        **row,
                        "token": None,
                        "revoked_at": timestamp(),
                        "revoked_by": getattr(actor, "email", ""),
                    }
                    for row in old
                ],
            )
            self._drop_old_text()
        self.accounts.audit(actor, "connect.token_revoke")
        return self.token_view()

    def _drop_old_text(self):
        """The new row versions hold no text; merge now so the old versions' text is gone from
        the table's parts too, not only hidden from reads."""
        try:
            self.storage.clickhouse.writer.command("OPTIMIZE TABLE connect_tokens FINAL")
        except Exception:  # the logical delete already happened; the merge is the tidy-up
            logger.warning("Could not merge connect_tokens after dropping a token's text")

    def token_text(self, actor):
        """The active token's text for an admin (written to the activity log), or None for a
        token made before the text was kept."""
        active = next((row for row in reversed(self._tokens()) if row["revoked_at"] is None), None)
        if active is None:
            raise HTTPException(404, "There is no active token")
        self.accounts.audit(actor, "connect.token_reveal")
        return {"token": active.get("token") or None}

    def _check_token(self, raw):
        row = self.records.one("connect_tokens", token_hash=_digest(raw)) if raw else None
        if row is None or row["revoked_at"] is not None:
            raise HTTPException(401, "Invalid provisioning token")
        return row

    def authenticate(self, raw, ip):
        """The token row for a right token. Called before the body is read or checked, so a
        caller without the token costs one lookup. Only wrong tokens count against the address
        (a stranger cannot lock a developer or the owner's buttons out); a right token is limited
        per token."""
        try:
            row = self._check_token(raw)
        except HTTPException:
            if wait := self._failures.hit(("token", ip), self.settings.connect_ip_rate_per_minute):
                raise HTTPException(
                    429, "Too many requests", headers={"Retry-After": str(wait)}
                ) from None
            raise
        if wait := self._by_token.hit(row["id"], self.settings.connect_rate_per_minute):
            raise HTTPException(429, "Too many requests", headers={"Retry-After": str(wait)})
        return row

    # ---- the connect call (ingest app)

    def _workspace(self):
        """Where new games go: AVN_CONNECT_WORKSPACE (a name or an ID), else the first one."""
        rows = sorted(
            self.records.rows("workspaces"), key=lambda row: (row["created_at"], row["id"])
        )
        if not rows:
            raise HTTPException(503, "No workspace to put the game in yet")
        wanted = self.settings.connect_workspace.strip().lower()
        for row in rows:
            if wanted and wanted in (row["id"].lower(), row["name"].lower()):
                return row["id"]
        if wanted:
            logger.warning("AVN_CONNECT_WORKSPACE matches no workspace; using the first one")
        return rows[0]["id"]

    def _find(self, platform, bundle_id):
        """The game with this bundle ID on this store, whatever its state, case ignored (the ID
        is stored as it was first sent)."""
        wanted = bundle_id.lower()
        for row in self.records.rows("games", platform=platform):
            if row["bundle_id"].lower() == wanted:
                return row
        return None

    def connect(self, body, *, ip, base_url):
        """The whole call, after `authenticate`; (HTTP status, JSON answer)."""
        who = body.requested_by
        by = f"{who.name}" + (f" on {who.machine}" if who.machine else "")
        icon, icon_error = decode_icon(body.icon) if body.icon else (None, None)
        results, created, icon_state = {}, [], ("rejected" if icon_error else None)
        asked = []  # new key requests, as (game, request id)
        with registry_lock:
            wanted = [
                (platform, getattr(body, f"{platform}_bundle_id"))
                for platform in PLATFORMS
                if getattr(body, f"{platform}_bundle_id")
            ]
            made, key_requests = self._request_index()
            plan = {}
            for platform, bundle_id in wanted:
                game = self._find(platform, bundle_id)
                plan[platform] = (game, self._needs_request(game, made, key_requests))
            if any(game is None or needs for game, needs in plan.values()):
                if self.pending_count() >= self.settings.connect_max_pending:
                    raise HTTPException(
                        429,
                        "Too many requests are waiting for the owner's decision. Ask them to "
                        "approve or deny some, then connect again. Nothing was created.",
                    )
            workspace_id = None
            for platform, bundle_id in wanted:
                game, _ = plan[platform]
                request_for, request_kind = None, None
                if game is None:
                    workspace_id = workspace_id or self._workspace()
                    name = body.product_names.get(platform) or body.product_name
                    game = self.storage.register_game(
                        GameCreate(name=name, bundle_id=bundle_id, platform=platform),
                        workspace_id,
                        approval="pending",
                        key_label="connect",
                    )
                    key = {"api_key": game["key"]["api_key"], "created": True}
                    created.append(game)
                    made.add(str(game["id"]))
                    action, is_new, request_kind = "connect.request", True, "game"
                else:
                    key, is_new = None, False
                    action = "connect.key"
                state = game["approval"]
                if game["archived_at"] is not None and state == "approved":
                    state = "archived"
                if str(game["id"]) in made:
                    request_kind = request_kind or "game"
                elif state == "approved":
                    # Made by an admin, not through connect: only the owner can give a key.
                    state, key, request_for, new_key_request = self._key_state(
                        game, key_requests, body, ip
                    )
                    request_kind = "key"
                    if new_key_request:
                        action = "connect.key_request"
                        asked.append((game, request_for))
                if state in ("approved", "pending"):
                    key = key or self.storage.game_records.connect_key(game["id"])
                results[platform] = self._result(game, state, key, is_new)
                results[platform]["request_id"] = request_for
                results[platform]["request_kind"] = request_kind
                self.accounts.audit(
                    f"connect:{who.name}"[:120],
                    action,
                    game["id"],
                    f"{game['name']} ({platform}) {bundle_id} · {state} · {by}",
                )
                # An icon is only ever set on a game this call made or one made through connect.
                if icon and state in ("approved", "pending") and str(game["id"]) in made:
                    if not game.get("icon_updated_at"):
                        try:
                            # Only the icon changes: if the owner decided meanwhile, the write
                            # gives up (409) instead of writing the old approval back.
                            self.storage.set_icon(game["id"], icon, expect={"approval": state})
                            icon_state = "stored"
                        except HTTPException as error:
                            icon_state, icon_error = "rejected", str(error.detail)
                    elif icon_state is None:
                        icon_state = "kept"
                elif icon and icon_state is None:
                    icon_state = "kept"
            request_id = None
            if created:
                request_id = self._write_request(body, created, ip)
        for result in results.values():
            if result["created"]:
                result["request_id"] = request_id
        new_ids = ([request_id] if request_id else []) + [rid for _, rid in asked]
        answer = {
            "platforms": results,
            "ingest_url": (self.settings.public_ingest_url or base_url.rstrip("/")) + "/v1/events",
            "api_key_header": "X-API-Key",
            "request_id": new_ids[0] if new_ids else None,
        }
        if icon_state:
            answer["icon"] = icon_state
        if icon_error:
            answer["icon_error"] = icon_error
        for new_id in new_ids:
            self._push(new_id)
        if not any(
            item["api_key"] or item["status"] == "awaiting_approval" for item in results.values()
        ):
            blocked = next(iter(results.values()))
            answer["detail"] = blocked["message"]
            return 403, answer
        return 200, answer

    def _request_index(self):
        """(IDs of games made through connect, the latest key request per game)."""
        made, key_requests = set(), {}
        for row in sorted(self.records.rows("connect_requests"), key=lambda r: r["created_at"]):
            for platform in PLATFORMS:
                game_id = row[f"{platform}_game_id"]
                if not game_id:
                    continue
                if row["kind"] == "key":
                    key_requests[str(game_id)] = row
                else:
                    made.add(str(game_id))
        return made, key_requests

    @staticmethod
    def _needs_request(game, made, key_requests):
        """Will this call have to make a key request for an admin-made game?"""
        return (
            game is not None
            and game["approval"] == "approved"
            and game["archived_at"] is None
            and str(game["id"]) not in made
            and str(game["id"]) not in key_requests
        )

    def _key_state(self, game, key_requests, body, ip):
        """(state, key, request id, newly asked) for an admin-made game: no key until the owner
        approved a key request, and one open request per game however often it is asked."""
        row = key_requests.get(str(game["id"]))
        if row is None:
            request_id = self._write_request(body, [game], ip, kind="key")
            key_requests[str(game["id"])] = {"id": request_id, "status": "pending"}
            return "awaiting_approval", None, request_id, True
        if row["status"] == "approved":
            return "approved", None, str(row["id"]), False
        if row["status"] == "denied":
            return "denied", None, str(row["id"]), False
        return "awaiting_approval", None, str(row["id"]), False

    @staticmethod
    def _result(game, state, key, is_new):
        messages = {
            "approved": "Connected. Send events with this key.",
            "pending": "Waiting for the owner's approval. This key works now: your events are "
            "stored while you wait.",
            "denied": "The owner turned this game down. Ask them before connecting it again.",
            "archived": "This game is archived. Ask the owner to bring it back.",
            "awaiting_approval": "This game already exists. The owner has been asked to give "
            "you a key; connect again once they have approved it.",
        }
        return {
            "game_id": game["id"],
            "name": game["name"],
            "bundle_id": game["bundle_id"],
            "status": state,
            "api_key": key["api_key"] if key else None,
            "created": is_new,
            "message": messages[state],
        }

    def _write_request(self, body, created, ip, kind="game"):
        by_platform = {game["platform"]: game["id"] for game in created}
        request_id = str(uuid4())
        self.records.write(
            "connect_requests",
            [
                {
                    "id": request_id,
                    "created_at": timestamp(),
                    "status": "pending",
                    "kind": kind,
                    "requester_name": body.requested_by.name,
                    "requester_email": body.requested_by.email or "",
                    "machine": body.requested_by.machine,
                    "requested_from": ip[:64],
                    "product_name": body.product_name,
                    "company_name": body.company_name,
                    "android_game_id": by_platform.get("android"),
                    "ios_game_id": by_platform.get("ios"),
                    "app_version": body.app_version,
                    "unity_version": body.unity_version,
                    "plugin_version": body.plugin_version,
                    "sdk_version": body.sdk_version,
                    "decided_at": None,
                    "decided_by": "",
                    "decided_via": "",
                    "revoked_keys": "[]",
                }
            ],
        )
        return request_id

    # ---- the requests (admin website, signed links)

    def _get(self, request_id):
        try:
            key = UUID(str(request_id))
        except ValueError:
            raise HTTPException(404, "Request not found") from None
        row = self.records.one("connect_requests", id=key)
        if row is None:
            raise HTTPException(404, "Request not found")
        return row

    def _games(self, request):
        found = {}
        for platform in PLATFORMS:
            game_id = request[f"{platform}_game_id"]
            if game_id and (game := self.storage.game_records.find_game(game_id)):
                found[platform] = game
        return found

    def pending_count(self):
        return len(self.records.rows("connect_requests", status="pending"))

    def list_requests(self, limit=200):
        # Waiting requests first, then the rest; newest first in each.
        rows = sorted(
            self.records.rows("connect_requests"),
            key=lambda row: (row["status"] == "pending", row["created_at"]),
            reverse=True,
        )[:limit]
        games = {row["id"]: row for row in self.records.rows("games")}
        workspaces = {row["id"]: row["name"] for row in self.records.rows("workspaces")}
        pending_games = [
            request[f"{platform}_game_id"]
            for request in rows
            if request["status"] == "pending" and request["kind"] == "game"
            for platform in PLATFORMS
            if request[f"{platform}_game_id"] in games
        ]
        events = {}
        if pending_games:
            listed = ",".join(f"'{UUID(str(game_id))}'" for game_id in pending_games)
            events = {
                row["game_id"]: row["n"]
                for row in self.records.query(
                    f"SELECT game_id, count() AS n FROM events WHERE game_id IN ({listed}) "
                    "GROUP BY game_id"
                )
            }
        return [self._view(row, games, workspaces, events) for row in rows]

    def _view(self, request, games, workspaces, events):
        platforms = []
        for platform in PLATFORMS:
            game = games.get(request[f"{platform}_game_id"])
            if game:
                platforms.append(
                    {
                        "platform": platform,
                        "game_id": game["id"],
                        "bundle_id": game["bundle_id"],
                        "name": game["name"],
                        "approval": game["approval"],
                        "events": events.get(game["id"], 0),
                    }
                )
        first = games.get(request["android_game_id"]) or games.get(request["ios_game_id"])
        icon = next(
            (
                games[item["game_id"]]
                for item in platforms
                if games[item["game_id"]]["icon_updated_at"]
            ),
            None,
        )
        workspace_id = first["workspace_id"] if first else None
        return {
            "id": request["id"],
            "status": request["status"],
            "kind": request["kind"],
            "created_at": request["created_at"],
            "decided_at": request["decided_at"],
            "decided_by": request["decided_by"],
            "decided_via": request["decided_via"],
            "name": first["name"] if first else request["product_name"],
            "company_name": request["company_name"],
            "requester": {
                "name": request["requester_name"],
                "email": request["requester_email"],
                "machine": request["machine"],
                "from": request["requested_from"],
            },
            "versions": {
                "app": request["app_version"],
                "unity": request["unity_version"],
                "plugin": request["plugin_version"],
                "sdk": request["sdk_version"],
            },
            "workspace_id": workspace_id,
            "workspace": workspaces.get(workspace_id),
            "platforms": platforms,
            "events": sum(item["events"] for item in platforms),
            "icon_version": icon["icon_updated_at"] if icon else None,
        }

    def view(self, request_id):
        request = self._get(request_id)
        games = {row["id"]: row for row in self.records.rows("games")}
        workspaces = {row["id"]: row["name"] for row in self.records.rows("workspaces")}
        return self._view(request, games, workspaces, {})

    def _conflict(self, game, workspace_id):
        rows = self.records.query(
            """SELECT id FROM games FINAL WHERE workspace_id = %s AND approval = 'approved'
               AND lower(name) = lower(%s) AND platform = %s""",
            [workspace_id, game["name"], game["platform"]],
        )
        if any(row["id"] != game["id"] for row in rows):
            raise HTTPException(
                409,
                f"The workspace already has a {game['platform']} game named “{game['name']}”. "
                "Edit this request's name first.",
            )

    def _claim(self, request, decided):
        """Record the decision before touching the games, and only if nobody changed the request
        since it was read: the ingest app (a tapped link) and the admin app (a click) are separate
        processes, so the in-process lock does not cover them. The request is read again right
        before the write and right after it; a change in between is a 409 and nothing else is
        touched. (Two writes within the same few milliseconds can still both pass; the later one
        wins and the games end up as that decision says.)"""
        busy = HTTPException(
            409, "Someone else just decided or changed this request. Reload and look again."
        )
        if self.records.one("connect_requests", id=request["id"]) != request:
            raise busy
        self.records.write("connect_requests", [decided])
        after = self.records.one("connect_requests", id=request["id"])
        mine = (decided["status"], decided["decided_by"], decided["decided_via"])
        if after is None or (after["status"], after["decided_by"], after["decided_via"]) != mine:
            raise busy

    def decide(self, request_id, decision, actor, *, via="website", workspace_id=None):
        """Approve or deny. Approve works on a pending or denied request (it switches a denied
        game's keys back on); deny only on a pending one."""
        status = ACTIONS[decision]
        with registry_lock:
            request = self._get(request_id)
            if request["status"] == status:
                raise HTTPException(409, f"This request is already {status}")
            if status == "denied" and request["status"] != "pending":
                raise HTTPException(409, "Only a request waiting for a decision can be denied")
            games = self._games(request)
            # A key request is only a yes or no to a key: the game it names is never touched.
            key_request = request["kind"] == "key"
            touched = {} if key_request else games
            records = self.storage.game_records
            earlier = json.loads(request["revoked_keys"] or "[]")
            chosen = {}
            if status == "approved":
                target = str(workspace_id) if workspace_id and not key_request else None
                if target and not self.records.one("workspaces", id=target):
                    raise HTTPException(404, "Workspace not found")
                for platform, game in touched.items():
                    home = game["workspace_id"]
                    chosen[platform] = target or (
                        home
                        if home and self.records.one("workspaces", id=home)
                        else self._workspace()
                    )
                    self._conflict(game, chosen[platform])
                revoked = []
            else:
                revoked = [
                    *earlier,
                    *(k for g in touched.values() for k in records.active_key_ids(g["id"])),
                ]
            decided = {
                **request,
                "status": status,
                "decided_at": timestamp(),
                "decided_by": getattr(actor, "email", str(actor)),
                "decided_via": via,
                "revoked_keys": json.dumps(revoked),
            }
            self._claim(request, decided)
            try:
                for platform, game in touched.items():
                    if status == "approved":
                        records.modify_game(
                            game["id"], approval="approved", workspace_id=chosen[platform]
                        )
                        records.restore_keys(game["id"], earlier)
                    else:
                        records.revoke_keys(game["id"])
                        records.modify_game(game["id"], approval="denied")
            except Exception:
                self.records.write("connect_requests", [request])  # the decision did not happen
                raise
        first = next(iter(games.values()), None)
        names = ", ".join(f"{game['bundle_id']} ({platform})" for platform, game in games.items())
        self.accounts.audit(
            actor,
            f"connect.key_{decision}" if key_request else f"connect.{decision}",
            first["id"] if first else None,
            f"{first['name'] if first else request['product_name']} · {names} · via {via}",
        )
        return self.view(request_id)

    def edit(self, request_id, changes, actor):
        """Name, bundle IDs and workspace of a game that is still waiting (or was denied)."""
        with registry_lock:
            request = self._get(request_id)
            if request["kind"] == "key":
                raise HTTPException(
                    409,
                    "This asks for a key to an existing game: change the game in its settings",
                )
            if request["status"] == "approved":
                raise HTTPException(409, "It is approved: change it in the game's settings")
            games = self._games(request)
            if not games:
                raise HTTPException(404, "This request's games are gone")
            workspace = changes.get("workspace_id")
            if workspace and not self.records.one("workspaces", id=str(workspace)):
                raise HTTPException(404, "Workspace not found")
            plan = {platform: {} for platform in games}
            for platform in games:
                if changes.get("name"):
                    plan[platform]["name"] = changes["name"]
                if workspace:
                    plan[platform]["workspace_id"] = str(workspace)
            for platform in PLATFORMS:
                bundle_id = changes.get(f"{platform}_bundle_id")
                if bundle_id is None:
                    continue
                if platform not in games:
                    raise HTTPException(400, f"This request has no {platform} game")
                plan[platform]["bundle_id"] = bundle_id
            records = self.storage.game_records
            for platform, update in plan.items():
                if "bundle_id" in update:
                    records._check_identity({**games[platform], **update}, games[platform]["id"])
            for platform, update in plan.items():
                if update:
                    records.modify_game(games[platform]["id"], **update)
        first = next(iter(games.values()))
        self.accounts.audit(
            actor, "connect.edit", first["id"], ", ".join(sorted(changes)) or "nothing"
        )
        return self.view(request_id)

    def set_icon(self, request_id, data, actor):
        if len(data) > MAX_ICON_BYTES:
            raise HTTPException(413, "Icon too large; use an image under 512 KB")
        if problem := png_problem(data):
            raise HTTPException(415, problem)
        request = self._get(request_id)
        if request["kind"] == "key":
            raise HTTPException(
                409,
                "This asks for a key to an existing game: set its icon in its settings",
            )
        games = self._games(request)
        if not games:
            raise HTTPException(404, "This request's games are gone")
        for game in games.values():
            self.storage.set_icon(game["id"], data)
        self.accounts.audit(actor, "icon.set", next(iter(games.values()))["id"])
        return self.view(request_id)

    def icon_path(self, request_id):
        for game in self._games(self._get(request_id)).values():
            path = self.storage.icon_path(game["id"])
            if path.exists():
                return path
        raise HTTPException(404, "No icon")

    # ---- the push (ntfy) and its signed links

    @property
    def push_on(self):
        return bool(self.settings.connect_ntfy_url)

    def _secret(self):
        with registry_lock:
            row = self.records.one("connect_state", name="action_secret")
            if row is None:
                self.records.write(
                    "connect_state", [{"name": "action_secret", "value": secrets.token_hex(32)}]
                )
                row = self.records.one("connect_state", name="action_secret")
        return row["value"].encode()

    def _signature(self, request_id, action, expires):
        message = f"{request_id}:{action}:{expires}".encode()
        return hmac.new(self._secret(), message, hashlib.sha256).hexdigest()

    def action_url(self, request_id, action, now=None):
        """The signed address of one Approve or Deny button (POST)."""
        base = self.settings.public_ingest_url
        expires = int(
            (
                (now or datetime.now(UTC)) + timedelta(days=self.settings.connect_action_days)
            ).timestamp()
        )
        signature = self._signature(request_id, action, expires)
        return f"{base}/v1/connect/actions/{request_id}/{action}/{expires}/{signature}"

    def _bad_link(self, ip):
        """A link that is not one of ours. Only these count against an address, so tapping a real
        button is never refused for it; a stranger guessing links is slowed down."""
        if wait := self._failures.hit(("link", ip), ACTION_FAILURES_PER_MINUTE):
            raise HTTPException(429, "Too many requests", headers={"Retry-After": str(wait)})
        raise HTTPException(403, "This link is not valid")

    def rotate_secret(self, actor):
        """Make the signing secret anew: every link sent so far stops working at once (the next
        request's buttons are signed with the new one)."""
        with registry_lock:
            self.records.write(
                "connect_state", [{"name": "action_secret", "value": secrets.token_hex(32)}]
            )
        self.accounts.audit(actor, "connect.secret_rotate")
        return {"rotated": True}

    def run_action(self, request_id, action, expires, signature, *, ip, now=None):
        """What a tapped Approve or Deny does. Only that request, only that action, only before
        the link expires; tapping again changes nothing."""
        if (
            action not in ACTIONS
            or not (expires.isascii() and expires.isdigit() and len(expires) <= 12)
            or not (signature.isascii() and SIGNATURE.fullmatch(signature))
        ):
            self._bad_link(ip)
        expected = self._signature(request_id, action, expires)
        if not hmac.compare_digest(expected, signature.lower()):
            self._bad_link(ip)
        if int(expires) < int((now or datetime.now(UTC)).timestamp()):
            raise HTTPException(410, "This link has expired. Decide in the website instead.")
        status = ACTIONS[action]
        with registry_lock:
            request = self._get(request_id)
            if request["status"] == status:
                return {"result": "already_done", "status": status, "request_id": request_id}
            if request["status"] != "pending":
                raise HTTPException(409, f"Already {request['status']}: nothing was changed")
            self.decide(request_id, action, "ntfy", via="ntfy")
        return {"result": "done", "status": status, "request_id": request_id}

    def _push(self, request_id):
        """Tell the owner about a new request without making the plugin wait for it."""
        if not self.push_on:
            return
        thread = threading.Thread(target=self._send_push, args=(request_id,), daemon=True)
        self._pushes = [item for item in self._pushes if item.is_alive()] + [thread]
        thread.start()

    def wait_for_pushes(self, timeout=10):
        for thread in list(self._pushes):
            thread.join(timeout)

    def push_payload(self, request_id):
        view = self.view(request_id)
        who = view["requester"]
        if view["kind"] == "key":
            item = view["platforms"][0] if view["platforms"] else None
            lines = [
                f"{who['name']} wants a key for {view['name']}"
                + (f" ({item['platform'].title()})" if item else ""),
                *([f"{item['platform'].title()}: {item['bundle_id']}"] if item else []),
                *([f"On {who['machine']}"] if who["machine"] else []),
                "The game is yours already; nothing changes until you approve.",
            ]
        else:
            lines = [
                f"{view['name']}" + (f" · {view['company_name']}" if view["company_name"] else ""),
                *[f"{item['platform'].title()}: {item['bundle_id']}" for item in view["platforms"]],
                f"From {who['name']}" + (f" on {who['machine']}" if who["machine"] else ""),
                "Its keys work already; nothing is lost while it waits.",
            ]
        actions = []
        if self.settings.connect_admin_url:
            actions.append(
                {
                    "action": "view",
                    "label": "Open",
                    "url": f"{self.settings.connect_admin_url}/requests?request={request_id}",
                }
            )
        if self.settings.public_ingest_url:
            for action, label in (("approve", "Approve"), ("deny", "Deny")):
                actions.append(
                    {
                        "action": "http",
                        "label": label,
                        "url": self.action_url(request_id, action),
                        "method": "POST",
                        "clear": True,
                    }
                )
        payload = {
            "title": (
                "A plugin wants a key" if view["kind"] == "key" else "New game wants to connect"
            ),
            "message": "\n".join(lines),
            "priority": 4,
            "tags": ["video_game"],
            "actions": actions,
        }
        if actions and actions[0]["action"] == "view":
            payload["click"] = actions[0]["url"]
        return payload

    def _send_push(self, request_id):
        try:
            parts = urllib.parse.urlsplit(self.settings.connect_ntfy_url)
            path = parts.path.rstrip("/")
            base, _, topic = path.rpartition("/")
            if not topic:
                raise ValueError("AVN_CONNECT_NTFY_URL needs a topic in its path")
            server = urllib.parse.urlunsplit((parts.scheme, parts.netloc, base or "/", "", ""))
            payload = {"topic": topic, **self.push_payload(request_id)}
            post_json(server, payload, self._ntfy_token())
        except Exception as error:  # a broken alert must never break a connect
            logger.warning("Could not send the connect push (%s)", type(error).__name__)

    def _ntfy_token(self):
        path = self.settings.connect_ntfy_token_file
        if not path:
            return ""
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            logger.warning("Could not read AVN_CONNECT_NTFY_TOKEN_FILE")
            return ""
