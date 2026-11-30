"""Per-hour activity totals beside the analytics facts, so range pages stop reading every event.

Overview, the filter menus, Events and the Games list count events, distinct players, sessions
and session starts over a date range, split by day and by the filter dimensions. Counting those
from the facts reads every event of the range on every request, so they slowed down with the
number of events rather than with the number of days.

This keeps one row per (hour, event name, session, player, app version, build, country,
platform, reported environment) with its event count and its first and last client time: about
one row per session, hour and event name instead of one per event. Every one of those counts can
be added up from these rows exactly:

- events: the sum of `events`; distinct players and sessions: the distinct values of the rows;
- the day an event falls on: its hour's day, for any whole-hour timezone offset;
- when a session began: the smallest `first_ts`, which is the event's own time.

So a read gives the same answer as counting the facts, as long as the range starts and ends on
whole hours, the day offset is whole hours and no player segment is asked for (scope_events
checks this and reads the facts otherwise). The environment is not kept resolved: it is worked
out at read time from the event's own value, its session and the environment fixes, as for the
facts, so changing a session's environment or adding a fix needs nothing rebuilt here.

Each row also keeps whether any of its events had a user_id and the highest numeric LEVEL_NUMBER
they sent, which the Players page lists per player.

Beside the hours, `activity_sessions` keeps one row per (session, player): how many of the
session's facts there are and what session_state.SessionState makes of all of them, as far as a
length and a status need (`seconds` does not depend on the time of the read; the status does, so
the inputs of SessionState.outcome are kept, never the status). When facts are added to a session,
its row is worked out again from all its facts, so a late event just redoes that session. A read
uses a kept row only for a session all of whose events it counts (insights._player_rollup);
anything else is worked out from the session's facts as before.

Like event_stats.py, rows are added by facts `id` in short transactions (the worker does the large
backlogs) and a read adds the facts newer than them live, so answers are always exact. A deleted
or changed fact, or rebuilt facts, empties the totals and they are built again. Derived only:
nothing here reads or changes raw events.
"""

import logging
import sqlite3
from datetime import UTC, datetime

from . import analytics, session_state

log = logging.getLogger(__name__)

VERSION = 2
CHUNK_ROWS = 20_000  # facts added per short write transaction
REFRESH_ROWS = 100_000  # at most this many per request; the rest is counted live this time
CATCH_UP_ROWS = 20_000  # further behind than this, the analytics worker catches up (catch_up)
WORKER_ROWS = 200_000  # facts the worker adds per turn

# The highest LEVEL_NUMBER of a row's events, when they send it as a number (as the Players page).
LEVEL = (
    "max(CASE WHEN json_type(params, '$.LEVEL_NUMBER') IN ('integer', 'real')"
    " THEN json_extract(params, '$.LEVEL_NUMBER') END)"
)
# The hour an event falls in, written like every stored timestamp (models.timestamp), so it
# compares with range bounds as the event's own time does when the bounds are whole hours.
HOUR = "strftime('%Y-%m-%dT%H:00:00.000000+00:00', client_ts)"
KEY = (
    "name",
    "session_id",
    "player",
    "app_version",
    "build",
    "country",
    "platform",
    "environment",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS activity_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS activity_hours (
    client_ts TEXT NOT NULL,
    name TEXT NOT NULL,
    session_id,
    player,
    app_version,
    build,
    country,
    platform,
    environment,
    events INTEGER NOT NULL,
    first_ts TEXT NOT NULL,
    last_ts TEXT NOT NULL,
    user_ids INTEGER NOT NULL,
    level
);
CREATE INDEX IF NOT EXISTS activity_hours_time ON activity_hours(client_ts);
CREATE TABLE IF NOT EXISTS activity_sessions (
    session_id NOT NULL,
    player NOT NULL,
    events INTEGER NOT NULL,
    seconds REAL NOT NULL,
    has_end INTEGER NOT NULL,
    end_reason,
    ended_last INTEGER NOT NULL,
    received TEXT NOT NULL,
    timeout NOT NULL,
    PRIMARY KEY (session_id, player)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS activity_fact_deleted AFTER DELETE ON analytics_facts BEGIN
    INSERT INTO activity_meta (key, value) VALUES ('stale', '1')
    ON CONFLICT(key) DO UPDATE SET value='1';
END;
CREATE TRIGGER IF NOT EXISTS activity_fact_changed AFTER UPDATE ON analytics_facts BEGIN
    INSERT INTO activity_meta (key, value) VALUES ('stale', '1')
    ON CONFLICT(key) DO UPDATE SET value='1';
END;
"""
DERIVED = (
    ("TRIGGER", "activity_fact_deleted"),
    ("TRIGGER", "activity_fact_changed"),
    ("TABLE", "activity_hours"),
    ("TABLE", "activity_sessions"),
    ("TABLE", "activity_meta"),
)
TRIGGERS = ("activity_fact_deleted", "activity_fact_changed")


def _meta(connection):
    try:
        return {
            row[0]: row[1] for row in connection.execute("SELECT key, value FROM activity_meta")
        }
    except sqlite3.OperationalError:
        return {}


def _set(connection, **values):
    connection.executemany(
        "INSERT INTO activity_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(key, None if value is None else str(value)) for key, value in values.items()],
    )


def _has_triggers(connection):
    # Rebuilt facts drop the triggers on them; then the totals must be rebuilt too.
    marks = ",".join("?" for _ in TRIGGERS)
    found = connection.execute(
        f"SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name IN ({marks})", TRIGGERS
    ).fetchone()[0]
    return found == len(TRIGGERS)


def install(connection):
    """Create the tables (empty: refresh() fills them). Needs the facts tables to exist."""
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='analytics_facts'"
    ).fetchone():
        return
    meta = _meta(connection)
    if meta and meta.get("version") == str(VERSION) and _has_triggers(connection):
        return
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    for kind, name in DERIVED:
        connection.execute(f"DROP {kind} IF EXISTS {name}")
    for statement in analytics._statements(SCHEMA):
        connection.execute(statement)
    facts_installed_at = analytics.read_meta(connection).get("installed_at")
    _set(connection, version=VERSION, through=0, stale=0, facts_installed_at=facts_installed_at)


def _usable(connection, meta):
    """Stored rows still describe facts 1..through (nothing deleted, changed or rebuilt)."""
    facts = analytics.read_meta(connection)
    return (
        meta.get("version") == str(VERSION)
        and meta.get("stale") != "1"
        and meta.get("facts_installed_at") == facts.get("installed_at")
        and _has_triggers(connection)
    )


def _reset(connection):
    connection.execute("DELETE FROM activity_hours")
    connection.execute("DELETE FROM activity_sessions")
    facts = analytics.read_meta(connection)
    _set(connection, through=0, stale=0, facts_installed_at=facts.get("installed_at"))


def _add(connection, low_id, high_id):
    """Add facts low_id < id <= high_id (inside the caller's transaction).

    Rows are appended, never merged: a key that spans two chunks has two rows, which every read
    adds up anyway. GROUP BY puts NULLs together, as the reads' DISTINCT and GROUP BY do.
    """
    key = ", ".join(KEY)
    connection.execute(
        f"""INSERT INTO activity_hours
                (client_ts, {key}, events, first_ts, last_ts, user_ids, level)
            SELECT {HOUR}, {key}, count(*), min(client_ts), max(client_ts),
                   max(user_id IS NOT NULL), {LEVEL}
            FROM analytics_facts WHERE id > ? AND id <= ?
            GROUP BY {HOUR}, {key}""",
        (low_id, high_id),
    )
    _sessions(connection, low_id, high_id)


def session_states(rows):
    """{(player, session_id): SessionState} from fact rows (player, session_id, name, client_ts,
    server_ts, seq, params), stepped in the order given."""
    states = {}
    for player, session_id, name, client_ts, server_ts, seq, params in rows:
        state = states.get((player, session_id))
        if state is None:
            state = states[(player, session_id)] = session_state.SessionState()
        state.add(name, client_ts, server_ts, seq, params)
    return states


# What SessionState needs of a fact, in the order insights' session reads step them.
SESSION_FACTS = f"""SELECT player, session_id, name, client_ts, server_ts,
           json_extract(params, '$.seq'),
           CASE WHEN name IN ({session_state.WATCHED_SQL}) THEN params END
    FROM analytics_facts"""
SESSION_ORDER = "ORDER BY player, session_id, client_ts, event_id"


def _sessions(connection, low_id, high_id):
    """Work out again every session that facts low_id < id <= high_id add to, from all of its
    facts up to high_id (a late event redoes its whole session)."""
    connection.execute("DROP TABLE IF EXISTS temp.activity_touched")
    connection.execute(
        """CREATE TEMP TABLE activity_touched AS SELECT DISTINCT session_id FROM analytics_facts
           WHERE id > ? AND id <= ? AND session_id IS NOT NULL""",
        (low_id, high_id),
    )
    connection.execute(
        "DELETE FROM activity_sessions"
        " WHERE session_id IN (SELECT session_id FROM temp.activity_touched)"
    )
    counts = {}
    rows = []
    for row in connection.execute(
        f"""{SESSION_FACTS}
            WHERE session_id IN (SELECT session_id FROM temp.activity_touched)
              AND id <= ? AND player IS NOT NULL {SESSION_ORDER}""",
        (high_id,),
    ):
        rows.append(row)
        counts[(row[0], row[1])] = counts.get((row[0], row[1]), 0) + 1
    connection.executemany(
        """INSERT INTO activity_sessions (session_id, player, events, seconds, has_end,
               end_reason, ended_last, received, timeout)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                session_id,
                player,
                counts[(player, session_id)],
                state.seconds,
                state.has_end,
                state.end_reason,
                state.ended_last,
                state.received,
                state.timeout,
            )
            for (player, session_id), state in session_states(rows).items()
        ],
    )
    connection.execute("DROP TABLE temp.activity_touched")


def refresh(connection, max_rows=REFRESH_ROWS, chunk_rows=CHUNK_ROWS):
    """Bring the stored rows up to date, a chunk per short transaction; returns `through`.

    Stops after max_rows facts: whatever is newer is read live this time. Safe to run from
    several processes at once (each chunk re-reads where the totals are).
    """
    if not analytics.facts_ready(connection):
        return None
    if connection.in_transaction:
        connection.commit()
    if not _meta(connection) or not _has_triggers(connection):
        install(connection)
        connection.commit()
    done = 0
    while True:
        connection.execute("BEGIN IMMEDIATE")
        try:
            meta = _meta(connection)
            if not _usable(connection, meta):
                _reset(connection)
                meta = _meta(connection)
            through = int(meta.get("through") or 0)
            newest = connection.execute(
                "SELECT coalesce(max(id), 0) FROM analytics_facts"
            ).fetchone()[0]
            if through >= newest or done >= max_rows:
                connection.commit()
                return through
            upper = min(newest, through + chunk_rows)
            _add(connection, through, upper)
            _set(connection, through=upper)
            connection.commit()
            done += upper - through
        except BaseException:
            connection.rollback()
            raise


def current(connection):
    """`through` when the stored rows may be read with this connection, else None."""
    meta = _meta(connection)
    if not meta or not _usable(connection, meta):
        return None
    return int(meta.get("through") or 0)


def refreshed(storage, game_id):
    """Refresh the game's rows in a connection of its own; quietly skips when busy.

    A prepared computation's pinned snapshot (views.Snapshot) is never written to.
    """
    if getattr(storage, "pinned", False) or not storage.settings.activity_rollup:
        return
    try:
        with storage.connect(storage.game_path(game_id)) as connection:
            connection.isolation_level = None  # refresh() manages its own transactions
            refresh(connection)
    except sqlite3.OperationalError as error:
        log.info("activity totals not refreshed for %s: %s", game_id, error)


def behind(connection):
    """How many facts are newer than the kept rows (all of them if none are usable)."""
    newest = connection.execute("SELECT coalesce(max(id), 0) FROM analytics_facts").fetchone()[0]
    through = current(connection)
    return newest - (through or 0)


def catch_up(connection, max_rows=WORKER_ROWS):
    """The worker's share: True if the rows were far behind and some were added."""
    if not analytics.facts_ready(connection) or behind(connection) <= CATCH_UP_ROWS:
        return False
    refresh(connection, max_rows=max_rows)
    return True


def whole_hour(value):
    """Whether a range bound is a whole UTC hour written so that text comparison with stored
    timestamps orders it like the times themselves (see HOUR)."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    if moment.tzinfo is None or moment.utcoffset().total_seconds() != 0:
        return False
    if (moment.minute, moment.second, moment.microsecond) != (0, 0, 0):
        return False
    plain = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return value in (f"{plain}+00:00", f"{plain}.000000+00:00")
