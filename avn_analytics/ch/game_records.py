"""Game registry and ingest authorization backed by ClickHouse."""

import hashlib
import secrets
import time
from uuid import UUID, uuid4

from fastapi import HTTPException

from ..models import timestamp
from .events import PARTITION_MONTH, EventRow
from .records import registry_lock

# How long the ingest app reuses an API key's lookup (key and game) without asking ClickHouse.
# Ingest runs in its own process: a key revoked or a game archived in the admin app is refused
# at most this long afterwards. Writes in the same process are seen at once (Records.generation).
AUTH_CACHE_SECONDS = 30.0
AUTH_CACHE_SIZE = 10_000

THRESHOLDS = {"retention_min_users": 100, "levels_min_players": 30, "funnels_min_players": 30}


APPROVAL_CHECK_SECONDS = 1.0  # how often a process looks for another process's key changes


def _public(row):
    """The game as pages and exports see it. `approval` is shown only while it is not the normal
    'approved': ordinary games keep their old shape, and a row written back from here still
    carries a pending or denied state (a missing column is written as 'approved')."""
    if row.get("approval") == "approved":
        return {key: value for key, value in row.items() if key != "approval"}
    return row


class GameRecords:
    def __init__(self, storage, records):
        self.storage = storage
        self.records = records
        self._window = -1
        self._requests = {}
        # key digest -> (expires, records generation, shared generation, key id, game id)
        self._authorized = {}
        # The shared approval generation (see _shared_generation): value, and when it was read.
        self._shared = ""
        self._shared_read = -APPROVAL_CHECK_SECONDS

    def list_games(self, workspace_id=None, *, hidden=False):
        """The games people work with. Games still waiting for approval (or denied) are left out
        unless `hidden` asks for them: connect.py does."""
        filters = {"workspace_id": workspace_id} if workspace_id else {}
        rows = self.records.rows("games", **filters)
        if not hidden:
            rows = [row for row in rows if row["approval"] == "approved"]
        return sorted((_public(row) for row in rows), key=lambda row: row["created_at"])

    def find_game(self, game_id):
        try:
            key = UUID(str(game_id))
        except ValueError:
            return None
        return self.records.one("games", id=key)

    def get_game(self, game_id):
        game = self.find_game(game_id)
        if game is None:
            raise HTTPException(404, "Game not found")
        return _public(game)

    def _check_identity(self, game, game_id=None):
        """One game per platform and bundle ID, compared without regard to case (a plugin may
        send the same ID in another case). A match that is still a connect request (waiting or
        denied) says so, because the Games list does not show it."""
        wanted = game["bundle_id"].lower()
        rows = self.records.rows("games", platform=game["platform"])
        match = next(
            (row for row in rows if row["bundle_id"].lower() == wanted and row["id"] != game_id),
            None,
        )
        if match is None:
            return
        if match["approval"] != "approved":
            request = next(
                (
                    row
                    for row in self.records.rows("connect_requests")
                    if str(match["id"]) in (str(row["android_game_id"]), str(row["ios_game_id"]))
                ),
                None,
            )
            state = "waiting for approval" if match["approval"] == "pending" else "denied"
            who = f" from {request['requester_name']}" if request else ""
            ident = f" (request {request['id']})" if request else ""
            raise HTTPException(
                409,
                f"This bundle ID and platform belong to a connect request{who} that is {state}"
                f"{ident}. Open it on the Requests page and approve, edit or deny it first.",
            )
        raise HTTPException(409, "Bundle ID and platform already registered")

    def register_game(self, game, workspace_id, *, approval="approved"):
        row = {
            "id": str(uuid4()),
            **game.model_dump(mode="json", exclude={"workspace_id"}),
            "workspace_id": workspace_id,
            "created_at": timestamp(),
            "archived_at": None,
            "approval": approval,
        }
        with registry_lock:
            if workspace_id and not self.records.one("workspaces", id=workspace_id):
                raise HTTPException(404, "Workspace not found")
            self._check_identity(row)
            key = self._new_key(row["id"], "key")
            self.records.write("games", [row])
        return {**row, "key": key}

    def modify_game(self, game_id, *, expect=None, **changes):
        """Change fields of a game. A game's record is written whole, so `expect` names the
        values the caller relied on (e.g. its approval): if another process changed them in the
        meantime nothing is written (409) instead of undoing that change."""
        with registry_lock:
            # The whole record, approval included: a write without it would approve the game.
            row = self.find_game(game_id)
            if row is None:
                raise HTTPException(404, "Game not found")
            if expect and any(row[name] != value for name, value in expect.items()):
                raise HTTPException(409, "The game was changed at the same time; nothing was saved")
            if "archived" in changes:
                archived = changes.pop("archived")
                changes["archived_at"] = (row["archived_at"] or timestamp()) if archived else None
            updated = {**row, **changes}
            if "bundle_id" in changes:
                self._check_identity(updated, game_id)
            self.records.write("games", [updated])
            if "approval" in changes:
                self.bump_approval()

    def thresholds(self, game_id):
        game = self.get_game(game_id)
        workspace = self.records.one("workspaces", id=game["workspace_id"]) or {}
        result = {
            column: game[column] if game[column] is not None else workspace.get(column, default)
            for column, default in THRESHOLDS.items()
        }
        for kind, column in zip(("retention", "levels", "funnels"), THRESHOLDS, strict=True):
            result[f"{kind}_override"] = game[column]
        return result

    def delete_games(self, games):
        with registry_lock:
            ids = [game["id"] for game in games]
            current = [row for key in ids if (row := self.records.one("games", id=key))]
            for table in ("api_keys", "game_access"):
                rows = [row for key in ids for row in self.records.rows(table, game_id=key)]
                self.records.write(table, rows, deleted=True)
            for game in current:
                self._archive_events(game["id"])
            self.records.write("games", current, deleted=True)
            self.bump_approval()
            self.storage.move_game_files(games)

    def _archive_events(self, game_id):
        """Move one game's rows out of the shared parts while keeping them restorable."""
        clickhouse = self.records.clickhouse
        months = clickhouse.read(
            f"SELECT DISTINCT {PARTITION_MONTH} FROM events WHERE game_id = {{game:UUID}}",
            {"game": game_id},
        ).result_rows
        if not months:
            return
        writer = clickhouse.writer
        writer.command("CREATE TABLE IF NOT EXISTS deleted_game_events AS events")
        columns = ", ".join(EventRow._fields)
        where = f"game_id = {{game:UUID}} AND {PARTITION_MONTH} = {{month:UInt32}}"
        key = "(event_date, player, client_time, event_id)"
        for (month,) in months:
            params = {"game": game_id, "month": month}
            writer.command(
                f"""INSERT INTO deleted_game_events ({columns})
                    SELECT {columns} FROM events FINAL WHERE {where}""",
                parameters=params,
                settings={"async_insert": 0, "wait_end_of_query": 1},
            )
            # Only remove copied keys. An SDK request already in flight when its key was
            # revoked can still land a new event. It stays hidden with the game's records.
            writer.command(
                f"""DELETE FROM events WHERE {where} AND {key} IN (
                    SELECT {key} FROM deleted_game_events WHERE {where})""",
                parameters=params,
                settings={"lightweight_deletes_sync": 2, "wait_end_of_query": 1},
            )

    def _new_key(self, game_id, label):
        raw = "avn_" + secrets.token_urlsafe(32)
        key = {"id": str(uuid4()), "api_key": raw, "label": label, "created_at": timestamp()}
        row = {
            **key,
            "game_id": game_id,
            "prefix": raw[:12],
            "key_hash": hashlib.sha256(raw.encode()).hexdigest(),
        }
        self.records.write("api_keys", [row])
        return key

    def _active_keys(self, game_id):
        """The game's working keys, newest first. A game has one; if it somehow has more, the
        newest is the game's key."""
        return sorted(
            (
                row
                for row in self.records.rows("api_keys", game_id=game_id)
                if row["revoked_at"] is None
            ),
            key=lambda row: (row["created_at"], row["id"]),
            reverse=True,
        )

    def game_key(self, game_id):
        """The game's one key as the website shows it (the full text is kept, so it can be
        copied again), or a 404 for a game with no working key (switched off, or denied)."""
        self.get_game(game_id)
        row = next(iter(self._active_keys(game_id)), None)
        if row is None:
            raise HTTPException(404, "This game has no working key")
        return {name: row[name] for name in ("id", "prefix", "created_at", "api_key")}

    def connect_key(self, game_id):
        """The game's key for the editor plugin: its newest working key, whatever its label, or a
        new one only if it has none (a key made before full keys were kept can't be handed out).
        Keys keep their full text, so every call returns the same key."""
        with registry_lock:
            self.get_game(game_id)
            for row in self._active_keys(game_id):
                if row["api_key"]:
                    return {"id": row["id"], "api_key": row["api_key"], "created": False}
            key = self._new_key(game_id, "key")
            return {"id": key["id"], "api_key": key["api_key"], "created": True}

    def replace_key(self, game_id):
        """Make a new key and switch every older working key off. Builds that ship with an old
        key stop sending events. The new key is written first, so a failure never leaves the
        game without one."""
        with registry_lock:
            self.get_game(game_id)
            old = self._active_keys(game_id)
            key = self._new_key(game_id, "key")
            now = timestamp()
            self.records.write("api_keys", [{**row, "revoked_at": now} for row in old])
            self.bump_approval()
            return {**key, "prefix": key["api_key"][:12], "revoked": len(old)}

    def active_key_ids(self, game_id):
        return [
            row["id"]
            for row in self.records.rows("api_keys", game_id=game_id)
            if row["revoked_at"] is None
        ]

    def revoke_keys(self, game_id):
        """Switch off every working key of a game; the IDs that were on."""
        with registry_lock:
            rows = [
                row
                for row in self.records.rows("api_keys", game_id=game_id)
                if row["revoked_at"] is None
            ]
            self.records.write("api_keys", [{**row, "revoked_at": timestamp()} for row in rows])
            self.bump_approval()
            return [row["id"] for row in rows]

    def restore_keys(self, game_id, key_ids):
        with registry_lock:
            rows = [
                row
                for row in self.records.rows("api_keys", game_id=game_id)
                if row["id"] in key_ids and row["revoked_at"] is not None
            ]
            self.records.write("api_keys", [{**row, "revoked_at": None} for row in rows])
            self.bump_approval()

    def authorize_ingest(self, raw_key, *, counted=True):
        """The game ID for a working key. `counted=False` (the status read, which has its own
        limit) leaves the key's minute budget for batches alone."""
        if not raw_key or len(raw_key) > 128:
            raise HTTPException(401, "Invalid API key")
        digest = hashlib.sha256(raw_key.encode()).hexdigest()
        key_id, game_id = self._authorized_key(digest)
        if not counted:
            return game_id
        with registry_lock:
            current_time = time.time()
            window = int(current_time // 60)
            if window != self._window:
                self._window = window
                self._requests.clear()
            count = self._requests.get(key_id, 0)
            if count >= self.storage.settings.requests_per_minute:
                raise HTTPException(
                    429,
                    "Rate limit exceeded",
                    headers={"Retry-After": str(max(1, 60 - int(current_time % 60)))},
                )
            self._requests[key_id] = count + 1
        return game_id

    def bump_approval(self):
        """Tell the other processes that a game's approval or a key was switched on or off. The
        ingest app checks this one small value at most once a second (_shared_generation), so a
        decision made in the admin app stops (or starts) a key there within about a second
        instead of when its cached answer expires."""
        value = uuid4().hex
        self.records.write("connect_state", [{"name": "approval_generation", "value": value}])
        self._shared, self._shared_read = value, time.monotonic()

    def _shared_generation(self):
        now = time.monotonic()
        if now - self._shared_read >= APPROVAL_CHECK_SECONDS:
            self._shared_read = now  # a failed read is tried again in a second
            row = self.records.one("connect_state", name="approval_generation")
            self._shared = row["value"] if row else ""
        return self._shared

    def _authorized_key(self, digest):
        """(key id, game id) for a valid key; recent answers come from memory (AUTH_CACHE_SECONDS)
        unless a key or approval changed anywhere (this process's writes, or the shared
        generation another process bumped). Refusals are never kept, so a key that starts working
        is accepted at once."""
        now = time.monotonic()
        generation = self.records.generation
        shared = self._shared_generation()
        cached = self._authorized.get(digest)
        if cached and cached[0] > now and cached[1] == generation and cached[2] == shared:
            return cached[3], cached[4]
        key = self.records.one("api_keys", key_hash=digest)
        if key is None or key["revoked_at"] is not None:
            raise HTTPException(401, "Invalid API key")
        game = self.records.one("games", id=key["game_id"])
        if game is None:
            raise HTTPException(401, "Invalid API key")
        if game["approval"] == "denied":
            raise HTTPException(401, "Invalid API key")
        if game["archived_at"] is not None:
            raise HTTPException(403, "Game is archived; collection is paused")
        with registry_lock:
            if len(self._authorized) >= AUTH_CACHE_SIZE:
                self._authorized.clear()
            self._authorized[digest] = (
                now + AUTH_CACHE_SECONDS,
                generation,
                shared,
                key["id"],
                key["game_id"],
            )
        return key["id"], key["game_id"]
