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

from datetime import UTC, datetime

from . import analytics, session_state, summaries

VERSION = 2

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
"""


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


# The columns of retention_session_facts, also used in compressed blocks.
REPLAY_COLUMNS = (
    "id",
    "event_id",
    "player",
    "session_id",
    "client_ts",
    "server_ts",
    "client_us",
    "name",
    "seq",
    "params",
    "app_version",
    "build",
    "country",
    "platform",
    "environment",
    "delivery",
)


def session_facts(
    connection,
    condition,
    args,
    time,
    *,
    details=False,
    order=None,
    bounds=None,
    session_ids=None,
    deliveries=False,
):
    """Replay live facts and both forms of the archived session projection."""
    from .archive_rebuild import overlay

    fields = (
        "player, session_id, name, client_ts, server_ts, {seq},"
        f" CASE WHEN name IN ({session_state.WATCHED_SQL}) THEN params END AS params"
    )
    if details:
        fields += ", coalesce(app_version, 'unknown') AS app_version"
        fields += ", coalesce(platform, 'unknown') AS platform"
    if deliveries:
        fields += ", {delivery} AS delivery"
    fields += f", {time} AS ordered_time, event_id, id"
    order = order or session_order("ordered_time")
    live = fields.format(
        seq="json_extract(params, '$.seq') AS seq",
        delivery="(SELECT json_extract(payload, '$.delivery') FROM main.events"
        " WHERE events.event_id=analytics_facts.event_id)",
    )
    if not analytics.archived_fact_id(connection) or overlay(connection):
        return connection.execute(
            f"SELECT {live} FROM analytics_facts WHERE {condition} {order}", args
        )
    unpacked = ", ".join(
        f"json_extract(item.value, '$[{index}]') AS {column}"
        for index, column in enumerate(REPLAY_COLUMNS)
    )
    packed_conditions, packed_args = [], []
    if bounds is not None:
        packed_conditions.append("p.max_client>=? AND p.min_client<?")
        packed_args.extend(bounds)
    if session_ids is not None:
        packed_conditions.append(f"p.session_id IN ({session_ids})")
    packed_filter = " AND ".join(packed_conditions) or "1"
    archived = fields.format(seq="seq", delivery="delivery")
    return connection.execute(
        f"""WITH projected AS (
            SELECT {", ".join(REPLAY_COLUMNS)} FROM retention_session_facts
            UNION ALL SELECT {unpacked} FROM retention_packed_sessions AS p,
              json_each(avn_unpack_session(p.data)) AS item WHERE {packed_filter}
        )
        SELECT {live} FROM analytics_facts WHERE {condition}
        UNION ALL SELECT {archived} FROM projected AS analytics_facts WHERE {condition}
        {order}""",
        (*packed_args, *args, *args),
    )


def session_order(time="client_ts"):
    """The order SessionState steps a session's facts in; `time` is the facts Source's time
    column (insights.Source.time), the same order as the times' text."""
    return f"ORDER BY player, session_id, {time}, event_id"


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
    for row in session_facts(
        connection,
        "session_id IN (SELECT session_id FROM temp.activity_touched)"
        " AND id <= ? AND player IS NOT NULL",
        (high_id,),
        analytics.time_column(connection),
        session_ids="SELECT session_id FROM temp.activity_touched",
    ):
        rows.append(tuple(row)[:7])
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


SUMMARY = summaries.Summary(
    name="activity",
    version=VERSION,
    tables=("activity_hours", "activity_sessions"),
    ddl=SCHEMA,
    add=_add,
    redo=_sessions,
    setting="activity_rollup",
    job="activity totals",
)
TRIGGERS = SUMMARY.triggers
install = SUMMARY.install
refresh = SUMMARY.refresh
current = SUMMARY.current
refreshed = SUMMARY.refreshed
behind = SUMMARY.behind
catch_up = SUMMARY.catch_up


def history(through, *, name=None):
    """SQL and bindings for all kept activity plus the live tail. Read inside SUMMARY.read."""
    kept_filter = "WHERE name=?" if name is not None else ""
    live_filter = "AND name=?" if name is not None else ""
    args = (name, through, name) if name is not None else (through,)
    key = ", ".join(KEY)
    return (
        f"""(SELECT {key}, events, first_ts, last_ts FROM activity_hours {kept_filter}
              UNION ALL
              SELECT {key}, 1, client_ts, client_ts FROM analytics_facts
              WHERE id > ? {live_filter}) AS activity_hours""",
        args,
    )


def total_events(connection):
    """All events, even those without a player or session, or None if the cursor is unusable."""
    with SUMMARY.read(connection) as through:
        if not through:
            return None
        return connection.execute(
            """SELECT (SELECT coalesce(sum(events), 0) FROM activity_hours)
                    + (SELECT count(*) FROM analytics_facts WHERE id > ?)""",
            (through,),
        ).fetchone()[0]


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
