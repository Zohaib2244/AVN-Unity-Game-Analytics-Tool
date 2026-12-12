"""A game's history: what changed and when, so a change in the numbers can be matched to it.

One timeline from four places:

- builds: every app version and build seen in the game's events, dated by when the server first
  received it (so it works for builds released before this existed), joined to the release
  record the editor plugin sends after a build (notes and commit subjects);
- config: every published Remote Config version with what it changed, and Remote Config being
  switched on or off;
- notes people add by hand for things outside the game (ad spend, a store feature, an outage).

`between` answers "what else changed" for a comparison of two versions.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import remote_config
from .ch.filters import Binder
from .ch.pages import exact, rows, time_text
from .models import timestamp

MIN_PLAYERS = 3  # a build seen by fewer, with no release record, is somebody's test build
MAX_ENTRIES = 300
MAX_CHANGES = 100
NOTE_KINDS = ("ads", "marketing", "store", "balance", "outage", "other")
TEST_ENVIRONMENTS = ("editor", "development")

Plain = Annotated[str, Field(max_length=64)]


def _clip(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else value


class ReleaseBody(BaseModel):
    """`POST /v1/releases` from the Unity editor plugin. Unknown fields are ignored so a newer
    plugin works against an older server; long text is cut rather than refused."""

    model_config = ConfigDict(extra="ignore")

    platform: Literal["android", "ios"]
    bundle_id: Annotated[str, Field(min_length=1, max_length=255)]
    app_version: Annotated[str, Field(min_length=1, max_length=32)]
    build: Annotated[str, Field(max_length=32)] = ""
    notes: str = ""
    changes: list[str] = Field(default_factory=list)
    commit: Plain | None = None
    branch: Annotated[str, Field(max_length=200)] | None = None
    built_at: datetime | None = None
    sdk_version: Plain | None = None
    plugin_version: Plain | None = None

    @field_validator("notes", mode="before")
    @classmethod
    def short_notes(cls, value):
        return "" if value is None else _clip(value, 4000)

    @field_validator("changes", mode="before")
    @classmethod
    def short_changes(cls, value):
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        return [_clip(item, 200) for item in value[:MAX_CHANGES] if _clip(item, 200)]


class HistoryNoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: datetime
    kind: Literal["ads", "marketing", "store", "balance", "outage", "other"] = "other"
    title: Annotated[str, Field(min_length=1, max_length=120)]
    details: Annotated[str, Field(max_length=2000)] = ""


def _utc(moment):
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def record_release(storage, game_id, body):
    """Store what a build reported; the same version and build again replaces it."""
    game_id = str(game_id)
    now = timestamp()
    existing = storage.records.one(
        "releases", game_id=game_id, app_version=body.app_version, build=body.build
    )
    release_id = existing["release_id"] if existing else str(uuid4())
    storage.records.write(
        "releases",
        [
            {
                "game_id": game_id,
                "app_version": body.app_version,
                "build": body.build,
                "release_id": release_id,
                "notes": body.notes,
                "changes": json.dumps(body.changes),
                "commit_hash": body.commit,
                "branch": body.branch,
                "built_at": timestamp(_utc(body.built_at)) if body.built_at else now,
                "sdk_version": body.sdk_version,
                "plugin_version": body.plugin_version,
                "received_at": existing["received_at"] if existing else now,
                "updated_at": now,
            }
        ],
    )
    return {"ok": True, "release_id": release_id, "updated": existing is not None}


def add_note(storage, game_id, body, actor):
    row = {
        "game_id": str(game_id),
        "id": str(uuid4()),
        "at": timestamp(_utc(body.at)),
        "kind": body.kind,
        "title": body.title,
        "details": body.details,
        "actor": actor,
        "created_at": timestamp(),
    }
    storage.records.write("history_notes", [row])
    return _note(row)


def note(storage, game_id, note_id):
    row = storage.records.one("history_notes", game_id=str(game_id), id=str(note_id))
    if row is None:
        raise HTTPException(404, "Note not found")
    return row


def delete_note(storage, game_id, note_id):
    row = note(storage, game_id, note_id)
    storage.records.write("history_notes", [{**row, "game_id": str(game_id)}], deleted=True)


def _note(row):
    return {
        "type": "note",
        "at": row["at"],
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "details": row["details"],
        "actor": row["actor"],
    }


def builds_seen(clickhouse, game_id):
    """Every version and build the game's players have run, by when it was first received."""
    b = Binder()
    found = rows(
        exact(clickhouse),
        f"""SELECT events.app_version AS app_version, events.build AS build,
                   uniqExactIf(events.player, events.player != '') AS players,
                   min(events.server_time) AS first_seen, max(events.server_time) AS last_seen
            FROM events
            WHERE events.game_id = {b.game(game_id)} AND events.app_version != ''
              AND lower(coalesce(events.environment, '')) NOT IN {b.texts(TEST_ENVIRONMENTS)}
              AND lower(events.platform) NOT LIKE '%editor%'
            GROUP BY app_version, build""",
        b.values,
    )
    for row in found:
        row["first_seen"] = time_text(row["first_seen"])
        row["last_seen"] = time_text(row["last_seen"])
    return found


def _release_entry(seen, record):
    entry = {
        "type": "build",
        "app_version": seen["app_version"] if seen else record["app_version"],
        "build": seen["build"] if seen else record["build"],
        "at": seen["first_seen"] if seen else record["built_at"],
        "players": seen["players"] if seen else 0,
        "last_seen": seen["last_seen"] if seen else None,
        "notes": None,
        "changes": [],
        "built_at": None,
    }
    if record:
        entry.update(
            notes=record["notes"],
            changes=json.loads(record["changes"]),
            built_at=record["built_at"],
            commit=record["commit_hash"],
            branch=record["branch"],
        )
    return entry


def build_entries(clickhouse, storage, game_id):
    records = {
        (row["app_version"], row["build"]): row
        for row in storage.records.rows("releases", game_id=str(game_id))
    }
    entries, quiet = [], 0
    for seen in builds_seen(clickhouse, game_id):
        record = records.pop((seen["app_version"], seen["build"]), None)
        if record is None and seen["players"] < MIN_PLAYERS:
            quiet += 1
            continue
        entries.append(_release_entry(seen, record))
    entries += [_release_entry(None, record) for record in records.values()]
    return entries, quiet


def config_entries(storage, game_id):
    found = storage.records.query(
        "SELECT version, snapshot, published_at, actor, note FROM rc_versions "
        "WHERE game_id = %s ORDER BY version DESC LIMIT %s",
        [str(game_id), MAX_ENTRIES + 1],
    )
    found.reverse()
    entries, before = [], None
    for row in found:
        snapshot = json.loads(row["snapshot"])
        changes = remote_config.diff((before or {}).get("config"), snapshot["config"])
        paused = bool(snapshot["settings"].get("kill"))
        was_paused = bool((before or {}).get("settings", {}).get("kill"))
        # A new version that only changed how often games ask is not part of the history.
        if changes or paused != was_paused:
            entry = {
                "type": "config",
                "at": row["published_at"],
                "version": row["version"],
                "actor": row["actor"],
                "note": row["note"],
                "changes": changes,
            }
            if paused != was_paused:
                entry["paused"] = paused
            entries.append(entry)
        before = snapshot
    for row in remote_config.audit_log(storage, game_id, limit=50, target="remote_config"):
        if row["action"] in ("feature.on", "feature.off"):
            entries.append(
                {
                    "type": "feature",
                    "at": row["at"],
                    "on": row["action"] == "feature.on",
                    "actor": row["actor"],
                }
            )
    return entries


def _moment(text):
    return datetime.fromisoformat(text)


def entries(clickhouse, storage, game_id):
    """Every entry, newest first, and how many test-sized builds were left out."""
    found, quiet = build_entries(clickhouse, storage, game_id)
    found += config_entries(storage, game_id)
    found += [_note(row) for row in storage.records.rows("history_notes", game_id=str(game_id))]
    found.sort(key=lambda entry: _moment(entry["at"]), reverse=True)
    return found, quiet


def timeline(clickhouse, storage, game_id, start=None, end=None):
    """The history page and the get_history tool."""
    found, quiet = entries(clickhouse, storage, game_id)
    if start:
        found = [entry for entry in found if _moment(entry["at"]) >= _moment(start)]
    if end:
        found = [entry for entry in found if _moment(entry["at"]) < _moment(end)]
    return {
        "entries": found[:MAX_ENTRIES],
        "more": max(0, len(found) - MAX_ENTRIES),
        "small_builds_left_out": quiet,
    }


def between(clickhouse, storage, game_id, first, second):
    """What changed between the day players first had one version and the day they first had
    the other: the other builds, config versions and notes a comparison of the two also sees."""
    found, _ = entries(clickhouse, storage, game_id)
    starts = {}
    for entry in found:
        if entry["type"] == "build" and entry["app_version"] in (first, second):
            moment = _moment(entry["at"])
            version = entry["app_version"]
            starts[version] = min(moment, starts.get(version, moment))
    if len(starts) < 2:
        return None
    low, high = sorted(starts.values())
    # A change made just after the newer build went out still lands in its numbers.
    high += timedelta(days=1)
    inside = [
        entry
        for entry in found
        if low < _moment(entry["at"]) <= high and entry["type"] != "feature"
    ]
    notes = [
        {
            "version": entry["app_version"],
            "build": entry["build"],
            "notes": entry["notes"],
            "changes": entry["changes"],
        }
        for entry in found
        if entry["type"] == "build" and entry["app_version"] in (first, second) and entry["notes"]
    ]
    other = [entry for entry in inside if entry["type"] != "build"]
    answer = {
        "from": timestamp(low),
        "to": timestamp(high),
        "release_notes": notes,
        "also_changed": other,
    }
    if other:
        answer["caution"] = (
            "Config or other things changed in the same period, so a difference between the "
            "two versions may not come from the build alone."
        )
    return answer
