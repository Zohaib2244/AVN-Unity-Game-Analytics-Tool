"""Reusable group definitions and named checks, shared per game; deletion supports Undo."""

import json
from uuid import uuid4

from fastapi import HTTPException

from .ch.records import game_lock, nocase
from .models import timestamp

MAX_SAVED_ITEMS = 200


def _item(row):
    return {"id": row["id"], **json.loads(row["definition"]), "updated_at": row["updated_at"]}


# Levels' comparisons ("groups", "check") and the Players page's chip groups ("players") share the
# table; a reader asks for the kinds it understands.
COMPARISON_KINDS = ("groups", "check")


def list_items(storage, game_id, kinds=COMPARISON_KINDS):
    storage.get_game(game_id)
    rows = _live(storage, game_id)
    return [
        _item(row)
        for row in sorted(rows, key=lambda row: (nocase(row["name"]), row["id"]))
        if row["kind"] in kinds
    ]


def _live(storage, game_id):
    return storage.records.rows("player_group_library", game_id=game_id, deleted_at=None)


def _check_capacity(count):
    if count >= MAX_SAVED_ITEMS:
        raise HTTPException(400, f"Use at most {MAX_SAVED_ITEMS} saved items per game")


def _name_taken(rows, row):
    return any(
        other["id"] != row["id"]
        and other["kind"] == row["kind"]
        and nocase(other["name"]) == nocase(row["name"])
        for other in rows
    )


def _capacity(connection):
    count = connection.execute(
        "SELECT count(*) FROM player_group_library WHERE deleted_at IS NULL"
    ).fetchone()[0]
    _check_capacity(count)


def save(storage, game_id, item_id, definition):
    storage.get_game(game_id)
    updated = timestamp()
    with game_lock(game_id):
        rows = _live(storage, game_id)
        if item_id is None:
            _check_capacity(len(rows))
        else:
            old = next((row for row in rows if row["id"] == item_id), None)
            if old is None:
                raise HTTPException(404, "Saved item not found")
            if old["kind"] != definition["kind"]:
                raise HTTPException(422, "Keep the saved item's type")
        row = {
            "game_id": game_id,
            "id": item_id or str(uuid4()),
            "kind": definition["kind"],
            "name": definition["name"],
            "definition": json.dumps(definition),
            "updated_at": updated,
            "deleted_at": None,
        }
        if _name_taken(rows, row):
            raise HTTPException(409, "That name is already used. Choose another.")
        storage.records.write("player_group_library", [row])
    return _item(row)


def remove(storage, game_id, item_id):
    storage.get_game(game_id)
    with game_lock(game_id):
        row = storage.records.one(
            "player_group_library", game_id=game_id, id=item_id, deleted_at=None
        )
        if not row:
            raise HTTPException(404, "Saved item not found")
        storage.records.write("player_group_library", [{**row, "deleted_at": timestamp()}])
    return


def restore(storage, game_id, item_id):
    storage.get_game(game_id)
    with game_lock(game_id):
        row = storage.records.one("player_group_library", game_id=game_id, id=item_id)
        if row is None:
            raise HTTPException(404, "Saved item not found")
        if row["deleted_at"] is not None:
            rows = _live(storage, game_id)
            _check_capacity(len(rows))
            if _name_taken(rows, row):
                raise HTTPException(409, "That name is now used. Rename the other item first.")
            storage.records.write("player_group_library", [{**row, "deleted_at": None}])
        return _item(row)
