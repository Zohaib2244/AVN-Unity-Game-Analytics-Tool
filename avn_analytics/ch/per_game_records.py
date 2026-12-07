"""ClickHouse settings consumed by both event query paths."""

import json

from fastapi import HTTPException

from .. import avn_events_standard
from ..models import EventDefinition, timestamp
from .records import game_lock


def dictionary_row(game_id, name, definition, previous, drafts):
    """Keep the draft attribution for text that the edit did not change."""
    fields = dict(drafts)
    if (previous.get("description") or "") != definition.description:
        fields.pop("description", None)
    for key, text in previous.get("params", {}).items():
        if definition.params.get(key) != text:
            fields.pop(f"param:{key}", None)
    return {
        "game_id": game_id,
        "name": name,
        "definition": definition.model_dump_json(),
        "drafts": json.dumps(fields),
    }


def write_definition(storage, game_id, name, definition):
    with game_lock(game_id):
        old = storage.records.one("dictionary", game_id=game_id, name=name) or {}
        row = dictionary_row(
            game_id,
            name,
            definition,
            json.loads(old.get("definition", "{}")),
            json.loads(old.get("drafts", "{}")),
        )
        storage.records.write("dictionary", [row])


def confirm_definition(storage, game_id, name):
    with game_lock(game_id):
        row = storage.records.one("dictionary", game_id=game_id, name=name)
        count = len(json.loads(row["drafts"])) if row else 0
        if count:
            storage.records.write("dictionary", [{**row, "drafts": "{}"}])
        return count


def tombstone(storage, table, game_id, *, detail, **key):
    with game_lock(game_id):
        row = storage.records.one(table, game_id=game_id, **key)
        if row is None:
            raise HTTPException(404, detail)
        storage.records.write(table, [row], deleted=True)


def map_standard_levels(storage, game_id):
    if game_id in storage._levels_mapped:
        return
    step = "level_mappings"
    with game_lock(game_id):
        if storage.records.one("standard_setup", game_id=game_id, step=step):
            storage._levels_mapped.add(game_id)
            return
        name = avn_events_standard.LEVEL_EVENT
        if storage.settings.events_store == "clickhouse":
            found = storage.records.query(
                """SELECT 1 FROM events FINAL WHERE game_id = %s AND name = %s
                   AND mapContains(params, 'STATE') AND mapContains(params, 'LEVEL_NUMBER')
                   LIMIT 1""",
                [game_id, name],
            )
        else:
            with storage.connect(storage.game_path(game_id), record_views=False) as connection:
                found = connection.execute(
                    """SELECT 1 FROM events WHERE name = ?
                       AND json_type(payload, '$.params.STATE') IS NOT NULL
                       AND json_type(payload, '$.params.LEVEL_NUMBER') IS NOT NULL LIMIT 1""",
                    (name,),
                ).fetchone()
        if not found:
            return
        definitions = {
            row["name"]: json.loads(row["definition"])
            for row in storage.records.rows("dictionary", game_id=game_id)
        }
        mapped = any(
            rule.get("action", "").startswith("level_")
            for definition in definitions.values()
            for rule in definition.get("canonical", [])
        )
        if not mapped:
            existing = definitions.get(name, {})
            definition = EventDefinition(
                **{**existing, "canonical": avn_events_standard.LEVEL_MAPPINGS}
            )
            write_definition(storage, game_id, name, definition)
        storage.records.write(
            "standard_setup", [{"game_id": game_id, "step": step, "done_at": timestamp()}]
        )
        storage._levels_mapped.add(game_id)


def install_sqlite_views(records, connection, game_id):
    """Give existing SQLite event queries a connection-local copy of ClickHouse settings."""
    connection.executescript("""
        CREATE TEMP TABLE dictionary (name TEXT PRIMARY KEY, definition TEXT NOT NULL);
        CREATE TEMP TABLE dictionary_drafts (
            name TEXT NOT NULL, field TEXT NOT NULL, batch_id TEXT NOT NULL,
            confidence TEXT, source TEXT, PRIMARY KEY (name, field)
        );
        CREATE TEMP TABLE environment_fixes (
            id INTEGER PRIMARY KEY, from_environment TEXT NOT NULL, to_environment TEXT NOT NULL,
            app_version TEXT, build TEXT, note TEXT NOT NULL, created_at TEXT NOT NULL
        );
    """)
    dictionary = records.rows("dictionary", game_id=game_id)
    connection.executemany(
        "INSERT INTO temp.dictionary VALUES (?, ?)",
        [(row["name"], row["definition"]) for row in dictionary],
    )
    connection.executemany(
        "INSERT INTO temp.dictionary_drafts VALUES (?, ?, ?, ?, ?)",
        [
            (row["name"], field, draft["batch_id"], draft["confidence"], draft["source"])
            for row in dictionary
            for field, draft in json.loads(row["drafts"]).items()
        ],
    )
    fixes = records.rows("environment_fixes", game_id=game_id)
    columns = (
        "id",
        "from_environment",
        "to_environment",
        "app_version",
        "build",
        "note",
        "created_at",
    )
    connection.executemany(
        "INSERT INTO temp.environment_fixes VALUES (?, ?, ?, ?, ?, ?, ?)",
        [tuple(row[key] for key in columns) for row in fixes],
    )
    connection.commit()
