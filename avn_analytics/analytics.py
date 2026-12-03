"""Analytics facts: the plain values every dashboard count needs, stored once per event.

Each game's database keeps its raw events exactly as they arrived (`events`, the whole envelope
as JSON in `payload`). Reading a value out of that JSON for every event on every page is what
made the dashboards slow, so this module keeps derived tables next to the events. They are only
ever rebuilt from the events, never the other way round, and nothing here changes an event:

- analytics_facts: one row per event with the values the dashboards read (who, which session,
  version, build, country, platform, the environment the event declared, its parameters). A
  trigger on `events` writes the row in the same transaction as the event, so every event stored
  from now on has its facts, whichever version of the app stored it. Events stored before the
  trigger existed are copied by step(), a few thousand per short transaction.
- analytics_meta: the layout of these tables, and how far backfill and verification have got.

The facts hold only what the event itself said. The environment its session reported, the
environment fixes and the event dictionary are applied when facts are read, so a late
session_start, a new fix or a mapping edit changes old answers at once. Dashboards read the facts
only once every event is covered and the copied values have been checked (`ready`); until then
they read the raw events. See docs/analytics-pipeline.md.

Times (layout 2). An event's client and server times are kept as whole microseconds since the
Unix epoch (`client_us`, `server_us`), which is what ranges and per-player order use, and
`client_ts` / `server_ts` are virtual columns that turn them back into exactly the text
models.timestamp() wrote. A stored time that isn't in that form (raw data is authoritative, so an
odd one is kept as it is) is stored as its text instead; the virtual column then passes the text
through, and the game is marked `irregular_times` so readers compare times as text (exact, just
without the integer index).

Changing the layout (SCHEMA_VERSION) never rebuilds anything at startup. install() only creates
an empty `analytics_facts_next` in the new layout with a trigger that fills it with every new
event, and the analytics worker copies and checks the older events into it in short
transactions (migrate_step), swaps it in with one short transaction (the old table becomes
`analytics_facts_old`) and then empties the old table in chunks before dropping it. Dashboards
keep reading the old facts until the swap and the new ones after it.
"""

import argparse
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from .models import timestamp

SCHEMA_VERSION = 2  # the facts layout this release writes (meta "layout")
# What meta "schema_version" keeps saying. Releases before layout 2 drop and rebuild every
# game's facts at startup when it differs from theirs, and they can still read layout 2 (it keeps
# client_ts and server_ts), so it stays "1": rolling back can't start a rebuild at startup.
COMPATIBLE_VERSION = "1"

TABLE = "analytics_facts"
NEXT = "analytics_facts_next"  # the new layout, while it is built
OLD = "analytics_facts_old"  # the previous layout, while it is emptied

# Microseconds since the Unix epoch of the first and last times models.timestamp() can write.
FIRST_US = -62_135_596_800_000_000  # 0001-01-01T00:00:00.000000+00:00
LAST_US = 253_402_300_799_999_999  # 9999-12-31T23:59:59.999999+00:00
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fraction(value):
    return f"(({value} % 1000000 + 1000000) % 1000000)"  # floor semantics before 1970 too


def _seconds(value):
    return f"(({value} - {_fraction(value)}) / 1000000)"


def decode_sql(value):
    """SQL: microseconds since the epoch -> the text models.timestamp() writes for that time."""
    return (
        f"replace(datetime({_seconds(value)}, 'unixepoch'), ' ', 'T')"
        f" || '.' || substr(1000000 + {_fraction(value)}, 2) || '+00:00'"
    )


def encode_sql(text):
    """SQL: a stored time -> its microseconds, or the text itself when the microseconds would
    not give back exactly this text (so decoding always returns the stored value)."""
    candidate = (
        f"(unixepoch(substr({text}, 1, 19)) * 1000000 + CAST(substr({text}, 21, 6) AS INTEGER))"
    )
    return (
        f"CASE WHEN {candidate} BETWEEN {FIRST_US} AND {LAST_US}"
        f" AND {decode_sql(candidate)} = {text} THEN {candidate} ELSE {text} END"
    )


def stored_text_sql(column):
    """SQL: what a time column reads as, integer or (an irregular time) text."""
    return f"CASE WHEN typeof({column}) = 'integer' THEN {decode_sql(column)} ELSE {column} END"


def seconds_sql(column):
    """SQL: unixepoch(<the time's text>, 'subsec') from the microseconds, without making the text.

    SQLite reads the seconds as a double, adds at most 0.999 of fraction and rounds to whole
    milliseconds; this repeats exactly those steps (tests/test_facts_layout.py checks every
    fraction)."""
    seconds, fraction = _seconds(column), _fraction(column)
    minute_second = f"(({seconds} % 60 + 60) % 60)"
    return (
        f"(({seconds} - {minute_second}) * 1000 + CAST(({minute_second}"
        f" + min({fraction} / 1000000.0, 0.999)) * 1000 + 0.5 AS INTEGER)) / 1000.0"
    )


def seconds_of_us(value):
    """Python: seconds_sql(value) for integer microseconds, step by step (floor seconds and
    fraction, whole seconds within the minute as SQLite's text parse reads them, milliseconds
    rounded half up from a double), so it gives the same float."""
    seconds, fraction = divmod(value, 1_000_000)
    minute_second = seconds % 60
    milliseconds = int((minute_second + min(fraction / 1000000.0, 0.999)) * 1000 + 0.5)
    return ((seconds - minute_second) * 1000 + milliseconds) / 1000.0


def text_of_us(value):
    """Python: the text models.timestamp() writes for these microseconds."""
    return (EPOCH + timedelta(microseconds=value)).isoformat(timespec="microseconds")


def us_of_text(value):
    """Python: the microseconds of a time written by models.timestamp(), else None."""
    if not isinstance(value, str) or len(value) != 32:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.utcoffset() != timedelta(0):
        return None
    delta = moment - EPOCH
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return micros if text_of_us(micros) == value else None


def bound_us(value):
    """A range bound for the microsecond columns: the smallest stored microseconds whose text is
    at least `value`, so `client_us >= bound_us(v)` keeps exactly the times `client_ts >= v`
    keeps (and `<` likewise), whatever text `v` is. Above every time: LAST_US + 1."""
    if not isinstance(value, str):
        raise TypeError(f"a time bound must be text, not {type(value).__name__}")
    exact = us_of_text(value)
    if exact is not None:
        return exact
    low, high = FIRST_US, LAST_US + 1
    while low < high:  # text order is time order for these times: search it
        middle = (low + high) // 2
        if text_of_us(middle) >= value:
            high = middle
        else:
            low = middle + 1
    return low


# Fact column -> how it is read from an events row. The trigger and the backfill both use these,
# so facts written either way are identical. The values keep the type the JSON had.
EXTRACTED = {
    "event_id": "{row}.event_id",
    "name": "{row}.name",
    "client_us": encode_sql("{row}.client_ts"),
    "server_us": encode_sql("{row}.server_ts"),
    "user_id": "json_extract({row}.payload, '$.user_id')",
    "device_id": "json_extract({row}.payload, '$.device_id')",
    "session_id": "json_extract({row}.payload, '$.session_id')",
    "app_version": "json_extract({row}.payload, '$.app_version')",
    "build": "json_extract({row}.payload, '$.build')",
    "country": "json_extract({row}.payload, '$.country')",
    "platform": "json_extract({row}.payload, '$.platform')",
    "environment": "lower(json_extract({row}.payload, '$.environment'))",
    "params": "json_extract({row}.payload, '$.params')",
}
COLUMNS = ", ".join(EXTRACTED)
# Verification also checks what readers see: the times as text, exactly as the event has them.
CHECKED = {**EXTRACTED, "client_ts": "{row}.client_ts", "server_ts": "{row}.server_ts"}

# TODO: Remove the session-change log and both triggers after the next release's
# rollback no longer needs prepared mode. Older releases query it on current layouts.
NOW = "strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now')"  # timestamp()'s format, in SQL

SHARED = f"""
CREATE TABLE IF NOT EXISTS analytics_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS analytics_changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT ({NOW})
);
CREATE TRIGGER IF NOT EXISTS analytics_session_added AFTER INSERT ON sessions BEGIN
    INSERT INTO analytics_changes (session_id) VALUES (new.session_id);
END;
CREATE TRIGGER IF NOT EXISTS analytics_session_changed AFTER UPDATE OF environment ON sessions
WHEN old.environment IS NOT new.environment BEGIN
    INSERT INTO analytics_changes (session_id) VALUES (new.session_id);
END;
"""


def layout_tables(table):
    """The facts table (layout SCHEMA_VERSION) under this name, with its indexes. The index names
    carry the layout, so a next layout's table can be built beside this one."""
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    client_us NOT NULL,
    server_us NOT NULL,
    client_ts TEXT AS ({stored_text_sql("client_us")}) VIRTUAL,
    server_ts TEXT AS ({stored_text_sql("server_us")}) VIRTUAL,
    user_id,
    device_id,
    player AS (coalesce(user_id, device_id)) VIRTUAL,
    session_id,
    app_version,
    build,
    country,
    platform,
    environment,
    params
);
CREATE INDEX IF NOT EXISTS analytics_facts_v2_time ON {table}(client_us);
CREATE INDEX IF NOT EXISTS analytics_facts_v2_player ON {table}(player, client_us, event_id);
CREATE INDEX IF NOT EXISTS analytics_facts_v2_session ON {table}(session_id);
"""


def layout_triggers(table, prefix="", *, preserve_ids=False):
    """The triggers that fill this facts table from new events and flag irregular times
    (meta `<prefix>irregular_times`)."""
    values = ", ".join(expression.format(row="new") for expression in EXTRACTED.values())
    columns = COLUMNS
    if preserve_ids:
        columns = f"id, {columns}"
        values = f"{fact_id_floor(table)}+1, {values}"
    return f"""
CREATE TRIGGER IF NOT EXISTS {table}_from_events AFTER INSERT ON events BEGIN
    INSERT OR IGNORE INTO {table} ({columns}) VALUES ({values});
END;
CREATE TRIGGER IF NOT EXISTS {table}_irregular AFTER INSERT ON {table}
WHEN typeof(new.client_us) != 'integer' OR typeof(new.server_us) != 'integer' BEGIN
    INSERT INTO analytics_meta (key, value) VALUES ('{prefix}irregular_times', '1')
    ON CONFLICT(key) DO UPDATE SET value='1';
END;
"""


def fact_id_floor(table=TABLE):
    return (
        f"max((SELECT coalesce(max(id),0) FROM main.{table}),"
        " coalesce((SELECT CAST(value AS INTEGER) FROM analytics_meta"
        " WHERE key='archived_fact_id'),0))"
    )


def archived_fact_id(connection):
    if not _exists(connection, "analytics_meta"):
        return 0
    row = connection.execute(
        "SELECT value FROM analytics_meta WHERE key='archived_fact_id'"
    ).fetchone()
    return int(row[0]) if row else 0


def preserve_fact_ids(connection):
    """Adopt the archive-aware insert trigger before removing the first facts."""
    connection.execute(f"DROP TRIGGER IF EXISTS {TABLE}_from_events")
    connection.execute(_statements(layout_triggers(TABLE, preserve_ids=True))[0])


SCHEMA = SHARED + layout_tables(TABLE) + layout_triggers(TABLE)
# Everything here, in the order to remove it. Derived data only.
DERIVED = (
    ("TRIGGER", f"{TABLE}_from_events"),
    ("TRIGGER", f"{NEXT}_from_events"),
    ("TRIGGER", f"{TABLE}_irregular"),
    ("TRIGGER", f"{NEXT}_irregular"),
    ("TABLE", NEXT),
    ("TABLE", OLD),
    ("TABLE", TABLE),
    ("TABLE", "analytics_meta"),
)

BACKFILL_ROWS = 5000  # events copied per transaction
VERIFY_ROWS = 20000  # events or facts checked per transaction
DRAIN_ROWS = 20000  # old-layout facts removed per transaction


def read_meta(connection):
    return {row[0]: row[1] for row in connection.execute("SELECT key, value FROM analytics_meta")}


def _set(connection, **values):
    connection.executemany(
        "INSERT INTO analytics_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(key, None if value is None else str(value)) for key, value in values.items()],
    )


def _begin(connection):
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")


def _exists(connection, name, kind="table"):
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type=? AND name=?", (kind, name)
        ).fetchone()
        is not None
    )


def layout(meta):
    """The layout analytics_facts has (meta from read_meta); 0 when unknown."""
    value = meta.get("layout") or meta.get("schema_version")
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _last_event(connection):
    return connection.execute("SELECT coalesce(max(rowid), 0) FROM events").fetchone()[0]


def install(connection):
    """Create the facts tables and triggers. Always cheap, so every service can call it at startup.

    A new database gets the current layout at once, and so does an older one with nothing to
    copy. An older layout with events starts a migration instead (see the module docstring):
    nothing is copied or dropped here. Atomic with recording which events already existed, so
    every event is either copied by the backfill (it was there before) or written by the trigger
    (it arrived after). Safe when several services start at once (each waits for the lock and
    then finds the work done).
    """
    _begin(connection)
    if not _exists(connection, "analytics_meta") or not _exists(connection, TABLE):
        _require_full_history(connection)
        _create(connection)
        return
    meta = read_meta(connection)
    current = layout(meta)
    if current >= SCHEMA_VERSION:  # up to date (or a newer release's layout: leave it be)
        return
    if archived_history(connection):
        return "Facts layout migration requires a full-history restore"
    if _exists(connection, NEXT):
        if meta.get("next_layout") == str(SCHEMA_VERSION):
            return  # already migrating
        connection.execute(f"DROP TRIGGER IF EXISTS {NEXT}_from_events")
        connection.execute(f"DROP TABLE {NEXT}")  # an unfinished build of another layout
    until = _last_event(connection)
    if not until:  # nothing to copy: the new layout at once
        _create(connection)
        return
    for statement in _statements(layout_tables(NEXT) + layout_triggers(NEXT, "next_")):
        connection.execute(statement)
    _set(
        connection,
        next_layout=SCHEMA_VERSION,
        next_installed_at=timestamp(),
        next_phase="backfill",
        next_backfill_until=until,
        next_backfill_cursor=0,
        next_verify_cursor=0,
        next_verify_until=None,
        next_repaired=0,
        next_irregular_times=0,
    )


def _create(connection):
    """The current layout, empty, replacing whatever facts were there (only ever called when
    there is nothing big to drop: no facts yet, or no events)."""
    for kind, name in DERIVED:
        connection.execute(f"DROP {kind} IF EXISTS {name}")
    for statement in _statements(SCHEMA):
        connection.execute(statement)
    until = _last_event(connection)
    now = timestamp()
    _set(
        connection,
        schema_version=COMPATIBLE_VERSION,
        layout=SCHEMA_VERSION,
        installed_at=now,
        backfill_until=until,
        backfill_cursor=0,
        phase="backfill" if until else "ready",
        verify_cursor=0,
        verify_until=None,
        ready=0 if until else 1,
        ready_at=None if until else now,
        repaired=0,
        irregular_times=0,
    )


def _statements(script):
    """Split a schema script into statements, keeping each trigger body whole."""
    statements, current = [], []
    for line in script.strip().splitlines():
        current.append(line)
        text = "\n".join(current).strip()
        if sqlite3.complete_statement(text):
            statements.append(text)
            current = []
    return statements


def facts_ready(connection):
    """Whether every event has verified facts, so the dashboards may read them."""
    row = connection.execute("SELECT value FROM analytics_meta WHERE key='ready'").fetchone()
    return bool(row) and row[0] == "1"


def facts_state(connection):
    """(ready, layout, irregular_times) of analytics_facts, read in one statement."""
    meta = dict(
        connection.execute(
            "SELECT key, value FROM analytics_meta"
            " WHERE key IN ('ready', 'layout', 'schema_version', 'irregular_times')"
        ).fetchall()
    )
    return meta.get("ready") == "1", layout(meta), meta.get("irregular_times") == "1"


def time_column(connection):
    """The facts column that orders client times: client_us in this layout, else client_ts
    (an older layout, or irregular times; see the module docstring)."""
    _, current, irregular = facts_state(connection)
    return "client_us" if current == 2 and not irregular else "client_ts"


def _insert_from_events(connection, table, condition, args=()):
    values = ", ".join(expression.format(row="events") for expression in EXTRACTED.values())
    if table == TABLE and archived_fact_id(connection):
        return connection.execute(
            f"INSERT OR IGNORE INTO {table} (id, {COLUMNS})"
            f" SELECT {fact_id_floor(table)} + row_number() OVER (ORDER BY events.rowid),"
            f" {values} FROM events WHERE {condition}",
            args,
        ).rowcount
    return connection.execute(
        f"INSERT OR IGNORE INTO {table} ({COLUMNS}) SELECT {values} FROM events"
        f" WHERE {condition} ORDER BY events.rowid",
        args,
    ).rowcount


class RestoreRequired(RuntimeError):
    pass


def archived_history(connection):
    return archived_fact_id(connection) or (
        _exists(connection, "retention_events")
        and connection.execute("SELECT 1 FROM retention_events LIMIT 1").fetchone()
    )


def _require_full_history(connection):
    from . import retention

    if archived_history(connection):
        raise RestoreRequired(retention.RESTORE_REQUIRED)


def _advance(connection, meta, table, prefix, backfill_rows, verify_rows):
    """One bounded piece of backfill or verification of `table`, whose progress is kept under
    meta keys starting with `prefix`; returns True once it is complete."""

    def get(key):
        return meta[prefix + key]

    def put(**values):
        _set(connection, **{prefix + key: value for key, value in values.items()})

    phase = get("phase")
    if phase == "backfill":
        cursor, until = int(get("backfill_cursor")), int(get("backfill_until"))
        upper = min(until, cursor + backfill_rows)
        _insert_from_events(
            connection, table, "events.rowid > ? AND events.rowid <= ?", (cursor, upper)
        )
        put(backfill_cursor=upper)
        if upper >= until:
            put(phase="coverage", verify_cursor=0, verify_until=_last_event(connection))
    elif phase == "coverage":
        cursor, until = int(get("verify_cursor")), int(get("verify_until"))
        upper = min(until, cursor + verify_rows)
        added = _insert_from_events(
            connection,
            table,
            f"events.rowid > ? AND events.rowid <= ? AND NOT EXISTS (SELECT 1 FROM {table}"
            " AS fact WHERE fact.event_id = events.event_id)",
            (cursor, upper),
        )
        put(verify_cursor=upper, repaired=int(get("repaired")) + added)
        if upper >= until:
            end = connection.execute(f"SELECT coalesce(max(id), 0) FROM {table}").fetchone()
            put(phase="values", verify_cursor=0, verify_until=end[0])
    elif phase == "values":
        cursor, until = int(get("verify_cursor")), int(get("verify_until"))
        upper = min(until, cursor + verify_rows)
        differs = " OR ".join(
            f"fact.{column} IS NOT {expression.format(row='events')}"
            for column, expression in CHECKED.items()
        )
        wrong = [
            row[0]
            for row in connection.execute(
                f"SELECT fact.id FROM {table} AS fact JOIN events"
                f" ON events.event_id = fact.event_id WHERE fact.id > ? AND fact.id <= ?"
                f" AND ({differs})",
                (cursor, upper),
            )
        ]
        if wrong:  # rewrite them from their events; their new ids queue them for processing
            marks = ",".join("?" * len(wrong))
            event_ids = [
                row[0]
                for row in connection.execute(
                    f"SELECT event_id FROM {table} WHERE id IN ({marks})", wrong
                )
            ]
            connection.execute(f"DELETE FROM {table} WHERE id IN ({marks})", wrong)
            _insert_from_events(
                connection,
                table,
                f"events.event_id IN ({','.join('?' * len(event_ids))})",
                event_ids,
            )
        put(verify_cursor=upper, repaired=int(get("repaired")) + len(wrong))
        if upper >= until:
            return True
    return phase == "ready"


def step(connection, backfill_rows=BACKFILL_ROWS, verify_rows=VERIFY_ROWS, drain_rows=DRAIN_ROWS):
    """Do the next bounded piece of work in one short transaction; returns progress().

    Work goes backfill (copy older events) -> coverage (every event has facts; missing ones are
    added) -> values (each fact matches its event; a wrong one is rewritten) -> ready. Running it
    again after an interruption carries on from the stored cursors and repeats nothing. While a
    migration is under way the facts in the old layout are not worked on (the new table replaces
    them): this does the migration's next piece instead.
    """
    _begin(connection)
    if migrating(connection):
        return migrate_step(connection, backfill_rows, verify_rows, drain_rows)
    meta = read_meta(connection)
    if _advance(connection, meta, TABLE, "", backfill_rows, verify_rows) and not facts_ready(
        connection
    ):
        _set(connection, phase="ready", ready=1, ready_at=timestamp())
    return progress(connection)


def migrating(connection):
    """Whether a layout migration is building the next table or emptying the old one."""
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN (?, ?)", (NEXT, OLD)
        ).fetchone()
        is not None
    )


def pending(connection):
    """Whether step() has work to do (facts not ready, or a migration under way)."""
    return not facts_ready(connection) or migrating(connection)


def migrate_step(
    connection, backfill_rows=BACKFILL_ROWS, verify_rows=VERIFY_ROWS, drain_rows=DRAIN_ROWS
):
    """The migration's next bounded piece, in one short transaction; returns progress().

    Building the next table: backfill, coverage and values as for the facts themselves, then the
    swap. After the swap: removing a chunk of the old table, and dropping it once empty.
    """
    _begin(connection)
    if _exists(connection, OLD):
        # Rows go in id order; each chunk is one short transaction, so no single commit frees
        # the whole table's pages at once.
        removed = connection.execute(
            f"DELETE FROM {OLD} WHERE id IN (SELECT id FROM {OLD} ORDER BY id LIMIT ?)",
            (drain_rows,),
        ).rowcount
        if removed < drain_rows and not connection.execute(f"SELECT 1 FROM {OLD}").fetchone():
            connection.execute(f"DROP TABLE {OLD}")
        return progress(connection)
    if not _exists(connection, NEXT):
        return progress(connection)
    meta = read_meta(connection)
    if meta.get("next_phase") == "swap":
        _swap(connection, meta)
    elif _advance(connection, meta, NEXT, "next_", backfill_rows, verify_rows):
        _set(connection, next_phase="swap")
    return progress(connection)


def _swap(connection, meta):
    """Put the finished next table in place of the facts, in the caller's transaction.

    ALTER TABLE ... RENAME rewrites every trigger body that names the renamed table and moves
    the triggers on it along with it, so every trigger that names either table is dropped first
    and the current layout's are created again afterwards: new events then go to the new table
    only. This also drops every registered summary's DELETE/UPDATE triggers. The missing
    triggers and the new installed_at/ready_at invalidate their cursors (summaries.py).
    """
    triggers = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
            " AND (tbl_name IN (?, ?) OR name IN (?, ?))",
            (TABLE, NEXT, f"{TABLE}_from_events", f"{NEXT}_from_events"),
        )
    ]
    for name in triggers:
        connection.execute(f'DROP TRIGGER "{name}"')
    old_until = connection.execute(f"SELECT coalesce(max(id), 0) FROM {TABLE}").fetchone()[0]
    connection.execute(f"ALTER TABLE {TABLE} RENAME TO {OLD}")
    connection.execute(f"ALTER TABLE {NEXT} RENAME TO {TABLE}")
    for statement in _statements(layout_triggers(TABLE)):
        connection.execute(statement)
    now = timestamp()
    _set(
        connection,
        schema_version=COMPATIBLE_VERSION,
        layout=meta["next_layout"],
        installed_at=now,
        backfill_until=meta["next_backfill_until"],
        backfill_cursor=meta["next_backfill_cursor"],
        phase="ready",
        verify_cursor=meta["next_verify_cursor"],
        verify_until=meta["next_verify_until"],
        ready=1,
        ready_at=now,
        repaired=meta["next_repaired"],
        irregular_times=meta.get("next_irregular_times") or 0,
        migrated_at=now,
        old_until=old_until,
    )
    connection.execute("DELETE FROM analytics_meta WHERE key LIKE 'next\\_%' ESCAPE '\\'")


def delete_facts(connection, condition, args=()):
    """Remove facts by event (condition on event_id), from the new layout's table too while one
    is being built. In the caller's transaction."""
    for table in (TABLE, NEXT):
        if _exists(connection, table):
            connection.execute(f"DELETE FROM {table} WHERE {condition}", args)


def audit(connection):
    """Start the checks again if any event lacks facts (cheap: compares two counts)."""
    # Both counts must see the same snapshot. Ingest can commit between two SELECTs,
    # making complete facts look incomplete and unnecessarily disabling the fast read path.
    events, facts = connection.execute(
        "SELECT (SELECT count(*) FROM events), (SELECT count(*) FROM analytics_facts)"
    ).fetchone()
    if events == facts:
        return False
    _begin(connection)
    end = _last_event(connection)
    _set(connection, phase="coverage", verify_cursor=0, verify_until=end, ready=0, ready_at=None)
    return True


def _phase_progress(meta, prefix=""):
    phase = meta.get(prefix + "phase")
    if phase == "backfill":
        return int(meta[prefix + "backfill_cursor"]), int(meta[prefix + "backfill_until"])
    if phase in ("coverage", "values"):
        return int(meta[prefix + "verify_cursor"]), int(meta[prefix + "verify_until"] or 0)
    return 0, 0


def progress(connection):
    meta = read_meta(connection)
    done, total = _phase_progress(meta)
    migration = None
    if _exists(connection, OLD):
        # Removed in id order: everything below the first id left is done.
        first = connection.execute(f"SELECT min(id) FROM {OLD}").fetchone()[0]
        total = int(meta.get("old_until") or 0)
        done = min(total, first - 1) if first is not None else total
        migration = {"phase": "drain", "layout": layout(meta), "done": done, "total": total}
    elif _exists(connection, NEXT):
        next_done, next_total = _phase_progress(meta, "next_")
        migration = {
            "phase": meta.get("next_phase"),
            "layout": int(meta.get("next_layout") or 0),
            "done": next_done,
            "total": next_total,
            "repaired": int(meta.get("next_repaired") or 0),
            "started_at": meta.get("next_installed_at"),
        }
    return {
        "phase": meta["phase"],
        "ready": meta.get("ready") == "1",
        "done": done,
        "total": total,
        "repaired": int(meta.get("repaired") or 0),
        "installed_at": meta.get("installed_at"),
        "ready_at": meta.get("ready_at"),
        "layout": layout(meta),
        "migration": migration,
    }


def prepare_all(storage, game_id, *, dry_run=False):
    """Backfill and verify one game, and finish any layout migration (the command line's job;
    normally the worker's)."""
    with storage.connect(storage.game_path(game_id)) as connection:
        state = progress(connection)
        if dry_run:
            missing = connection.execute(
                "SELECT count(*) FROM events WHERE NOT EXISTS (SELECT 1 FROM analytics_facts"
                " AS fact WHERE fact.event_id = events.event_id)"
            ).fetchone()[0]
            return {**state, "events_without_facts": missing}
        busy = pending(connection)
    while busy:
        with storage.connect(storage.game_path(game_id)) as connection:
            state = step(connection)
        with storage.connect(storage.game_path(game_id)) as connection:
            busy = pending(connection)
    return state


def main(arguments=None):
    """python -m avn_analytics.analytics status|prepare [--game ID] [--dry-run]"""
    from .config import Settings
    from .storage import Storage

    parser = argparse.ArgumentParser(prog="python -m avn_analytics.analytics")
    parser.add_argument("command", choices=("status", "prepare"))
    parser.add_argument("--game", help="one game's id (default: every game)")
    parser.add_argument("--dry-run", action="store_true", help="count, change nothing")
    options = parser.parse_args(arguments)

    class ReadOnlyStorage(Storage):
        @contextmanager
        def connect(self, path):
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA query_only=ON")
                yield connection
            finally:
                connection.close()

    report_only = options.command == "status" or options.dry_run
    storage = (ReadOnlyStorage if report_only else Storage)(Settings.from_env())
    if report_only:
        if not (storage.root / "registry.sqlite3").is_file():
            print(
                "Registry not found; status/dry-run does not create an installation",
                file=sys.stderr,
            )
            return 1
    else:
        storage.initialize()
    games = [game for game in storage.list_games() if options.game in (None, game["id"])]
    for game in games:
        if report_only:
            with storage.connect(storage.game_path(game["id"])) as connection:
                installed = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='analytics_meta'"
                ).fetchone()
                if installed:
                    result = prepare_all(storage, game["id"], dry_run=True)
                else:
                    total = connection.execute("SELECT count(*) FROM events").fetchone()[0]
                    result = {
                        "phase": "not_installed",
                        "ready": False,
                        "done": 0,
                        "total": total,
                        "events_without_facts": total,
                    }
        else:
            result = prepare_all(storage, game["id"])
        print(json.dumps({"game": game["id"], "name": game["name"], **result}))
    return 0 if games or options.game is None else 1


if __name__ == "__main__":
    sys.exit(main())
