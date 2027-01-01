"""A game's history: what changed and when, so a change in the numbers can be matched to it.

The timeline combines four sources.

- Builds are dated by the server's first receipt of events and joined to release notes and commit
  subjects sent by the editor plugin.
- Remote Config history records published changes and when the feature was switched on or off.
- Dictionary edits are grouped by UTC day, actor and action.
- Team notes record things outside the game, such as ad spend, a store feature or an outage.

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
from .ch.pages import rows, time_text
from .ch.pages.game_info import build_event_changes, builds_seen
from .models import timestamp

MIN_PLAYERS = 3  # a build seen by fewer, with no release record, is somebody's test build
MAX_ENTRIES = 300
MAX_CHANGES = 100
NOTE_KINDS = ("finding", "decision", "ads", "marketing", "store", "balance", "outage", "other")
DICTIONARY_ACTIONS = {
    "dictionary.set": "edited",
    "dictionary.delete": "removed",
    "dictionary.confirm": "confirmed",
    "dictionary.mapping": "mapped",
    "dictionary.import": "imported",
    "dictionary.import_undo": "import_undone",
}
MAX_DICTIONARY_NAMES = 20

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
    kind: Literal[
        "finding", "decision", "ads", "marketing", "store", "balance", "outage", "other"
    ] = "other"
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


def build_entries(clickhouse, storage, game_id, *, event_changes=False):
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
    if event_changes:
        received = sorted(
            entries, key=lambda entry: (_moment(entry["at"]), entry["app_version"], entry["build"])
        )
        build_event_changes(clickhouse, game_id, received)
    entries += [_release_entry(None, record) for record in records.values()]
    return entries, quiet


def config_entries(storage, game_id):
    found = storage.records.query(
        "SELECT version, snapshot, published_at, actor, note FROM rc_versions "
        "WHERE game_id = %s ORDER BY version DESC LIMIT %s",
        [str(game_id), MAX_ENTRIES + 1],
    )
    found.reverse()
    # A published version keeps only a test's id; the history names it.
    names = {
        row["id"]: row["name"] for row in storage.records.rows("experiments", game_id=str(game_id))
    }
    entries, before = [], None
    for row in found:
        snapshot = json.loads(row["snapshot"])
        changes = remote_config.diff((before or {}).get("config"), snapshot["config"])
        previous_tests = {test["id"]: test for test in (before or {}).get("experiments", [])}
        current_tests = {test["id"]: test for test in snapshot.get("experiments", [])}
        for test_id, test in current_tests.items():
            previous = previous_tests.get(test_id)
            if previous is None:
                changes.append({"what": "test started", "key": test_id})
            elif previous["enrol"] != test["enrol"]:
                action = "test paused" if test["enrol"] == "none" else "test resumed"
                if test.get("finishing"):
                    action = "test finishing"
                changes.append({"what": action, "key": test_id})
            elif previous["variants"] != test["variants"]:
                changes.append({"what": "test weights changed", "key": test_id})
        for test_id in previous_tests.keys() - current_tests.keys():
            changes.append({"what": "test ended", "key": test_id})
        for change in changes:
            if change["what"].startswith("test "):
                change["name"] = names.get(change["key"])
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


def dictionary_entries(clickhouse, game_id):
    b = Binder()
    found = rows(
        clickhouse,
        f"""SELECT actor, action, max(latest) AS at, countIf(name != '') AS total,
                   groupArraySortedIf({MAX_DICTIONARY_NAMES})(name, name != '') AS names
            FROM (
                SELECT toDate(at, 'UTC') AS day, actor, action, max(at) AS latest,
                       if(action IN ('dictionary.import', 'dictionary.import_undo'), '', detail)
                         AS name
                FROM audit_log
                WHERE game_id = {b.text(game_id)} AND action IN {b.texts(DICTIONARY_ACTIONS)}
                GROUP BY day, actor, action, name
            )
            GROUP BY day, actor, action""",
        b.values,
    )
    return [
        {
            "type": "dictionary",
            "at": time_text(row["at"]),
            "actor": row["actor"],
            "action": DICTIONARY_ACTIONS[row["action"]],
            "names": row["names"],
            "more": row["total"] - len(row["names"]),
        }
        for row in found
    ]


def _moment(text):
    return datetime.fromisoformat(text)


def entries(clickhouse, storage, game_id, *, timeline=False):
    """Every entry, newest first, and how many test-sized builds were left out."""
    found, quiet = build_entries(clickhouse, storage, game_id, event_changes=timeline)
    found += config_entries(storage, game_id)
    if timeline:
        found += dictionary_entries(clickhouse, game_id)
    found += [_note(row) for row in storage.records.rows("history_notes", game_id=str(game_id))]
    found.sort(key=lambda entry: _moment(entry["at"]), reverse=True)
    return found, quiet


def timeline(clickhouse, storage, game_id, start=None, end=None):
    """The history page and the get_history tool."""
    found, quiet = entries(clickhouse, storage, game_id, timeline=True)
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
