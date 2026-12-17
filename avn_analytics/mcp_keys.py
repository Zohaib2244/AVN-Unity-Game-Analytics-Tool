"""Keys for the MCP server (see mcp_server.py).

An admin makes a key, names it and picks what it may read: whole workspaces (including games
added to them later) and/or single games. A key only reads unless the admin lets it write
(mcp_write.py: findings, the next-build list and config drafts), run the A/B test pipeline
(`can_run_tests`: edit and delete tests, start, pause, stop, queue, ship winners) or edit Remote
Config (`can_edit_config`: variables, overrides, settings, publish, roll back; mcp_manage.py).
Each permission is the admin's choice per key; the two bigger ones include saving drafts. A key
used in a link can't do any of them, because addresses end up in logs. The key text is kept
as is, so the admin can show it again and hand it to someone; whoever holds it can read what
it allows, so switch it off or regenerate it when it leaks. A key is sent in the
`Authorization: Bearer` header; a key that has `url_access` on may also be put in the URL path,
for clients that only accept a link.
"""

import hmac
import json
import secrets
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import HTTPException

from .ch.records import registry_lock
from .models import timestamp

PREFIX = "avn_mcp_"
# What a key may do besides reading. The last two include the first: running tests and editing
# config both save drafts on the way.
PERMISSIONS = ("can_write", "can_run_tests", "can_edit_config")
MAX_SCOPE_ITEMS = 200


def _ids(values, what):
    if not isinstance(values, (list, tuple)) or len(values) > MAX_SCOPE_ITEMS:
        raise HTTPException(400, f"{what} must be a short list")
    cleaned = []
    for value in values:
        text = str(value).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


@dataclass(frozen=True, eq=False)
class McpPrincipal:
    """Who a key's calls run as. It has no role anywhere: access is the key's own scope."""

    key_id: str
    name: str
    email: str = field(init=False)
    is_admin: bool = False
    source: str = "mcp"
    roles: dict = field(default_factory=dict)
    games: frozenset = frozenset()  # what the key may read, for tools that look across games

    def __post_init__(self):
        object.__setattr__(self, "email", f"mcp:{self.name}")

    def manages_games_in(self, workspace_id):
        return False


class McpKeys:
    def __init__(self, storage, accounts):
        self.storage = storage
        self.accounts = accounts

    def initialize(self):
        return

    # ---- reading

    @staticmethod
    def _view(row):
        item = dict(row)
        item["workspace_ids"] = json.loads(item["workspace_ids"])
        item["game_ids"] = json.loads(item["game_ids"])
        item["url_access"] = bool(item["url_access"])
        item["enabled"] = bool(item["enabled"])
        for name in PERMISSIONS:
            item[name] = bool(item.get(name))
        return item

    def _use_totals(self, key_id=None):
        where = " WHERE key_id = %s" if key_id else ""
        rows = self.storage.records.query(
            "SELECT key_id, sum(calls) AS calls, max(last_used_at) AS last_used_at "
            "FROM mcp_key_use" + where + " GROUP BY key_id",
            [key_id] if key_id else None,
        )
        return {
            row["key_id"]: {"calls": row["calls"], "last_used_at": row["last_used_at"]}
            for row in rows
        }

    def list(self):
        records = self.storage.records
        totals = self._use_totals()
        return [
            {**row, **totals.get(row["id"], {"calls": 0, "last_used_at": None})}
            for row in sorted(records.rows("mcp_keys"), key=lambda row: row["created_at"])
        ]

    def get(self, key_id):
        records = self.storage.records
        row = records.one("mcp_keys", id=key_id)
        if row is None:
            raise HTTPException(404, "That key doesn't exist")
        return {
            **row,
            **self._use_totals(key_id).get(key_id, {"calls": 0, "last_used_at": None}),
        }

    def find(self, secret, *, from_url=False):
        """The enabled key with this secret, or None. Every key is compared, so the time taken
        doesn't say how much of a guess was right."""
        secret = (secret or "").strip()
        if not secret.startswith(PREFIX):
            return None
        found = None
        keys = self.storage.records.rows("mcp_keys") if self.storage.records else self.list()
        for key in keys:
            if hmac.compare_digest(key["secret"].encode(), secret.encode()):
                found = key
        if found is None or not found["enabled"] or (from_url and not found["url_access"]):
            return None
        return found

    def games(self, key):
        """The games this key may read, newest scope first: its workspaces' games, then its own."""
        seen, games = set(), []
        for workspace_id in key["workspace_ids"]:
            for game in self.storage.list_games(workspace_id):
                if game["id"] not in seen:
                    seen.add(game["id"])
                    games.append(game)
        for game in self.storage.list_games():
            if game["id"] in key["game_ids"] and game["id"] not in seen:
                seen.add(game["id"])
                games.append(game)
        return games

    def can_read(self, key, game_id):
        return any(game["id"] == game_id for game in self.games(key))

    def principal(self, key, games=()):
        return McpPrincipal(key["id"], key["name"], games=frozenset(game["id"] for game in games))

    # ---- changing (admin only; the caller has checked)

    def _checked_scope(self, workspace_ids, game_ids):
        workspace_ids = _ids(workspace_ids, "Workspaces")
        game_ids = _ids(game_ids, "Games")
        if not workspace_ids and not game_ids:
            raise HTTPException(400, "Choose at least one workspace or game")
        known_workspaces = self.accounts.workspace_names()
        known_games = {game["id"] for game in self.storage.list_games()}
        if any(item not in known_workspaces for item in workspace_ids):
            raise HTTPException(400, "One of those workspaces doesn't exist")
        if any(item not in known_games for item in game_ids):
            raise HTTPException(400, "One of those games doesn't exist")
        return workspace_ids, game_ids

    @staticmethod
    def _name(name):
        name = str(name or "").strip()
        if not 1 <= len(name) <= 80:
            raise HTTPException(400, "Give the key a name of 1 to 80 characters")
        return name

    @staticmethod
    def _checked_access(url_access, permissions):
        if url_access and any(permissions.values()):
            raise HTTPException(400, "A key that works as a link can't write. Use a second key.")

    @staticmethod
    def _permissions(can_write, can_run_tests, can_edit_config):
        run, edit = bool(can_run_tests), bool(can_edit_config)
        return {
            "can_write": bool(can_write) or run or edit,
            "can_run_tests": run,
            "can_edit_config": edit,
        }

    def create(
        self,
        actor,
        name,
        workspace_ids,
        game_ids,
        url_access=False,
        can_write=False,
        can_run_tests=False,
        can_edit_config=False,
    ):
        name = self._name(name)
        permissions = self._permissions(can_write, can_run_tests, can_edit_config)
        self._checked_access(url_access, permissions)
        records = self.storage.records
        with registry_lock:
            workspace_ids, game_ids = self._checked_scope(workspace_ids, game_ids)
            key_id = str(uuid4())
            records.write(
                "mcp_keys",
                [
                    {
                        "id": key_id,
                        "name": name,
                        "secret": PREFIX + secrets.token_urlsafe(32),
                        "workspace_ids": workspace_ids,
                        "game_ids": game_ids,
                        "url_access": bool(url_access),
                        **permissions,
                        "created_by": getattr(actor, "email", str(actor)),
                        "created_at": timestamp(),
                    }
                ],
            )
        self.accounts.audit(actor, "mcp.key_create", None, name)
        return self.get(key_id)

    def update(self, actor, key_id, changes):
        records = self.storage.records
        with registry_lock:
            key = self.get(key_id)
            name = self._name(changes["name"]) if "name" in changes else key["name"]
            workspace_ids, game_ids = self._checked_scope(
                changes.get("workspace_ids", key["workspace_ids"]),
                changes.get("game_ids", key["game_ids"]),
            )
            enabled = bool(changes.get("enabled", key["enabled"]))
            url_access = bool(changes.get("url_access", key["url_access"]))
            permissions = self._permissions(
                *(changes.get(name, key.get(name)) for name in PERMISSIONS)
            )
            self._checked_access(url_access, permissions)
            row = records.one("mcp_keys", id=key_id)
            records.write(
                "mcp_keys",
                [
                    {
                        **row,
                        "name": name,
                        "workspace_ids": workspace_ids,
                        "game_ids": game_ids,
                        "enabled": enabled,
                        "url_access": url_access,
                        **permissions,
                    }
                ],
            )
        self.accounts.audit(actor, "mcp.key_update", None, name)
        return self.get(key_id)

    def regenerate(self, actor, key_id):
        records = self.storage.records
        with registry_lock:
            key = self.get(key_id)
            row = records.one("mcp_keys", id=key_id)
            records.write("mcp_keys", [{**row, "secret": PREFIX + secrets.token_urlsafe(32)}])
        self.accounts.audit(actor, "mcp.key_regenerate", None, key["name"])
        return self.get(key_id)

    def delete(self, actor, key_id):
        records = self.storage.records
        with registry_lock:
            key = self.get(key_id)
            row = records.one("mcp_keys", id=key_id)
            records.write("mcp_keys", [row], deleted=True)
        self.accounts.audit(actor, "mcp.key_delete", None, key["name"])

    def used(self, key_id):
        records = self.storage.records
        now = timestamp()
        records.write(
            "mcp_key_use",
            [{"key_id": key_id, "day": now[:10], "calls": 1, "last_used_at": now}],
        )
        return
