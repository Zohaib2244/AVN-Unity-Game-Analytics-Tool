"""What a game's team (people and their agents) wants to remember and do next.

Findings and decisions are history notes (releases.py), so they sit on the timeline beside the
builds and config changes they are about. This module keeps the other half: the changes lined up
for the next build, which stay listed until someone marks them done or dropped.
"""

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .ch.records import game_lock
from .models import timestamp

MAX_OPEN = 200
MAX_CLOSED_SHOWN = 100

Title = Annotated[str, Field(min_length=1, max_length=160)]
Why = Annotated[str, Field(max_length=2000)]
Version = Annotated[str, Field(max_length=32)]
Status = Literal["open", "done", "dropped"]


class NextBuildIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: Title
    why: Why = ""


class NextBuildChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: Title | None = None
    why: Why | None = None
    status: Status | None = None
    version: Version | None = None


def _item(row):
    return {
        key: row[key]
        for key in (
            "id",
            "title",
            "why",
            "status",
            "version",
            "actor",
            "created_at",
            "updated_at",
        )
    }


def _rows(storage, game_id):
    return storage.records.rows("next_build", game_id=str(game_id))


def next_build(storage, game_id):
    """Open items first in the order they were added, then what was lately finished or dropped."""
    rows = _rows(storage, game_id)
    waiting = sorted(
        (row for row in rows if row["status"] == "open"), key=lambda row: row["created_at"]
    )
    closed = sorted(
        (row for row in rows if row["status"] != "open"),
        key=lambda row: row["updated_at"],
        reverse=True,
    )
    return {
        "open": [_item(row) for row in waiting],
        "closed": [_item(row) for row in closed[:MAX_CLOSED_SHOWN]],
        "more_closed": max(0, len(closed) - MAX_CLOSED_SHOWN),
    }


def add_item(storage, game_id, body, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        if sum(row["status"] == "open" for row in _rows(storage, game_id)) >= MAX_OPEN:
            raise HTTPException(409, f"Finish or drop some first: {MAX_OPEN} are already waiting")
        now = timestamp()
        row = {
            "game_id": game_id,
            "id": str(uuid4()),
            "title": body.title,
            "why": body.why,
            "status": "open",
            "version": "",
            "actor": actor,
            "created_at": now,
            "updated_at": now,
        }
        storage.records.write("next_build", [row])
        return _item(row)


def item(storage, game_id, item_id):
    row = storage.records.one("next_build", game_id=str(game_id), id=str(item_id))
    if row is None:
        raise HTTPException(404, "That item doesn't exist")
    return row


def change_item(storage, game_id, item_id, body):
    game_id = str(game_id)
    with game_lock(game_id):
        row = item(storage, game_id, item_id)
        changed = {
            **row,
            **body.model_dump(exclude_none=True),
            "game_id": game_id,
            "updated_at": timestamp(),
        }
        storage.records.write("next_build", [changed])
        return _item(changed)


def delete_item(storage, game_id, item_id):
    row = item(storage, game_id, item_id)
    storage.records.write("next_build", [{**row, "game_id": str(game_id)}], deleted=True)
