"""Game registry and ingest authorization backed by ClickHouse."""

import hashlib
import secrets
import time
from uuid import UUID, uuid4

from fastapi import HTTPException

from ..models import timestamp
from .events import PARTITION_MONTH, EventRow
from .records import registry_lock

THRESHOLDS = {"retention_min_users": 100, "levels_min_players": 30, "funnels_min_players": 30}


class GameRecords:
    def __init__(self, storage, records):
        self.storage = storage
        self.records = records
        self._window = -1
        self._requests = {}

    def list_games(self, workspace_id=None):
        filters = {"workspace_id": workspace_id} if workspace_id else {}
        return sorted(self.records.rows("games", **filters), key=lambda row: row["created_at"])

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
        return game

    def _check_identity(self, game, game_id=None):
        rows = self.records.rows("games", platform=game["platform"])
        if any(row["bundle_id"] == game["bundle_id"] and row["id"] != game_id for row in rows):
            raise HTTPException(409, "Bundle ID and platform already registered")

    def register_game(self, game, workspace_id):
        row = {
            "id": str(uuid4()),
            **game.model_dump(mode="json", exclude={"workspace_id"}),
            "workspace_id": workspace_id,
            "created_at": timestamp(),
            "archived_at": None,
        }
        with registry_lock:
            if workspace_id and not self.records.one("workspaces", id=workspace_id):
                raise HTTPException(404, "Workspace not found")
            self._check_identity(row)
            key = self._new_key(row["id"], "initial")
            self.records.write("games", [row])
        return {**row, "key": key}

    def modify_game(self, game_id, **changes):
        with registry_lock:
            row = self.get_game(game_id)
            if "archived" in changes:
                archived = changes.pop("archived")
                changes["archived_at"] = (row["archived_at"] or timestamp()) if archived else None
            updated = {**row, **changes}
            if "bundle_id" in changes:
                self._check_identity(updated, game_id)
            self.records.write("games", [updated])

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

    def create_key(self, game_id, label):
        with registry_lock:
            self.get_game(game_id)
            return self._new_key(game_id, label)

    def list_keys(self, game_id):
        self.get_game(game_id)
        fields = ("id", "prefix", "label", "created_at", "revoked_at", "api_key")
        return [
            {name: row[name] for name in fields}
            for row in sorted(
                self.records.rows("api_keys", game_id=game_id), key=lambda row: row["created_at"]
            )
        ]

    def delete_key(self, game_id, key_id):
        with registry_lock:
            row = self.records.one("api_keys", game_id=game_id, id=key_id)
            if row is None:
                raise HTTPException(404, "Key not found")
            self.records.write("api_keys", [row], deleted=True)

    def authorize_ingest(self, raw_key):
        if not raw_key or len(raw_key) > 128:
            raise HTTPException(401, "Invalid API key")
        digest = hashlib.sha256(raw_key.encode()).hexdigest()
        key = self.records.one("api_keys", key_hash=digest)
        if key is None or key["revoked_at"] is not None:
            raise HTTPException(401, "Invalid API key")
        game = self.records.one("games", id=key["game_id"])
        if game is None:
            raise HTTPException(401, "Invalid API key")
        if game["archived_at"] is not None:
            raise HTTPException(403, "Game is archived; collection is paused")
        with registry_lock:
            current_time = time.time()
            window = int(current_time // 60)
            if window != self._window:
                self._window = window
                self._requests.clear()
            count = self._requests.get(key["id"], 0)
            if count >= self.storage.settings.requests_per_minute:
                raise HTTPException(
                    429,
                    "Rate limit exceeded",
                    headers={"Retry-After": str(max(1, 60 - int(current_time % 60)))},
                )
            self._requests[key["id"]] = count + 1
        return key["game_id"]
