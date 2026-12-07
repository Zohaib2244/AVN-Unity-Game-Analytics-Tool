"""Named timeline highlights shared by the people with access to a game."""

import json
from uuid import uuid4

from fastapi import HTTPException

from .ch.per_game_records import tombstone
from .ch.records import game_lock, nocase
from .models import timestamp

MAX_SAVED_HIGHLIGHTS = 100


def list_rules(storage, game_id):
    storage.get_game(game_id)
    rows = storage.records.rows("highlight_rules", game_id=game_id)
    return [
        {"id": row["id"], **json.loads(row["definition"]), "updated_at": row["updated_at"]}
        for row in sorted(rows, key=lambda row: (nocase(row["name"]), row["id"]))
    ]


def save_rule(storage, game_id, rule_id, definition):
    storage.get_game(game_id)
    definition = {**definition, "name": definition["name"].strip()}
    if not definition["name"]:
        raise HTTPException(422, "Give the saved rule a name")
    updated_at = timestamp()
    with game_lock(game_id):
        rows = storage.records.rows("highlight_rules", game_id=game_id)
        if rule_id is not None and not any(row["id"] == rule_id for row in rows):
            raise HTTPException(404, "Saved highlight not found")
        if rule_id is None and len(rows) >= MAX_SAVED_HIGHLIGHTS:
            raise HTTPException(400, "Use at most 100 saved highlights per game")
        if any(
            row["id"] != rule_id and nocase(row["name"]) == nocase(definition["name"])
            for row in rows
        ):
            raise HTTPException(409, "A saved highlight already has that name. Choose another.")
        rule_id = rule_id or str(uuid4())
        storage.records.write(
            "highlight_rules",
            [
                {
                    "game_id": game_id,
                    "id": rule_id,
                    "name": definition["name"],
                    "definition": json.dumps(definition),
                    "updated_at": updated_at,
                }
            ],
        )
    return {"id": rule_id, **definition, "updated_at": updated_at}


def delete_rule(storage, game_id, rule_id):
    storage.get_game(game_id)
    return tombstone(
        storage, "highlight_rules", game_id, id=rule_id, detail="Saved highlight not found"
    )
