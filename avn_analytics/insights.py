"""Live game dashboards: summary, funnels and player journeys, from a game's event database.

Everything here works on game time (client_ts). Player analysis prefers user_id and falls back to
device_id, which keeps account-linked players stable while still identifying anonymous installs.
Filters narrow every query to an environment, app version, build, country or platform.
"""

import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from statistics import median
from uuid import uuid4

from fastapi import HTTPException

from . import (
    activity,
    analytics,
    bounded,
    event_stats,
    parallel_levels,
    player_lifetime,
    player_reads,
    readbudget,
    rules,
    segments,
    session_state,
    stories,
    summaries,
    usage,
)
from .ch.per_game_records import tombstone
from .ch.records import game_lock, nocase, stamp
from .models import timestamp
from .session_state import WATCHED_SQL, SessionState

PLAYER = "coalesce(json_extract(payload, '$.user_id'), json_extract(payload, '$.device_id'))"
IDENTIFIED = f"{PLAYER} IS NOT NULL"
SESSION = "json_extract(payload, '$.session_id')"
# The environment an event reported: sent with the batch, else recorded for its session from
# session_start, else "editor" for Unity Editor builds; anything older is "unknown".
REPORTED_ENVIRONMENT = (
    "coalesce(lower(json_extract(payload, '$.environment')),"
    " (SELECT environment FROM sessions WHERE sessions.session_id=json_extract(events.payload,"
    " '$.session_id')),"
    " CASE WHEN json_extract(payload, '$.platform')='editor' THEN 'editor' END, 'unknown')"
)
# What the dashboard counts the event as: the reported environment unless the game has an
# environment fix for that environment (and app version / build). The first fix added wins.
ENVIRONMENT = (
    "coalesce((SELECT fix.to_environment FROM environment_fixes AS fix"
    f" WHERE fix.from_environment = {REPORTED_ENVIRONMENT}"
    "   AND (fix.app_version IS NULL"
    "        OR fix.app_version = json_extract(events.payload, '$.app_version'))"
    "   AND (fix.build IS NULL OR fix.build = json_extract(events.payload, '$.build'))"
    f" ORDER BY fix.id LIMIT 1), {REPORTED_ENVIRONMENT})"
)
# Environments the dashboard hides by default ("Hide editor & development data").
TEST_ENVIRONMENTS = ["editor", "development", "test", "debug"]
DIMENSIONS = {
    "environment": ENVIRONMENT,
    "app_version": "coalesce(json_extract(payload, '$.app_version'), 'unknown')",
    "build": "coalesce(json_extract(payload, '$.build'), 'unknown')",
    "country": "coalesce(json_extract(payload, '$.country'), 'unknown')",
    "platform": "coalesce(json_extract(payload, '$.platform'), 'unknown')",
}

FACT_REPORTED_ENVIRONMENT = (
    "coalesce(analytics_facts.environment,"
    " (SELECT environment FROM sessions WHERE sessions.session_id=analytics_facts.session_id),"
    " CASE WHEN analytics_facts.platform='editor' THEN 'editor' END, 'unknown')"
)
FACT_ENVIRONMENT = (
    "coalesce((SELECT fix.to_environment FROM environment_fixes AS fix"
    f" WHERE fix.from_environment = {FACT_REPORTED_ENVIRONMENT}"
    "   AND (fix.app_version IS NULL OR fix.app_version = analytics_facts.app_version)"
    "   AND (fix.build IS NULL OR fix.build = analytics_facts.build)"
    f" ORDER BY fix.id LIMIT 1), {FACT_REPORTED_ENVIRONMENT})"
)


@dataclass(frozen=True)
class Source:
    """Where a dashboard query reads events, and the SQL for each value it needs.

    LEGACY reads the raw events and takes every value out of their JSON; FACTS reads the analytics
    facts (analytics.py), where those values are plain columns. Both give the same answers: the
    environment still comes from the event, else its session, else the platform, with fixes
    applied, and the parameters are the same JSON. Queries name the table without an alias, as
    the environment's subqueries refer to it by name.
    """

    table: str
    player: str
    session: str
    environment: str
    dimensions: dict
    params: str  # the event's parameters, as JSON text
    fields: dict = field(default_factory=dict)  # envelope field -> SQL, when not json_extract
    facts: bool = False
    # The columns time ranges and time order use, and whether they hold integer microseconds
    # (facts layout 2, analytics.py) rather than the times' text. Either way the text is
    # readable as client_ts / server_ts; ranges and ORDER BY should name these instead, so an
    # index on the integers is used, and pass bounds through bound().
    time: str = "client_ts"
    server_time: str = "server_ts"
    integer_times: bool = False
    # The kept player rows (player_lifetime.py) may answer this read: the setting is on and the
    # facts are read. Readers that open their own snapshot (player_reads.py) go by this.
    players_kept: bool = field(default=False, compare=False)
    # The facts `id` the kept player rows are exact up to, for answering player segments from them
    # (segments.kept_clause). Only ever set inside the transaction the query runs in (read_source
    # on a connection with one open, or `pinned`): the kept rows and the facts newer than the
    # cursor must come from one snapshot, or a worker commit in between counts a chunk twice.
    # None reads the facts for segments.
    players_through: int | None = field(default=None, compare=False)
    segment_source: "Source | None" = None  # segments may need all facts, even on a subset

    @property
    def identified(self):
        return f"{self.player} IS NOT NULL"

    @property
    def anonymous(self):
        """Events without a player. Put it before a time range so the facts' player index
        (player, client_us, ...) is used instead of reading every event in the range."""
        return f"{self.player} IS NULL"

    def column(self, name):
        """The column to range or order on for a time column's name (client_ts, server_ts)."""
        return {"client_ts": self.time, "server_ts": self.server_time}.get(name, name)

    def bound(self, value):
        """A range bound (models.timestamp() text) for the time columns."""
        return analytics.bound_us(value) if self.integer_times else value

    def between(self, column="client_ts"):
        """`column >= ? AND column < ?` on the time columns; bind bound(start), bound(end)."""
        name = self.column(column)
        return f"{name}>=? AND {name}<?"

    def text(self, expression):
        """SQL: the time text of an expression on `time` (such as min(time)): the same as the
        expression on client_ts, without turning every row's time into text first."""
        return analytics.decode_sql(expression) if self.integer_times else expression

    @property
    def seconds(self):
        """unixepoch(client_ts, 'subsec'), the event's client time in seconds."""
        if self.integer_times:
            return analytics.seconds_sql(self.time)
        return "unixepoch(client_ts, 'subsec')"

    def envelope(self, name):
        """A top-level envelope value: user_id, device_id, app_version, build, country..."""
        return self.fields.get(name) or f"json_extract(payload, '$.{name}')"

    def param(self, key):
        """One parameter's value (key is a plain name)."""
        if self.facts:
            return f"json_extract(params, '$.{key}')"
        return f"json_extract(payload, '$.params.{key}')"


LEGACY = Source(
    table="events",
    player=PLAYER,
    session=SESSION,
    environment=ENVIRONMENT,
    dimensions=DIMENSIONS,
    params="json_extract(payload, '$.params')",
)
FACTS = Source(
    table="analytics_facts",
    player="player",
    session="session_id",
    environment=FACT_ENVIRONMENT,
    dimensions={
        "environment": FACT_ENVIRONMENT,
        **{
            name: f"coalesce({name}, 'unknown')"
            for name in ("app_version", "build", "country", "platform")
        },
    },
    params="params",
    fields={
        name: name
        for name in (
            "user_id",
            "device_id",
            "session_id",
            "app_version",
            "build",
            "country",
            "platform",
        )
    },
    facts=True,
    time="client_us",
    server_time="server_us",
    integer_times=True,
)
# The facts read with their times as text: an older layout (analytics.py), or one with a time
# that isn't in models.timestamp()'s form (irregular_times), which the integer ranges can't order.
FACTS_TEXT = replace(FACTS, time="client_ts", server_time="server_ts", integer_times=False)
# The per-hour activity rows (activity.py), read like the facts: same columns, same environment.
ROLLUP = Source(
    table="activity_hours",
    player="player",
    session="session_id",
    environment=FACT_ENVIRONMENT.replace("analytics_facts.", "activity_hours."),
    dimensions={
        "environment": FACT_ENVIRONMENT.replace("analytics_facts.", "activity_hours."),
        **{
            name: f"coalesce({name}, 'unknown')"
            for name in ("app_version", "build", "country", "platform")
        },
    },
    params="NULL",
    fields={name: name for name in ("session_id", "app_version", "build", "country", "platform")},
    facts=True,
)
READ_MODES = ("legacy", "facts")


def read_source(storage, connection):
    """FACTS when this server reads facts (AVN_ANALYTICS_READ_MODE) and the game's are complete.

    A game whose facts are still being copied or checked is read from its raw events, for the
    whole query: an answer never mixes the two.
    """
    if storage.settings.analytics_read_mode != "legacy":
        ready, layout, irregular = analytics.facts_state(connection)
        if ready:
            usage.mark("facts", inferred=True)
            source = _facts_variant(layout, irregular)
            if player_lifetime.enabled(storage.settings):
                source = replace(source, players_kept=True)
                return pinned(connection, source)
            return source
    usage.mark("raw", inferred=True)
    return LEGACY


def pinned(connection, source):
    """`source` with the kept player rows' cursor, read in the open transaction's snapshot.

    Without a transaction there is no snapshot to pin (the worker may move the rows between this
    read and the query's), so the source is returned as it is and segments read the facts. Call it
    inside `summaries.reading`, whose cursor callback is the right place.
    """
    if not source.players_kept or not connection.in_transaction:
        return source
    return replace(source, players_through=player_lifetime.current(connection))


def rolled(source):
    """The hourly rows (ROLLUP) read like `source`: with its player cursor, so a player segment
    reads the same kept player rows, in the same snapshot, as the facts side of the read. Plain
    ROLLUP has no cursor and no parameters, so a segment on it would fail (segments.clause)."""
    return replace(ROLLUP, players_through=source.players_through)


def rollup_ready(connection, source, start, end, filters=None, offset_minutes=0):
    """Whether the hourly rows would answer this read exactly, asked once for a decision (the
    read itself asks again, in its own snapshot)."""
    with summaries.reading(
        connection,
        lambda: rollup_through(
            connection, pinned(connection, source), start, end, filters, offset_minutes
        ),
    ) as through:
        return through is not None


def _facts_variant(layout, irregular):
    if layout == 2 and not irregular:
        return FACTS
    return FACTS_TEXT


def facts_source(connection):
    """FACTS or FACTS_TEXT, whichever matches this game's facts layout (for code that reads the
    facts whatever the read mode, such as the kept totals)."""
    _, layout, irregular = analytics.facts_state(connection)
    return _facts_variant(layout, irregular)


FILTER_FIELDS = {
    "environments": "environment",
    "app_versions": "app_version",
    "builds": "build",
    "countries": "country",
    "platforms": "platform",
}
# "Everything except": the same dimensions, kept out instead of kept in (environments differ).
EXCLUDE_FIELDS = {
    "exclude_app_versions": "app_version",
    "exclude_builds": "build",
    "exclude_countries": "country",
    "exclude_platforms": "platform",
}
HIDDEN_PARAMS = {"seq"}  # SDK bookkeeping, not something to analyze
# Sent automatically by the Unity SDK and documented in the skill itself.
SDK_EVENTS = {"first_open", "session_start", "session_end"}
PARAM_TYPES = {"text": "string", "integer": "number", "real": "number"}  # as json_each reports
STALE_DAYS = 30
# Most events one funnel or Levels read may go through (AVN_MAX_SCAN_EVENTS). Levels reads each
# active player's whole history, so a game with millions of events needs this raised.
MAX_FUNNEL_EVENTS = int(os.environ.get("AVN_MAX_SCAN_EVENTS") or 5_000_000)
MAX_JOURNEY_EVENTS = 5_000
DROPPED_SAMPLE = 50
BREAKDOWN_SEGMENTS = 12
RETENTION_DAYS = (1, 3, 7, 14, 30)


# The facts of events received in [start, end), found through the raw events' server_ts index
# (the facts have no index on it); for where(..., span=RECEIVED).
RECEIVED = "event_id IN (SELECT event_id FROM events WHERE server_ts>=? AND server_ts<?)"


def where(start, end, filters=None, column="client_ts", source=LEGACY, span=None):
    """SQL condition and arguments for the day range plus any filters.

    column picks which timestamp bounds the range (client_ts by default; exports can use server_ts).
    span replaces that range test with another taking (start, end), such as RECEIVED.
    """
    if span:
        clauses, args = [span], [start, end]
    else:
        clauses, args = [source.between(column)], [source.bound(start), source.bound(end)]
    extra, values = filter_conditions(filters, source)
    return f"{clauses[0]} AND ({extra})", [*args, *values]


def filter_conditions(filters, source):
    """The event filters without the time bounds, also usable for a block of events."""
    clauses, args = [], []
    filters = filters or {}
    for field_name, dimension in FILTER_FIELDS.items():
        values = filters.get(field_name) or []
        if values:
            clauses.append(f"{source.dimensions[dimension]} IN ({','.join('?' * len(values))})")
            args += values
    excluded = filters.get("exclude_environments") or []
    if excluded:
        clauses.append(f"{source.environment} NOT IN ({','.join('?' * len(excluded))})")
        args += excluded
    for condition in filters.get("segments") or []:
        sql, values = segments.clause(condition, source.segment_source or source)
        clauses.append(sql)
        args += values
    for field_name, dimension in EXCLUDE_FIELDS.items():
        values = filters.get(field_name) or []
        if values:
            clauses.append(f"{source.dimensions[dimension]} NOT IN ({','.join('?' * len(values))})")
            args += values
    return " AND ".join(clauses) or "1", args


def scope_events(
    connection,
    start,
    end,
    filters=None,
    only=None,
    table="scoped",
    source=LEGACY,
    rollup=False,
    offset_minutes=0,
):
    """Copy the events of these days and filters into a temporary table of plain columns.

    Every number on a dashboard page needs the same few values of each event (who, which session,
    which environment, version, build, country, platform), and deriving them again for each count
    is most of what a page costs. This reads them once; the page's counts then read this narrow
    table, which lives only as long as the connection. Nothing is stored. `only` keeps one event
    name.

    Each row carries `events` (how many events it stands for) and `first_ts`/`last_ts` (their
    earliest and latest client time). Read one event per row they are 1 and the event's time.
    With `rollup` (a caller that counts with sum(events), min(first_ts) and max(last_ts), and
    reads days with an `offset_minutes` day offset) a row may instead stand for one hour of a
    session's events of one name (activity.py), with client_ts the hour's start: the same answers
    from far fewer rows. That happens only when it is exact: facts ready, the hourly rows
    current, whole-hour bounds and offset, and no player segment.
    """
    connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
    if rollup:
        pinned_source = source

        def cursor():
            # player segments read the kept player rows, in the same snapshot as the hourly rows
            nonlocal pinned_source
            pinned_source = pinned(connection, source)
            return rollup_through(connection, pinned_source, start, end, filters, offset_minutes)

        with summaries.reading(connection, cursor, keep_temp=True) as through:
            if through is not None:
                usage.mark("summary")
                _scope_rollup(connection, start, end, filters, only, table, through, pinned_source)
                return table
    from . import history

    usage.mark("facts" if source.facts else "raw")
    start = history.clip(connection, start, end, filters)
    condition, args = where(start, end, filters, source=source)
    if only is not None:
        condition, args = f"name=? AND {condition}", [only, *args]
    dimensions = source.dimensions
    connection.execute(
        f"""CREATE TEMP TABLE {table} AS
            SELECT client_ts, name, {source.player} AS player, {source.session} AS session_id,
                   {source.environment} AS environment,
                   {dimensions["app_version"]} AS app_version, {dimensions["build"]} AS build,
                   {dimensions["country"]} AS country, {dimensions["platform"]} AS platform,
                   1 AS events, client_ts AS first_ts, client_ts AS last_ts
            FROM {source.table} WHERE {condition}""",
        args,
    )
    return table


def rollup_through(connection, source, start, end, filters=None, offset_minutes=0):
    """The facts `id` the hourly rows are kept up to, when they give exact answers for this read
    (see scope_events); else None."""
    if (
        not source.facts
        or not segments.summarised((filters or {}).get("segments"), source)
        or int(offset_minutes) % 60
        or not activity.whole_hour(start)
        or not activity.whole_hour(end)
        # An hour row compares by its hour's start, which is only exact for timestamp()'s form.
        or analytics.facts_state(connection)[2]
    ):
        return None
    return activity.current(connection)


def _scope_rollup(connection, start, end, filters, only, table, through, facts):
    """scope_events from the kept hourly rows plus, live, the facts newer than them (read
    through `facts`, the facts Source)."""
    kept = (
        rolled(facts),
        None,
        "client_ts",
        "events",
        "first_ts",
        "last_ts",
    )
    newer = (facts, "id > ?", activity.HOUR, "1", "client_ts", "client_ts")
    for index, (source, extra, hour, events, first, last) in enumerate((kept, newer)):
        condition, args = where(start, end, filters, source=source)
        if only is not None:
            condition, args = f"name=? AND {condition}", [only, *args]
        if extra:
            condition, args = f"{extra} AND {condition}", [through, *args]
        dimensions = source.dimensions
        select = f"""SELECT {hour} AS client_ts, name, {source.player} AS player,
                            {source.session} AS session_id, {source.environment} AS environment,
                            {dimensions["app_version"]} AS app_version,
                            {dimensions["build"]} AS build, {dimensions["country"]} AS country,
                            {dimensions["platform"]} AS platform, {events} AS events,
                            {first} AS first_ts, {last} AS last_ts
                     FROM {source.table} WHERE {condition}"""
        prefix = f"CREATE TEMP TABLE {table} AS" if index == 0 else f"INSERT INTO {table}"
        connection.execute(f"{prefix} {select}", args)


# The dimensions are columns of scope_events' table under their own names.
SCOPED_DIMENSIONS = tuple(DIMENSIONS)


def facets(storage, game_id, start, end):
    """Every value of each filterable dimension in the range, unfiltered, for the filter menus.

    Each value carries its distinct players (what the menu shows) and its event count.
    """
    storage.get_game(game_id)
    result = {}
    rollup = storage.settings.activity_rollup
    if rollup:
        activity.refreshed(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = read_source(storage, connection)
        # One pass over the events (or the hourly activity rows standing for them): each
        # player's combinations of the dimensions, with their event counts (about one row per
        # player). Every menu is then counted from that small table, with the same distinct
        # players and event totals as counting the events.
        if rollup and rollup_ready(connection, source, start, end):
            from_table = scope_events(connection, start, end, source=source, rollup=True)
            values, player, count = ", ".join(SCOPED_DIMENSIONS), "player", "sum(events)"
            condition, args = "1", []
        else:
            from_table, player, count = source.table, source.player, "count(*)"
            values = ", ".join(
                f"{source.dimensions[column]} AS {column}" for column in SCOPED_DIMENSIONS
            )
            condition, args = where(start, end, source=source)
        # Grouped by position: the facts have raw columns under some of these names.
        positions = ", ".join(str(index + 1) for index in range(len(SCOPED_DIMENSIONS) + 1))
        connection.execute("DROP TABLE IF EXISTS temp.facet_combos")
        connection.execute(
            f"CREATE TEMP TABLE facet_combos AS SELECT {values}, {player} AS player,"
            f" {count} AS events FROM {from_table} WHERE {condition} GROUP BY {positions}",
            args,
        )
        for column in SCOPED_DIMENSIONS:
            result[column] = [
                dict(row)
                for row in connection.execute(
                    f"SELECT {column} AS value, count(DISTINCT player) AS players, "
                    "sum(events) AS events FROM facet_combos GROUP BY value "
                    "ORDER BY players DESC, events DESC LIMIT 100"
                )
            ]
    return result


def published_builds(storage, game_id, start, end):
    """The app versions real players are on in the range, newest first.

    Editor, development and test builds never count as published. The first is what dashboards
    open on by default and the second is "the build before"; the filter menu still lets anyone
    pick other builds or all of them.
    """
    storage.get_game(game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        scoped = scope_events(
            connection,
            start,
            end,
            source=read_source(storage, connection),
            rollup=storage.settings.activity_rollup,
        )
        marks = ",".join("?" for _ in TEST_ENVIRONMENTS)
        published = [
            row[0]
            for row in connection.execute(
                f"SELECT DISTINCT app_version FROM {scoped} "
                f"WHERE environment NOT IN ({marks}) AND app_version != 'unknown'",
                TEST_ENVIRONMENTS,
            )
        ]
    # Releases are numbered x.y.z. Anything else (a stray "2.3") can still be picked in the filter
    # menu but is never "the latest build"; with no numbered release, every version counts.
    return sorted(
        [value for value in published if is_release_version(value)] or published,
        key=version_key,
        reverse=True,
    )


def facets_with_builds(storage, game_id, start, end):
    """The filter choices, plus the newest published build and the one before it."""
    builds = published_builds(storage, game_id, start, end)
    return {
        **facets(storage, game_id, start, end),
        "latest_app_version": builds[0] if builds else None,
        "previous_app_version": builds[1] if len(builds) > 1 else None,
    }


def latest_build(storage, game_id, start, end):
    """The newest published app version in the range, or None."""
    return next(iter(published_builds(storage, game_id, start, end)), None)


def previous_build(storage, game_id, start, end):
    """The published app version just before the newest one in the range, or None."""
    return next(iter(published_builds(storage, game_id, start, end)[1:]), None)


def _day_start(moment):
    return moment.strftime("%Y-%m-%dT00:00:00.000000+00:00")


def day_expression(timezone_offset_minutes=0):
    """Calendar day for a stored UTC timestamp in the viewer's chosen fixed offset."""
    offset = int(timezone_offset_minutes)
    if not -840 <= offset <= 840:
        raise ValueError("Invalid timezone offset")
    modifier = f"{offset:+d} minutes"
    return f"substr(datetime(client_ts, '{modifier}'), 1, 10)"


def active_users(connection, scoped, end, timezone_offset_minutes=0):
    """DAU, WAU, MAU and stickiness, counted back from the last day before `end` (exclusive).

    scoped is scope_events' table, covering at least the 30 days before `end`.
    """
    month, week = active_bounds(end)
    day_sql = day_expression(timezone_offset_minutes)
    daily = {
        row["day"]: row["players"]
        for row in connection.execute(
            f"SELECT {day_sql} AS day, count(DISTINCT player) AS players "
            f"FROM {scoped} WHERE client_ts>=? AND client_ts<? AND player IS NOT NULL GROUP BY day",
            (month, end),
        )
    }
    mau, wau = (
        connection.execute(
            f"SELECT count(DISTINCT player) FROM {scoped} "
            "WHERE client_ts>=? AND client_ts<? AND player IS NOT NULL",
            (since, end),
        ).fetchone()[0]
        for since in (month, week)
    )
    return active_numbers(daily, wau, mau, end, timezone_offset_minutes)


def active_bounds(end):
    """(month, week): the first moments (UTC midnights) the MAU and WAU count from."""
    end_moment = datetime.fromisoformat(end)
    return tuple(_day_start(end_moment - timedelta(days=days)) for days in (30, 7))


def active_numbers(daily, wau, mau, end, timezone_offset_minutes=0):
    """active_users' answer from players per viewer's day ({"YYYY-MM-DD": players}), WAU, MAU."""
    end_moment = datetime.fromisoformat(end)
    local_end = end_moment + timedelta(minutes=timezone_offset_minutes)
    days = [(local_end - timedelta(days=n + 1)).date().isoformat() for n in range(30)]
    average = sum(daily.get(day, 0) for day in days) / 30
    return {
        "last_day": days[0],
        "dau": daily.get(days[0], 0),
        "dau_previous": daily.get(days[1], 0),
        "avg_dau_7": round(sum(daily.get(day, 0) for day in days[:7]) / 7, 1),
        "avg_dau_30": round(average, 1),
        "wau": wau,
        "mau": mau,
        "stickiness": round(100 * average / mau, 1) if mau else None,  # average DAU / MAU
    }


def _session_starts(connection, scoped):
    """When each identified session of scope_events' table began, under the name client_ts."""
    connection.execute("DROP TABLE IF EXISTS temp.session_starts")
    connection.execute(
        f"""CREATE TEMP TABLE session_starts AS
            SELECT session_id, min(first_ts) AS client_ts FROM {scoped}
            WHERE player IS NOT NULL AND session_id IS NOT NULL GROUP BY session_id"""
    )
    return "session_starts"


def _sessions_started(connection, started, start, end):
    """A session counts once, on the day it began, even when it runs past midnight."""
    return connection.execute(
        f"SELECT count(*) FROM {started} WHERE client_ts>=? AND client_ts<?", (start, end)
    ).fetchone()[0]


def summary(storage, game_id, start, end, filters, timezone_offset_minutes=0):
    """Totals, a daily series and breakdowns for the game overview."""
    from .session_report import playtime

    storage.get_game(game_id)
    # One copy of the events from the earliest day anything below reads (the period before this one
    # or the 30 days active users look back over) to the end.
    previous_start, earliest = summary_periods(start, end)
    inside = "client_ts>=? AND client_ts<?"
    rollup = storage.settings.activity_rollup
    if rollup:
        activity.refreshed(storage, game_id)
    if filters and filters.get("segments"):
        player_lifetime.refreshed(storage, game_id)
    with (
        storage.connect(storage.game_path(game_id)) as connection,
        summaries.reading(connection, lambda: read_source(storage, connection)) as source,
    ):
        scoped = scope_events(
            connection,
            earliest,
            end,
            filters,
            source=source,
            rollup=rollup,
            offset_minutes=timezone_offset_minutes,
        )
        # Rows may stand for several events each (scope_events): events are sum(events).
        totals = dict(
            connection.execute(
                f"SELECT coalesce(sum(events), 0) AS events, count(DISTINCT player) AS players, "
                f"count(DISTINCT CASE WHEN player IS NOT NULL THEN session_id END) AS sessions, "
                f"coalesce(sum(events) FILTER (WHERE player IS NOT NULL), 0) "
                f"AS identified_events, "
                f"coalesce(sum(events) FILTER (WHERE player IS NULL), 0) AS anonymous_events "
                f"FROM {scoped} WHERE {inside}",
                (start, end),
            ).fetchone()
        )
        started = _session_starts(connection, scoped)
        totals["sessions"] = _sessions_started(connection, started, start, end)
        raw_condition, raw_args = where(start, end)
        raw_events = connection.execute(
            f"SELECT count(*) FROM events WHERE {raw_condition}", raw_args
        ).fetchone()[0]
        previous = dict(
            connection.execute(
                f"SELECT coalesce(sum(events), 0) AS events, count(DISTINCT player) AS players "
                f"FROM {scoped} WHERE {inside}",
                (previous_start, start),
            ).fetchone()
        )
        previous["sessions"] = _sessions_started(connection, started, previous_start, start)
        new_players = connection.execute(
            f"SELECT count(DISTINCT player) FROM {scoped} "
            f"WHERE {inside} AND player IS NOT NULL AND name='first_open'",
            (start, end),
        ).fetchone()[0]
        day_sql = day_expression(timezone_offset_minutes)
        days = [
            dict(row)
            for row in connection.execute(
                f"SELECT {day_sql} AS day, sum(events) AS events, "
                f"count(DISTINCT player) AS players "
                f"FROM {scoped} WHERE {inside} GROUP BY day ORDER BY day",
                (start, end),
            )
        ]
        per_day = dict(
            connection.execute(
                f"SELECT {day_sql} AS day, count(*) FROM {started} WHERE {inside} GROUP BY day",
                (start, end),
            ).fetchall()
        )
        for day in days:
            day["sessions"] = per_day.get(day["day"], 0)
        breakdowns = {
            column: [
                dict(row)
                for row in connection.execute(
                    f"SELECT {column} AS value, sum(events) AS events, "
                    f"count(DISTINCT player) AS players FROM {scoped} WHERE {inside} "
                    "GROUP BY value ORDER BY players DESC, events DESC LIMIT 15",
                    (start, end),
                )
            ]
            for column in SCOPED_DIMENSIONS
        }
        top_events = [
            dict(row)
            for row in connection.execute(
                f"SELECT name, sum(events) AS events, count(DISTINCT player) AS players "
                f"FROM {scoped} WHERE {inside} GROUP BY name ORDER BY events DESC LIMIT 15",
                (start, end),
            )
        ]
        active = active_users(connection, scoped, end, timezone_offset_minutes)
        session_totals = playtime(connection, source, start, end, filters, storage.settings)
    return summary_answer(
        storage,
        game_id,
        start,
        end,
        timezone_offset_minutes,
        totals=totals,
        previous=previous,
        new_players=new_players,
        raw_events=raw_events,
        days=days,
        breakdowns=breakdowns,
        top_events=top_events,
        active=active,
        playtime=session_totals,
    )


def summary_periods(start, end):
    """(previous_start, earliest): where the period before this one starts, and the earliest
    moment the overview reads (that period, or the 30 days active users look back over)."""
    start_moment, end_moment = datetime.fromisoformat(start), datetime.fromisoformat(end)
    previous_start = timestamp(start_moment - (end_moment - start_moment))
    return previous_start, min(previous_start, _day_start(end_moment - timedelta(days=30)))


def summary_answer(
    storage,
    game_id,
    start,
    end,
    timezone_offset_minutes,
    *,
    totals,
    previous,
    new_players,
    raw_events,
    days,
    breakdowns,
    top_events,
    active,
    playtime,
):
    """The overview's answer from its counts (shared by the SQLite and ClickHouse readers)."""
    session_totals = playtime
    thresholds = storage.analytics_thresholds(game_id)
    span = max(1, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days)
    peak = max(days, key=lambda day: day["players"], default=None)
    anomalies = []
    for metric, label in (("players", "Players"), ("sessions", "Sessions"), ("events", "Events")):
        before, current = previous[metric], totals[metric]
        if before:
            change = round(100 * (current - before) / before, 1)
            if abs(change) >= 25:
                anomalies.append(
                    {
                        "metric": metric,
                        "label": label,
                        "current": current,
                        "previous": before,
                        "change_percent": change,
                        "direction": "up" if change > 0 else "down",
                    }
                )
    return {
        **totals,
        "new_players": new_players,
        "context": {
            "timezone_offset_minutes": timezone_offset_minutes,
            "raw_events": raw_events,
            "excluded_events": max(0, raw_events - totals["events"]),
            "anonymous_events": totals["anonymous_events"],
            "identified_events": totals["identified_events"],
            "identified_players": totals["players"],
            "minimum_players": thresholds["retention_min_users"],
            "low_sample": 0 < totals["players"] < thresholds["retention_min_users"],
        },
        "active": {
            **active,
            "avg_dau": round(sum(day["players"] for day in days) / span, 1),
            "peak_dau": {"players": peak["players"], "day": peak["day"]} if peak else None,
        },
        "days": days,
        "breakdowns": breakdowns,
        "playtime": session_totals,
        "top_events": top_events,
        "anomalies": anomalies,
    }


def retention(storage, game_id, start, end, filters, timezone_offset_minutes=0):
    """Cohort retention from each player ID's first qualifying session_start.

    The selected range chooses cohort days. A return counts only when the same user has another
    qualifying session_start on exactly D1/D3/D7/D14/D30. Dictionary mappings let a game map a
    differently named or parameter-conditioned event to the canonical session_start action.
    """
    storage.get_game(game_id)
    definitions = storage.get_dictionary(game_id)
    labeler = stories.Labeler(definitions)
    mapped_names = retention_names(definitions)
    candidate_names = sorted({"session_start", *mapped_names})
    marks = ",".join("?" * len(candidate_names))
    player_lifetime.refreshed(storage, game_id)
    starts = {}
    total_candidates = 0
    offset = timedelta(minutes=timezone_offset_minutes)

    def local_day(value):
        return (datetime.fromisoformat(value).astimezone(UTC) + offset).date()

    with storage.connect(storage.game_path(game_id)) as connection:
        # The kept player rows (player_lifetime.py) give the cohort's session-start days without
        # reading every session start of all time. Not usable (None) when a dictionary mapping
        # makes other events count as session_start or the viewer's day is not whole hours.
        source = read_source(storage, connection)
        found = None
        if not mapped_names and source.players_kept:
            found = player_reads.retention_starts(
                storage, connection, source, start, end, filters, timezone_offset_minutes
            )
        if found is not None:
            starts, anonymous_events = found
        else:
            from . import history

            if error := history.unavailable(connection):
                return error.answer
            # Every session start of all time: from the facts when they are ready (plain columns,
            # no JSON to read per event), else from the raw events. Same rows either way.
            all_condition, all_args = where(
                "1970-01-01T00:00:00+00:00", "9999-01-01T00:00:00+00:00", filters, source=source
            )
            selected_condition, selected_args = where(start, end, filters, source=source)
            total_candidates = connection.execute(
                f"SELECT count(*) FROM {source.table} "
                f"WHERE {all_condition} AND {source.identified} "
                f"AND name IN ({marks})",
                (*all_args, *candidate_names),
            ).fetchone()[0]
            if total_candidates > MAX_FUNNEL_EVENTS:
                raise HTTPException(
                    400, "Too many session starts to analyze. Pick narrower filters."
                )
            rows = connection.execute(
                f"""SELECT {source.player} AS player, name, client_ts, {source.params} AS params,
                           {source.envelope("app_version")} AS app_version
                    FROM {source.table}
                    WHERE {all_condition} AND {source.identified} AND name IN ({marks})
                    ORDER BY player, {source.time}, event_id""",
                (*all_args, *candidate_names),
            )
            for row in readbudget.ticked(rows):
                params = json.loads(row["params"] or "{}")
                if row["name"] != "session_start" and "session_start" not in labeler.canonical(
                    row["name"], params, row["app_version"]
                ):
                    continue
                player = starts.setdefault(row["player"], [])
                player.append(
                    (datetime.fromisoformat(row["client_ts"]), local_day(row["client_ts"]))
                )
            anonymous_events = connection.execute(
                f"SELECT count(*) FROM {source.table}"
                f" WHERE {selected_condition} AND NOT ({source.identified})",
                selected_args,
            ).fetchone()[0]

    start_moment, end_moment = datetime.fromisoformat(start), datetime.fromisoformat(end)
    cohorts = {}
    for sessions in starts.values():
        first_moment, first_day = sessions[0]
        if not start_moment <= first_moment < end_moment:
            continue
        cohort = cohorts.setdefault(first_day, {"players": 0, "returned": {}})
        cohort["players"] += 1
        active = {day for _, day in sessions}
        for day in RETENTION_DAYS:
            back = first_day + timedelta(days=day) in active
            cohort["returned"][day] = cohort["returned"].get(day, 0) + back
    return retention_answer(
        storage, game_id, cohorts, anonymous_events, mapped_names, timezone_offset_minutes
    )


def retention_names(definitions):
    """The event names a game's dictionary maps to the canonical session_start action."""
    return {
        name
        for name, definition in definitions.items()
        if any(rule.get("action") == "session_start" for rule in definition.get("canonical", []))
    }


def retention_answer(storage, game_id, cohorts, anonymous_events, mapped_names, offset_minutes):
    """The Retention page from its cohorts: {first day: {"players": n, "returned": {day: n}}},
    where returned[d] counts the cohort's players with a session start on day first + d."""
    offset = timedelta(minutes=offset_minutes)
    latest_complete_day = (datetime.now(UTC) + offset).date() - timedelta(days=1)
    threshold = storage.analytics_thresholds(game_id)["retention_min_users"]
    result = []
    for cohort_day in sorted(cohorts):
        cohort = cohorts[cohort_day]
        size = cohort["players"]
        retained = {}
        for day in RETENTION_DAYS:
            target = cohort_day + timedelta(days=day)
            count = cohort["returned"].get(day, 0)
            retained[str(day)] = (
                {
                    "players": count,
                    "percent": round(100 * count / size, 1) if size else 0,
                }
                if target <= latest_complete_day
                else None
            )
        result.append(
            {
                "day": cohort_day.isoformat(),
                "players": size,
                "low_sample": size < threshold,
                "retained": retained,
            }
        )

    aggregate = {}
    for day in RETENTION_DAYS:
        eligible = [row for row in result if row["retained"][str(day)] is not None]
        denominator = sum(row["players"] for row in eligible)
        retained = sum(row["retained"][str(day)]["players"] for row in eligible)
        aggregate[str(day)] = {
            "players": retained,
            "cohort_players": denominator,
            "percent": round(100 * retained / denominator, 1) if denominator else None,
        }
    total_players = sum(row["players"] for row in result)
    return {
        "days": list(RETENTION_DAYS),
        "cohorts": result,
        "aggregate": aggregate,
        "context": {
            "identified_players": total_players,
            "anonymous_events": anonymous_events,
            "minimum_players": threshold,
            "low_sample": 0 < total_players < threshold,
            "timezone_offset_minutes": offset_minutes,
            "qualifying_event": "session_start",
            "mapped_event_names": sorted(mapped_names),
            "latest_complete_day": latest_complete_day.isoformat(),
        },
    }


def catalog(storage, game_id, start, end, filters=None):
    """Event names in the range, with their parameter keys and the most common values of each."""
    storage.get_game(game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = read_source(storage, connection)
        from . import history

        start = history.clip(connection, start, end, filters)
        condition, args = where(start, end, filters, source=source)
        if source.facts:  # the parameters are kept beside the facts, without the rest of the event
            each_param = "analytics_facts, json_each(analytics_facts.params) AS p"
        else:
            each_param = "events, json_each(events.payload, '$.params') AS p"
        events = {
            row["name"]: {"name": row["name"], "count": row["count"], "params": {}}
            for row in connection.execute(
                f"SELECT name, count(*) AS count FROM {source.table} WHERE {condition} "
                "GROUP BY name ORDER BY count DESC",
                args,
            )
        }
        for row in connection.execute(
            f"""SELECT name, p.key AS key, p.value AS value, count(*) AS count
                FROM {each_param}
                WHERE {condition} GROUP BY name, p.key, p.value ORDER BY count DESC""",
            args,
        ):
            if row["key"] in HIDDEN_PARAMS or row["name"] not in events:
                continue
            param = events[row["name"]]["params"].setdefault(
                row["key"], {"key": row["key"], "count": 0, "values": []}
            )
            param["count"] += row["count"]
            if len(param["values"]) < 50:
                param["values"].append(str(row["value"]))
    for event in events.values():
        event["params"] = sorted(event["params"].values(), key=lambda item: -item["count"])
    return {"events": list(events.values())}


def discovery(storage, game_id):
    """What the game really sends, set against the dictionary, so the gaps can be filled in.

    Looks at every stored event (all environments, so a dev-build run is enough to discover a
    new event) and returns the events and parameters that are missing a description, plus the
    defined events that have stopped arriving. SDK events are never reported as missing.
    """
    storage.get_game(game_id)
    definitions = storage.get_dictionary(game_id)
    event_stats.refreshed(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        # Every stored event, all environments: the kept totals when the facts are ready (the
        # same events, without reading each one again), else the raw events.
        totals = params = None
        if event_stats.enabled(storage.settings) and read_source(storage, connection).facts:
            totals = event_stats.name_totals(connection)
            params = event_stats.param_totals(connection)
        if totals is not None and params is not None:
            observed = {
                name: {
                    "name": name,
                    "count": item["events"],
                    "first_seen": item["first_server"],
                    "last_seen": item["last_server"],
                    "params": {},
                }
                for name, item in totals.items()
            }
        else:
            from . import history

            # Raw events alone hold only live history once some are archived.
            history.require_lifetime(connection)
            observed = {
                row["name"]: {
                    "name": row["name"],
                    "count": row["count"],
                    "first_seen": row["first_seen"],
                    "last_seen": row["last_seen"],
                    "params": {},
                }
                for row in connection.execute(
                    """SELECT name, count(*) AS count, min(server_ts) AS first_seen,
                              max(server_ts) AS last_seen FROM events GROUP BY name"""
                )
            }
            params = connection.execute(
                """SELECT name, p.key AS key, p.type AS type, count(*) AS count,
                          min(p.value) AS low, max(p.value) AS high
                   FROM events, json_each(events.payload, '$.params') AS p
                   GROUP BY name, p.key, p.type"""
            )
        for row in params:
            if row["key"] in HIDDEN_PARAMS or row["type"] not in PARAM_TYPES:
                continue
            param = observed[row["name"]]["params"].setdefault(
                row["key"], {"key": row["key"], "count": 0, "types": [], "examples": []}
            )
            param["count"] += row["count"]
            kind = PARAM_TYPES[row["type"]]
            if kind not in param["types"]:
                param["types"].append(kind)
            for value in (row["low"], row["high"]):
                example = str(value)[:60]
                if len(param["examples"]) < 3 and example not in param["examples"]:
                    param["examples"].append(example)
    return discovery_answer(definitions, observed)


def discovery_answer(definitions, observed):
    """Dictionary gaps and stale events from typed parameter and event totals."""
    missing = []
    for name, event in observed.items():
        defined = definitions.get(name)
        if defined is None and name in SDK_EVENTS:
            continue
        undescribed = [
            param
            for key, param in event["params"].items()
            if key not in (defined or {}).get("params", {})
        ]
        # a definition that only carries a mapping or a label has no description yet
        described = bool(defined and (defined.get("description") or "").strip())
        if described and not undescribed:
            continue
        missing.append(
            {
                **{key: value for key, value in event.items() if key != "params"},
                "description": defined["description"] if defined else "",
                "defined": described,
                "params": sorted(undescribed, key=lambda item: -item["count"]),
            }
        )
    missing.sort(key=lambda item: (item["defined"], -item["count"]))
    cutoff = timestamp(datetime.now(UTC) - timedelta(days=STALE_DAYS))
    activity = {
        name: {"count": event["count"], "last_seen": event["last_seen"]}
        for name, event in observed.items()
        if name in definitions
    }
    return {
        "missing": missing,
        "events_seen": len(observed),
        "activity": activity,
        "stale": [
            name
            for name in definitions
            if name not in activity or activity[name]["last_seen"] < cutoff
        ],
        "stale_days": STALE_DAYS,
    }


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def matches(step, name, params):
    """Whether an event satisfies a funnel step (event name, then an optional param condition)."""
    if name != step["event"]:
        return False
    key = step.get("param")
    if not key:
        return True
    if key not in params:
        return False
    operator, wanted, actual = step.get("op") or "eq", step.get("value", ""), params[key]
    if operator == "exists" or (operator == "eq" and wanted == ""):
        return True
    if operator in ("eq", "ne"):
        left, right = _number(actual), _number(wanted)
        same = left == right if left is not None and right is not None else str(actual) == wanted
        return same if operator == "eq" else not same
    if operator == "contains":
        return wanted.lower() in str(actual).lower()
    left, right = _number(actual), _number(wanted)
    if left is None or right is None:
        return False
    return {"gt": left > right, "gte": left >= right, "lt": left < right, "lte": left <= right}[
        operator
    ]


def _times(seconds):
    if not seconds:
        return None
    ordered = sorted(seconds)

    def percentile(share):
        return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 1)

    return {
        "count": len(ordered),
        "average": round(sum(ordered) / len(ordered), 1),
        "p25": percentile(0.25),
        "median": round(median(ordered), 1),
        "p75": percentile(0.75),
        "p90": percentile(0.9),
        "min": round(ordered[0], 1),
        "max": round(ordered[-1], 1),
    }


def funnel(storage, game_id, start, end, query):
    """Players who did step 1, then step 2 after it, and so on, in game-time order.

    Each player (or each session, with scope="session") moves through the steps greedily: the
    first event matching the next step counts. With a window, later steps must happen within
    that many hours of step 1. Per player, the furthest-reaching attempt is kept.
    """
    storage.get_game(game_id)
    steps = query["steps"]
    names = sorted({step["event"] for step in steps})
    marks = ",".join("?" * len(names))
    window = query["window_hours"] * 3600 if query.get("window_hours") else None
    by_session = query.get("scope") == "session"
    breakdown = query.get("breakdown")
    attempts = {}  # (player, session or None) -> {"times": [...], "segment": ...}
    with (
        storage.connect(storage.game_path(game_id)) as connection,
        summaries.reading(connection, lambda: read_source(storage, connection)) as source,
    ):
        from . import history

        start = history.clip(connection, start, end, query.get("filters"))
        condition, args = where(start, end, query.get("filters"), source=source)
        segment_sql = source.dimensions[breakdown] if breakdown else "NULL"
        step_events = f"{condition} AND {source.identified} AND name IN ({marks})"
        usage.mark("facts" if source.facts else "raw")
        anonymous_events = connection.execute(
            f"SELECT count(*) FROM {source.table} WHERE {condition} AND NOT ({source.identified})",
            args,
        ).fetchone()[0]
        total = connection.execute(
            f"SELECT count(*) FROM {source.table} WHERE {step_events}",
            (*args, *names),
        ).fetchone()[0]
        if total > MAX_FUNNEL_EVENTS:
            raise HTTPException(400, "Too many events in this range for a funnel. Pick fewer days.")
        rows = connection.execute(
            f"""SELECT {source.player} AS player, {source.session} AS session, name,
                       {source.seconds} AS ts, client_ts,
                       {source.params} AS params, {segment_sql} AS segment
                FROM {source.table} WHERE {step_events}
                ORDER BY player, {source.time}, event_id""",
            (*args, *names),
        )
        for row in readbudget.ticked(rows):
            key = (row["player"], row["session"] if by_session else None)
            attempt = attempts.get(key)
            done = len(attempt["times"]) if attempt else 0
            if done == len(steps):
                continue
            if window and done and row["ts"] - attempt["times"][0] > window:
                continue
            if row["name"] != steps[done]["event"] or not matches(
                steps[done], row["name"], json.loads(row["params"] or "{}")
            ):
                continue
            if attempt is None:
                attempt = attempts[key] = {"times": [], "segment": row["segment"]}
            attempt["times"].append(row["ts"])
            attempt["last"] = row["client_ts"]
    best = {}
    for (player, _), attempt in readbudget.ticked(attempts.items()):
        kept = best.get(player)
        if kept is None or len(attempt["times"]) > len(kept["times"]):
            best[player] = attempt
    reached = [0] * len(steps)
    gaps = [[] for _ in steps]
    dropped = [[] for _ in steps]
    complete = []
    segments = {}
    for player, attempt in readbudget.ticked(best.items()):
        times = attempt["times"]
        for index in range(len(times)):
            reached[index] += 1
            if index:
                gaps[index].append(times[index] - times[index - 1])
        if len(times) < len(steps):
            dropped[len(times) - 1].append({"player": player, "last_seen": attempt["last"]})
        elif len(steps) > 1:
            complete.append(times[-1] - times[0])
        if breakdown:
            counts = segments.setdefault(str(attempt["segment"]), [0] * len(steps))
            for index in range(len(times)):
                counts[index] += 1
    result = []
    for index, step in enumerate(steps):
        previous = reached[index - 1] if index else reached[0]
        sample = sorted(dropped[index], key=lambda item: item["last_seen"], reverse=True)
        result.append(
            {
                **step,
                "players": reached[index],
                "of_first": round(100 * reached[index] / reached[0], 1) if reached[0] else 0,
                "of_previous": round(100 * reached[index] / previous, 1) if previous else 0,
                "time_from_previous": _times(gaps[index]),
                "dropped": len(dropped[index]) if index < len(steps) - 1 else 0,
                "dropped_sample": sample[:DROPPED_SAMPLE] if index < len(steps) - 1 else [],
            }
        )
    ordered = sorted(segments.items(), key=lambda item: -item[1][0])
    threshold = storage.analytics_thresholds(game_id)["funnels_min_players"]
    return {
        "steps": result,
        "time_to_complete": _times(complete),
        "breakdown": breakdown,
        "segments": [{"value": value, "players": counts} for value, counts in ordered][
            :BREAKDOWN_SEGMENTS
        ],
        "segments_total": len(ordered),
        "context": {
            "identified_players": reached[0] if reached else 0,
            "anonymous_events": anonymous_events,
            "minimum_players": threshold,
            "low_sample": bool(reached and 0 < reached[0] < threshold),
        },
    }


# Sorts on what a player is worth (player_chips.player_values): worked out for the players that
# match, ordered here, and only the page asked for is read in full.
VALUE_SORTS = ("campaign", "earned", "paid_back")

PLAYER_SORTS = {
    "last_seen": "last_seen",
    "first_seen": "first_seen",
    "events": "events",
    "sessions": "sessions",
    "session_length": "avg_session_seconds",
    "playtime": "total_play_seconds",
    "version": "version_key(app_version)",
}


def is_release_version(value):
    """True for a release number written x.y.z (digits only), how builds are numbered."""
    return re.fullmatch(r"\d+\.\d+\.\d+", str(value or "")) is not None


@lru_cache(maxsize=4096)
def version_key(value):
    """A string that sorts app versions the way people read them: 1.9 before 1.10.

    Digit groups are compared as numbers (padded to at least four, so 1.2 equals 1.2.0.0); the
    original text breaks ties, and text without digits sorts below every real version.
    """
    if value is None:
        return None
    text = str(value)
    numbers = [int(part) for part in re.findall(r"\d+", text)[:8]]
    numbers += [0] * (4 - len(numbers))
    return ".".join(f"{number:012d}" for number in numbers) + "~" + text.lower()


class _NewestVersion:
    """SQL aggregate: the highest app version among a player's events, as written."""

    def __init__(self):
        self.best = None

    def step(self, value):
        # Versions that differ only in letter case tie on version_key: the larger text wins, so
        # the answer never depends on the order the events come in.
        if value is not None and (
            self.best is None
            or (version_key(value), str(value)) > (version_key(self.best), str(self.best))
        ):
            self.best = value

    def finalize(self):
        return None if self.best is None else str(self.best)


def _session_length_aggregates():
    """SQL aggregates (average, total) over a player's sessions, each worked out by SessionState.

    Both are asked of the same events of each player, so they share the work: whichever is
    stepped first for a player keeps the sessions and the other reads them at the end. Their
    first argument is the player (the GROUP BY), which is how they find each other. Made per
    statement, so nothing is shared beyond it.
    """
    leaders = {}

    class Lengths:
        def __init__(self):
            self.sessions = None
            self.leader = None

        def step(self, player, session_id, name, client_ts, server_ts, seq, params):
            if self.sessions is None and self.leader is None:
                leader = leaders.pop(player, None)
                if leader is None:
                    self.sessions = {}
                    leaders[player] = self
                else:
                    self.leader = leader
            if self.leader is not None or session_id is None or client_ts is None:
                return
            state = self.sessions.get(session_id)
            if state is None:
                state = self.sessions[session_id] = SessionState()
            state.add(name, client_ts, server_ts, seq, params)

        def states(self):
            owner = self.leader or self
            return (owner.sessions or {}).values()

    class Average(Lengths):
        """Average length of the finished sessions: an open one has no final length yet."""

        def finalize(self):
            now = session_state.clock()
            lengths = [
                state.seconds for state in self.states() if state.outcome(now)[0] == "closed"
            ]
            return session_state.total(lengths) / len(lengths) if lengths else None

    class Total(Lengths):
        def finalize(self):
            states = list(self.states())
            if not states:
                return None
            return session_state.total(state.seconds for state in states)

    return Average, Total


def _player_progress(connection, source, condition, args, ids):
    """For the players on one page of the list: the highest level their events name (LEVEL_NUMBER,
    as the AVN events standard sends it) and the last event they sent, as {player: ...}."""
    if not ids:
        return {}, {}
    marks = ",".join("?" for _ in ids)
    table, player, params = source.table, source.player, source.params
    highest = {
        row["player"]: int(row["level"])
        for row in connection.execute(
            f"""SELECT {player} AS player,
                       max(CASE WHEN json_type({params}, '$.LEVEL_NUMBER') IN ('integer', 'real')
                                THEN json_extract({params}, '$.LEVEL_NUMBER') END) AS level
                FROM {table} WHERE {condition} AND {player} IN ({marks}) GROUP BY player""",
            (*args, *ids),
        )
        if row["level"] is not None
    }
    last_events = {}
    for row in connection.execute(
        f"""SELECT player, name, params FROM (
                SELECT {player} AS player, name, {params} AS params,
                       row_number() OVER (PARTITION BY {player}
                                          ORDER BY {source.time} DESC, event_id DESC)
                                          AS position
                FROM {table} WHERE {condition} AND {player} IN ({marks}))
            WHERE position = 1""",
        (*args, *ids),
    ):
        last_events[row["player"]] = last_event(row["name"], json.loads(row["params"] or "{}"))
    return highest, last_events


def last_event(name, values):
    """A listed player's last event as the Players page shows it (values: its parameters)."""
    level = values.get("LEVEL_NUMBER")
    return {
        "name": name,
        "state": values.get("STATE") if isinstance(values.get("STATE"), str) else None,
        "level": int(level) if isinstance(level, int | float) else None,
    }


def player_functions(connection):
    """The SQL functions the Players read uses."""
    connection.create_function("version_key", 1, version_key, deterministic=True)
    connection.create_function("player_hash", 1, bounded.player_hash, deterministic=True)
    connection.create_aggregate("newest_version", 1, _NewestVersion)
    average, total_length = _session_length_aggregates()
    connection.create_aggregate("average_session_length", 7, average)
    connection.create_aggregate("total_session_length", 7, total_length)
    rules.value_functions(connection)


PLAYER_TABLE_KEYS = {
    "last_seen": "last_seen",
    "first_seen": "first_seen",
    "events": "events",
    "sessions": "sessions",
    "session_length": "avg_session_seconds",
    "playtime": "total_play_seconds",
    "country": "country",
    "level": "level_sort",
    "player": "player",
}


def player_table(storage, game_id, start, end, filters=None, check=None):
    """Every player active in the range with the columns the Players page lists and sorts by,
    unsorted. players() sorts and pages it
    exactly as its own query would.

    With AVN_ACTIVITY_ROLLUP the rows come from the kept activity rows when that is exact
    (_player_rollup); otherwise every event of the range is read."""
    with storage.connect(storage.game_path(game_id)) as connection:
        source = read_source(storage, connection)
        player_functions(connection)
        if storage.settings.activity_rollup:
            seen = source

            def cursor():
                nonlocal seen
                seen = pinned(connection, source)
                return rollup_through(connection, seen, start, end, filters)

            with summaries.reading(connection, cursor) as through:
                if through is not None:
                    rows, anonymous_events = _player_rollup(
                        connection, start, end, filters, through, seen, check
                    )
                    return {"rows": rows, "total": len(rows), "anonymous_events": anonymous_events}
        from . import history

        start = history.clip(connection, start, end, filters)
        condition, args = where(start, end, filters, source=source)
        table, player = source.table, source.player
        anonymous_events = connection.execute(
            f"SELECT count(*) FROM {table} WHERE {condition} AND NOT ({source.identified})", args
        ).fetchone()[0]
        level = f"json_type({source.params}, '$.LEVEL_NUMBER')"
        level_sort = (
            f"max(CASE WHEN {level} IN ('integer', 'real') "
            f"THEN json_extract({source.params}, '$.LEVEL_NUMBER') END)"
        )
        sql = (
            _player_columns_sql(source, condition)
            + f", {level_sort} AS level_sort "
            + (f"FROM {table} WHERE {condition} AND {source.identified} {{part}} GROUP BY player")
        )
        if parallel_levels.processes(storage.settings) > 1:
            rows = parallel_levels.grouped_rows(
                storage,
                storage.game_path(game_id),
                lambda index, count: sql.format(
                    part=f"AND {parallel_levels.player_partition(player, count, index)}"
                ),
                args,
                "player_functions",
                check=check,
            )
        else:
            rows = [dict(row) for row in connection.execute(sql.format(part=""), args)]
    return {"rows": rows, "total": len(rows), "anonymous_events": anonymous_events}


# The highest LEVEL_NUMBER of one fact, when it is sent as a number (activity.LEVEL per row).
FACT_LEVEL = (
    "CASE WHEN json_type(params, '$.LEVEL_NUMBER') IN ('integer', 'real')"
    " THEN json_extract(params, '$.LEVEL_NUMBER') END"
)


def _player_rollup(connection, start, end, filters, through, facts, check=None):
    """player_table's rows and anonymous events from the kept activity rows (activity.py), with
    the facts newer than them read live: the same answer as reading every event of the range.

    Everything but the session lengths adds up from the hourly rows (sums, min, max, distinct
    sessions; newest_version and max ignore order). A session's length and status are taken from
    its kept row (activity_sessions, made from ALL its facts up to `through`) only when this read
    counts every one of those facts: the range and filters keep as many of its events as the row
    was made from, and no newer fact belongs to the session. Then SessionState saw exactly the
    events the live read would step. Every other session (crossing a range edge, only partly kept
    by the filters, or with newer events) is worked out from its facts here, as before.
    """
    usage.mark("summary")
    connection.execute("DROP TABLE IF EXISTS temp.player_rows")
    kept = (
        rolled(facts),
        None,
        "events",
        "first_ts",
        "last_ts",
        "user_ids",
        "level",
    )
    newer = (facts, "id > ?", "1", "client_ts", "client_ts", "user_id IS NOT NULL", FACT_LEVEL)
    for index, (source, extra, events, first, last, user_ids, level) in enumerate((kept, newer)):
        condition, args = where(start, end, filters, source=source)
        if extra:
            condition, args = f"{extra} AND {condition}", [through, *args]
        select = f"""SELECT player, session_id, {events} AS events, {first} AS first_ts,
                            {last} AS last_ts, platform, app_version, country,
                            {source.environment} AS environment, {user_ids} AS user_ids,
                            {level} AS level
                     FROM {source.table} WHERE {condition}"""
        prefix = "CREATE TEMP TABLE player_rows AS" if index == 0 else "INSERT INTO player_rows"
        connection.execute(f"{prefix} {select}", args)
    if check:
        check()
    anonymous_events = connection.execute(
        "SELECT coalesce(sum(events), 0) FROM temp.player_rows WHERE player IS NULL"
    ).fetchone()[0]
    # The keys in the order of _player_columns_sql, the lengths filled in below.
    rows = [
        dict(row)
        for row in connection.execute(
            """SELECT player, sum(events) AS events, count(DISTINCT session_id) AS sessions,
                      NULL AS avg_session_seconds, NULL AS total_play_seconds,
                      min(first_ts) AS first_seen, max(last_ts) AS last_seen,
                      max(platform) AS platform, newest_version(app_version) AS app_version,
                      max(country) AS country, max(environment) AS environment,
                      max(user_ids) AS has_user_id, max(level) AS level_sort
               FROM temp.player_rows WHERE player IS NOT NULL GROUP BY player"""
        )
    ]
    touched = {
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT session_id FROM analytics_facts"
            " WHERE id > ? AND session_id IS NOT NULL",
            (through,),
        )
    }
    lengths, live = {}, set()
    session_rows = connection.execute(
        """SELECT kept.player, kept.session_id, kept.events AS counted, s.events AS stored,
                  s.seconds, s.has_end, s.end_reason, s.ended_last, s.received, s.timeout
           FROM (SELECT player, session_id, sum(events) AS events FROM temp.player_rows
                 WHERE player IS NOT NULL AND session_id IS NOT NULL
                 GROUP BY player, session_id) AS kept
           LEFT JOIN activity_sessions AS s
             ON s.session_id = kept.session_id AND s.player = kept.player"""
    )
    for row in readbudget.ticked(session_rows):
        if row["stored"] == row["counted"] and row["session_id"] not in touched:
            lengths.setdefault(row["player"], []).append(tuple(row)[4:])
        else:
            live.add((row["player"], row["session_id"]))
    if check:
        check()
    if live:
        connection.execute("DROP TABLE IF EXISTS temp.player_live_sessions")
        connection.execute("CREATE TEMP TABLE player_live_sessions (session_id)")
        connection.executemany(
            "INSERT INTO temp.player_live_sessions VALUES (?)",
            [(session_id,) for session_id in {session_id for _player, session_id in live}],
        )
        condition, args = where(start, end, filters, source=facts)
        replayed = activity.session_facts(
            connection,
            "session_id IN (SELECT session_id FROM temp.player_live_sessions)"
            f" AND player IS NOT NULL AND {condition}",
            args,
            facts.time,
            session_ids="SELECT session_id FROM temp.player_live_sessions",
        )
        states = activity.session_states(
            tuple(row)[:7] for row in readbudget.ticked(replayed) if (row[0], row[1]) in live
        )
        for (player, _session_id), state in readbudget.ticked(states.items()):
            lengths.setdefault(player, []).append(
                (
                    state.seconds,
                    state.has_end,
                    state.end_reason,
                    state.ended_last,
                    state.received,
                    state.timeout,
                )
            )
    now = session_state.clock()
    for row in readbudget.ticked(rows):
        sessions = lengths.get(row["player"]) or []
        closed = [
            seconds
            for seconds, *status in readbudget.ticked(sessions)
            if session_state.outcome(*status, now)[0] == "closed"
        ]
        row["avg_session_seconds"] = session_state.total(closed) / len(closed) if closed else None
        row["total_play_seconds"] = (
            session_state.total(seconds for seconds, *_ in sessions) if sessions else None
        )
    return rows, anonymous_events


def _player_columns_sql(source, condition):
    player, session = source.player, source.session
    session_values = (
        f"{player}, {session}, name, client_ts, server_ts, {source.param('seq')}, "
        f"CASE WHEN name IN ({WATCHED_SQL}) THEN {source.params} END"
    )
    return f"""SELECT {player} AS player, count(*) AS events,
                       count(DISTINCT {session}) AS sessions,
                       average_session_length({session_values}) AS avg_session_seconds,
                       total_session_length({session_values}) AS total_play_seconds,
                       min(client_ts) AS first_seen, max(client_ts) AS last_seen,
                       max({source.envelope("platform")}) AS platform,
                       newest_version({source.envelope("app_version")}) AS app_version,
                       max({source.envelope("country")}) AS country,
                       max({source.environment}) AS environment,
                       max({source.envelope("user_id")} IS NOT NULL) AS has_user_id"""


def _sorted_player_table(rows, sort, order):
    """The rows of player_table in the order of players()' query (ORDER BY key IS NULL, key,
    last_seen DESC, player)."""
    if sort == "version":
        rows = [{**row, "sort_key": version_key(row["app_version"])} for row in rows]
    else:
        rows = [{**row, "sort_key": row[PLAYER_TABLE_KEYS[sort]]} for row in rows]
    return parallel_levels.order_like_sqlite(
        rows, "sort_key", order != "asc", [("last_seen", True), ("player", False)]
    )


def players(
    storage,
    game_id,
    start,
    end,
    filters=None,
    search="",
    limit=50,
    offset=0,
    sort="last_seen",
    order="desc",
    conditions=(),
    metrics=(),
    sample_below=None,
    only_player=None,
):
    """Players active in the range.

    sort: last_seen, first_seen, events, sessions, session_length (average length of finished
    sessions, see session_state.py), playtime (total session length),
    version (the newest app version a
    player has used, ordered by number), level (the highest LEVEL_NUMBER they sent), country,
    or metric0..metric2 (one of `metrics`).
    conditions keep only players who did (or never did) an event; metrics add a column per player.
    See rules.py for what a condition and a metric are.
    sample_below lists only the players whose id hash (bounded.player_hash) is below it, a
    random sample whatever their activity; `total` still counts every matching player.
    only_player lists just that player (one indexed read).
    """
    storage.get_game(game_id)
    if sort in PLAYER_SORTS:
        order_by = PLAYER_SORTS[sort]
    elif sort.startswith("metric") and sort[6:].isdigit() and int(sort[6:]) < len(metrics):
        order_by = f"m{int(sort[6:])}"
    elif sort in ("level", "country", "player") or sort in VALUE_SORTS:
        order_by = sort  # the aggregate itself, chosen below once the source is known
    else:
        raise HTTPException(400, "Unknown sort")
    direction = "ASC" if order == "asc" else "DESC"
    rolled = (
        storage.settings.activity_rollup
        and storage.settings.analytics_read_mode == "facts"
        and not search
        and not conditions
        and not metrics
        and sort not in VALUE_SORTS
        and only_player is None
    )
    if rolled:
        activity.refreshed(storage, game_id)
    if filters and filters.get("segments"):
        player_lifetime.refreshed(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = read_source(storage, connection)
        document = rules.PARAMS if source.facts else rules.PAYLOAD
        if sort == "version" and source.facts:
            # The facts have an app_version column, which an ORDER BY expression would read
            # instead of the result's app_version: sort by the aggregate itself.
            order_by = "version_key(newest_version(app_version))"
        if sort == "country":
            order_by = f"max({source.envelope('country')})"
        elif sort == "level":
            level = f"json_type({source.params}, '$.LEVEL_NUMBER')"
            order_by = (
                f"max(CASE WHEN {level} IN ('integer', 'real') "
                f"THEN json_extract({source.params}, '$.LEVEL_NUMBER') END)"
            )
        from . import history

        can_roll = rolled and rollup_ready(connection, source, start, end, filters)
        if not can_roll:
            start = history.clip(connection, start, end, filters)
        condition, args = where(start, end, filters, source=source)
        if only_player is not None:
            condition += f" AND {source.player} = ?"
            args = [*args, str(only_player)]
        columns, column_args = [], []
        for position, metric in enumerate(metrics):
            try:
                expr, expr_args = rules.metric_sql(
                    metric, document, source.time, source.integer_times
                )
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
            columns.append(f", {expr} AS m{position}")
            column_args += expr_args
        clauses, having_args = [], []
        if search:
            clauses.append("player LIKE ?")
            having_args.append(f"%{search}%")
        for rule in conditions:
            try:
                expr, expr_args = rules.count_sql(rule, document)
            except ValueError as error:
                raise HTTPException(400, str(error)) from error
            if rule.get("does") == "didnt":
                clauses.append(f"coalesce({expr}, 0) = 0")
            else:
                clauses.append(f"coalesce({expr}, 0) >= ?")
                expr_args = [*expr_args, rule.get("min_times") or 1]
            having_args += expr_args
        table, player = source.table, source.player
        page_ids = None
        total_having = f"HAVING {' AND '.join(clauses)}" if clauses else ""
        total_args = list(having_args)
        if sample_below is not None:
            clauses.append("player_hash(player) < ?")
            having_args.append(sample_below)
        if sort in VALUE_SORTS:
            from . import player_chips

            where_ids = f"HAVING {' AND '.join(clauses)}" if clauses else ""
            ids = [
                row[0]
                for row in connection.execute(
                    f"SELECT {player} FROM {table} WHERE {condition} AND {source.identified} "
                    f"GROUP BY {player} {where_ids}",
                    (*args, *having_args),
                )
            ]
            values = {}
            for start_at in range(0, len(ids), 5000):
                values.update(
                    player_chips.player_values(storage, game_id, ids[start_at : start_at + 5000])
                )
            field = {"campaign": "campaign", "earned": "earned", "paid_back": "paid_back"}[sort]

            def worth(pid):
                return (values.get(pid) or {}).get(field)

            # equal values keep id order whichever way the list is read (a stable sort)
            have = sorted(
                sorted(pid for pid in ids if worth(pid) is not None),
                key=worth,
                reverse=order != "asc",
            )
            ordered = have + sorted(pid for pid in ids if worth(pid) is None)
            page_ids = ordered[offset : offset + limit]
            clauses.append(f"player IN ({','.join('?' for _ in page_ids)})" if page_ids else "0")
            having_args += page_ids
            order_by = "last_seen"
        having = f"HAVING {' AND '.join(clauses)}" if clauses else ""
        player_functions(connection)
        whole_table = (
            source.facts
            and page_ids is None
            and not search
            and not conditions
            and not metrics
            and only_player is None
            and (sort in PLAYER_TABLE_KEYS or sort == "version")
        )
        listing = None
        if whole_table and can_roll:
            # The whole table from the kept activity rows (player_table), sorted and paged here.
            listing = player_table(storage, game_id, start, end, filters)
        if listing is not None:
            kept = listing["rows"]
            if sample_below is not None:  # the same players the SQL read below would keep
                kept = [row for row in kept if bounded.player_hash(row["player"]) < sample_below]
            rows = _sorted_player_table(kept, sort, order)[offset : offset + limit]
            for row in rows:
                row.pop("sort_key")
                row.pop("level_sort")
            return _player_listing(
                connection,
                source,
                condition,
                args,
                rows,
                listing["total"],
                listing["anonymous_events"],
                metrics,
            )
        anonymous_events = connection.execute(
            f"SELECT count(*) FROM {table} WHERE {condition} AND NOT ({source.identified})", args
        ).fetchone()[0]

        def grouped(part=""):
            return (
                _player_columns_sql(source, condition)
                + f"""{"".join(columns)}{sort_column}
                FROM {table} WHERE {condition} AND {source.identified} {part}
                GROUP BY player {having}"""
            )

        # A value column holds numbers, text or both; one with any text is shown and sorted as
        # text on every row (v0..v2), so "10" never sorts between "1" and "2" on one page and
        # between numbers on the next.
        valued = [n for n, metric in enumerate(metrics) if metric.get("agg") in rules.VALUE_AGGS]

        def listed():
            if not valued:
                return grouped()
            shown = ", ".join(
                f"CASE WHEN max(typeof(m{n}) = 'text') OVER () THEN CAST(m{n} AS TEXT) "
                f"ELSE m{n} END AS v{n}"
                for n in valued
            )
            return f"SELECT *, {shown} FROM ({grouped()})"

        if order_by.startswith("m") and order_by[1:].isdigit() and int(order_by[1:]) in valued:
            order_by = f"v{order_by[1:]}"

        # Sorting by an aggregate that is not a result column: carry it out as one, so the
        # pooled read below can order the groups again.
        pooled = (
            page_ids is None
            and only_player is None
            and sample_below is None
            and parallel_levels.processes(storage.settings) > 1
        )
        sort_column = f", {order_by} AS sort_value" if pooled and sort == "level" else ""
        if pooled:
            pooled = (
                connection.execute(
                    f"SELECT count(*) FROM {table} WHERE {condition}", args
                ).fetchone()[0]
                >= parallel_levels.PARTITION_EVENTS
            )
        if pooled:
            # The same groups, a share of the players per process (see parallel_levels.py),
            # then ordered exactly as the single query orders them.
            key = {"level": "sort_value", "country": "country"}.get(sort, order_by)
            if sort == "version":
                key = "version_key(app_version)"
            if key.startswith("v") and key[1:].isdigit():
                key = f"m{key[1:]}"  # made text below, over every partition's rows
            everyone = parallel_levels.grouped_rows(
                storage,
                storage.game_path(game_id),
                lambda index, count: (
                    f"SELECT *, {key} AS sort_key FROM ("
                    + grouped(f"AND {parallel_levels.player_partition(player, count, index)}")
                    + ")"
                ),
                (*column_args, *args, *having_args),
                "player_functions",
            )
            total = len(everyone)
            for n in valued:
                if any(isinstance(row[f"m{n}"], str) for row in everyone):
                    for row in everyone:
                        row[f"m{n}"] = rules.sql_text(row[f"m{n}"])
                    if order_by == f"v{n}":
                        for row in everyone:
                            row["sort_key"] = row[f"m{n}"]
            everyone = parallel_levels.order_like_sqlite(
                everyone,
                "sort_key",
                direction == "DESC",
                [("last_seen", True), ("player", False)],
            )
            rows = everyone[offset : offset + limit]
            for row in rows:
                row.pop("sort_key")
                row.pop("sort_value", None)
        else:
            total = connection.execute(
                f"SELECT count(*) FROM (SELECT {player} AS player FROM {table} "
                f"WHERE {condition} AND {source.identified} "
                f"GROUP BY player {total_having})",
                (*args, *total_args),
            ).fetchone()[0]
            rows = connection.execute(
                listed()
                + f" ORDER BY {order_by} IS NULL, {order_by} {direction}, last_seen DESC, player"
                " LIMIT ? OFFSET ?",
                (*column_args, *args, *having_args, limit, 0 if page_ids is not None else offset),
            ).fetchall()
        if page_ids is not None:
            position = {pid: at for at, pid in enumerate(page_ids)}
            rows.sort(key=lambda row: position[row["player"]])
        return _player_listing(
            connection, source, condition, args, rows, total, anonymous_events, metrics
        )


def _player_listing(connection, source, condition, args, rows, total, anonymous_events, metrics):
    """The Players answer for these listed rows: each one's highest level and last event."""
    highest, last_events = _player_progress(
        connection, source, condition, args, [row["player"] for row in rows]
    )
    return player_listing_answer(rows, total, anonymous_events, metrics, highest, last_events)


def player_listing_answer(rows, total, anonymous_events, metrics, highest, last_events):
    """The Players answer from its listed rows and each one's highest level and last event
    (shared with ch/pages/players_list.py)."""
    result = []
    for row in rows:
        item = dict(row)
        item["highest_level"] = highest.get(item["player"])
        item["last_event"] = last_events.get(item["player"])
        for key in ("avg_session_seconds", "total_play_seconds"):
            if item[key] is not None:
                item[key] = round(item[key], 1)
        for n, metric in enumerate(metrics):
            value = item.pop(f"v{n}", None) if f"v{n}" in item else item.get(f"m{n}")
            if isinstance(value, float) and metric.get("agg") not in rules.VALUE_AGGS:
                value = round(value, 2)  # a value column shows the value as sent
            item[f"m{n}"] = value
        item["metrics"] = [item.pop(f"m{n}") for n in range(len(metrics))]
        result.append(item)
    return {
        "total": total,
        "players": result,
        "context": {"anonymous_events": anonymous_events},
    }


# The envelope fields a timeline shows, as the facts hold them.
ENVELOPE = ("session_id", "app_version", "build", "platform", "country")
# Facts timelines number their pages from here, so a page link made while reading raw events
# (whose snapshots are event row numbers, far below this) is never mistaken for a facts one.
FACTS_SNAPSHOT = 2**62


def _player_sessions(connection, source, condition, args, player):
    """How each of one player's sessions stands: session_id -> SessionState.summary."""
    states = {}
    for row in readbudget.ticked(
        connection.execute(
            f"""SELECT {source.session} AS session_id, name, client_ts, server_ts,
                       {source.param("seq")} AS seq,
                       CASE WHEN name IN ({WATCHED_SQL}) THEN {source.params} END AS params
                FROM {source.table} WHERE {condition} AND {source.player}=?""",
            (*args, player),
        )
    ):
        if row["session_id"] is not None:
            state = states.setdefault(row["session_id"], SessionState())
            state.add(row["name"], row["client_ts"], row["server_ts"], row["seq"], row["params"])
    now = session_state.clock()
    return {key: state.summary(now) for key, state in readbudget.ticked(states.items())}


def journey(storage, game_id, player, start, end, offset=0, snapshot=None, *, recent_only=False):
    """Every event of one player in the range, in game-time order (filters don't apply).

    level is the level number of level start/complete/fail/restart events, else None.
    """
    from . import event_archive

    storage.get_game(game_id)
    labeler = stories.Labeler(storage.get_dictionary(game_id))
    with storage.connect(storage.game_path(game_id)) as connection:
        staged, archive_note = False, None
        if recent_only:
            connection.execute("BEGIN")
        else:
            staged, archive_note = event_archive.stage(
                storage, connection, game_id, start, end, player=player
            )
        source = read_source(storage, connection)
        if staged:
            source = facts_source(connection)
            event_archive.expose_facts(connection)
        condition, args = where(start, end, source=source)
        # snapshot pins the events the first page saw, so later pages don't shift as new ones
        # arrive. Raw events count by row number, facts by their id plus FACTS_SNAPSHOT.
        if source.facts:
            if snapshot is None or snapshot < FACTS_SNAPSHOT:
                snapshot = (
                    FACTS_SNAPSHOT
                    + connection.execute(f"SELECT {analytics.fact_id_floor()}").fetchone()[0]
                )
            rows = connection.execute(
                f"""SELECT event_id, name, client_ts, server_ts, session_id, params, app_version,
                           build, platform, country, {source.environment} AS environment
                    FROM analytics_facts WHERE {condition} AND player=? AND id<=?
                    ORDER BY {source.time}, event_id LIMIT ? OFFSET ?""",
                (*args, player, snapshot - FACTS_SNAPSHOT, MAX_JOURNEY_EVENTS + 1, offset),
            ).fetchall()
        else:
            if snapshot is None or snapshot >= FACTS_SNAPSHOT:
                snapshot = connection.execute(
                    "SELECT coalesce(max(rowid), 0) FROM events"
                ).fetchone()[0]
            rows = connection.execute(
                f"""SELECT event_id, name, client_ts, server_ts, payload,
                           {ENVIRONMENT} AS environment
                    FROM events WHERE {condition} AND {PLAYER}=? AND rowid<=?
                    ORDER BY client_ts, event_id LIMIT ? OFFSET ?""",
                (*args, player, snapshot, MAX_JOURNEY_EVENTS + 1, offset),
            ).fetchall()
        sessions = (
            _player_sessions(connection, source, condition, args, player) if not offset else {}
        )
    events = []
    for row in rows[:MAX_JOURNEY_EVENTS]:
        if source.facts:
            payload = {key: row[key] for key in ENVELOPE}
            payload["params"] = json.loads(row["params"]) if row["params"] is not None else None
        else:
            payload = json.loads(row["payload"])
        params = {
            key: value
            for key, value in (payload.get("params") or {}).items()
            if key not in HIDDEN_PARAMS
        }
        level = labeler.level_info(
            row["name"], payload.get("params") or {}, payload.get("app_version")
        )
        events.append(
            {
                "event_id": row["event_id"],
                "level": level[1] if level else None,
                "name": row["name"],
                "client_ts": row["client_ts"],
                "server_ts": row["server_ts"],
                "session_id": payload.get("session_id"),
                "params": params,
                "app_version": payload.get("app_version"),
                "build": payload.get("build"),
                "platform": payload.get("platform"),
                "country": payload.get("country"),
                "environment": row["environment"],
            }
        )
    result = {
        "player": player,
        "events": events,
        "truncated": len(rows) > MAX_JOURNEY_EVENTS,
        "snapshot": snapshot,
    }
    if offset == 0:
        result["sessions"] = sessions
    if archive_note:
        result["archive_note"] = archive_note
    return result


MAX_ENVIRONMENT_FIXES = 30
SEEN_BUILDS = 60


_CH_REPORTED = """SELECT coalesce(lower(e.environment), nullIf(s.environment, ''),
                        if(e.platform = 'editor', 'editor', 'unknown')) AS environment,
                       e.app_version AS app_version, e.build AS build,
                       e.player AS player, e.client_time AS client_time
                FROM events e FINAL LEFT JOIN session_environments s FINAL
                  ON e.game_id = s.game_id AND e.session_id = s.session_id
                WHERE e.game_id = %s"""


def environment_fixes(storage, game_id):
    """The game's environment fixes, and what each build has reported (with the fix, if any)."""
    storage.get_game(game_id)
    if storage.records and storage.settings.events_store == "clickhouse":
        fixes = storage.records.query(
            """SELECT * EXCEPT (game_id, row_version, is_deleted)
               FROM environment_fixes FINAL WHERE game_id = %s ORDER BY id""",
            [game_id],
        )
        seen = storage.records.query(
            f"""SELECT environment, app_version, build, count() AS events,
                       uniqExactIf(player, player != '') AS players,
                       min(client_time) AS first_seen, max(client_time) AS last_seen
                FROM ({_CH_REPORTED}) GROUP BY environment, app_version, build
                ORDER BY events DESC LIMIT %s""",
            [game_id, SEEN_BUILDS],
        )
    else:
        with storage.connect(storage.game_path(game_id)) as connection:
            source = read_source(storage, connection)
            fixes = [
                dict(row)
                for row in connection.execute("SELECT * FROM environment_fixes ORDER BY id")
            ]
            with summaries.reading(
                connection,
                lambda: (
                    activity.current(connection)
                    if source.facts and activity.SUMMARY.enabled(storage.settings)
                    else None
                ),
            ) as through:
                if not through:
                    table, args = source.table, ()
                    reported = FACT_REPORTED_ENVIRONMENT if source.facts else REPORTED_ENVIRONMENT
                    player, count, first, last = source.player, "count(*)", "client_ts", "client_ts"
                    version, build = source.envelope("app_version"), source.envelope("build")
                else:
                    table, args = activity.history(through)
                    reported = FACT_REPORTED_ENVIRONMENT.replace(
                        "analytics_facts.", "activity_hours."
                    )
                    player, count, first, last = "player", "sum(events)", "first_ts", "last_ts"
                    version, build = "app_version", "build"
                seen = [
                    dict(row)
                    for row in connection.execute(
                        f"""SELECT {reported} AS environment, {version} AS app_version,
                                   {build} AS build,
                                   {count} AS events, count(DISTINCT {player}) AS players,
                                   min({first}) AS first_seen, max({last}) AS last_seen
                            FROM {table} GROUP BY 1, 2, 3 ORDER BY events DESC LIMIT ?""",
                        (*args, SEEN_BUILDS),
                    )
                ]
    for row in seen:
        row["fix"] = next(
            (
                fix["id"]
                for fix in fixes
                if fix["from_environment"] == row["environment"]
                and fix["app_version"] in (None, row["app_version"])
                and fix["build"] in (None, row["build"])
            ),
            None,
        )
    return {"fixes": fixes, "seen": seen}


def add_environment_fix(storage, game_id, fix):
    """Add (or retarget) a fix; says how many events and players it re-counts."""
    storage.get_game(game_id)
    if storage.records:
        with game_lock(game_id):
            fields = ("from_environment", "app_version", "build")
            rows = storage.records.rows("environment_fixes", game_id=game_id)
            old = next((row for row in rows if all(row[key] == fix[key] for key in fields)), None)
            if old is None and len(rows) >= MAX_ENVIRONMENT_FIXES:
                raise HTTPException(400, "This game has too many environment fixes; remove some")
            if old is None:
                old = {"id": stamp(), "game_id": game_id, "created_at": timestamp()}
            storage.records.write("environment_fixes", [{**old, **fix}])
        if storage.settings.events_store == "clickhouse":
            counts = storage.records.query(
                f"""SELECT count() AS events, uniqExactIf(player, player != '') AS players
                    FROM ({_CH_REPORTED}) WHERE environment = %s
                      AND (isNull(%s) OR app_version = %s) AND (isNull(%s) OR build = %s)""",
                [
                    game_id,
                    fix["from_environment"],
                    fix["app_version"],
                    fix["app_version"],
                    fix["build"],
                    fix["build"],
                ],
            )[0]
        else:
            with storage.connect(storage.game_path(game_id)) as connection:
                counts = _environment_fix_counts(connection, fix)
        return {"id": old["id"], **fix, **dict(counts)}
    with storage.connect(storage.game_path(game_id)) as connection:
        same = connection.execute(
            "SELECT id FROM environment_fixes WHERE from_environment=? "
            "AND app_version IS ? AND build IS ?",
            (fix["from_environment"], fix["app_version"], fix["build"]),
        ).fetchone()
        if same:
            connection.execute(
                "UPDATE environment_fixes SET to_environment=?, note=? WHERE id=?",
                (fix["to_environment"], fix["note"], same["id"]),
            )
            fix_id = same["id"]
        else:
            count = connection.execute("SELECT count(*) FROM environment_fixes").fetchone()[0]
            if count >= MAX_ENVIRONMENT_FIXES:
                raise HTTPException(400, "This game has too many environment fixes; remove some")
            fix_id = connection.execute(
                "INSERT INTO environment_fixes (from_environment, to_environment, app_version,"
                " build, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    fix["from_environment"],
                    fix["to_environment"],
                    fix["app_version"],
                    fix["build"],
                    fix["note"],
                    timestamp(),
                ),
            ).lastrowid
        counts = _environment_fix_counts(connection, fix)
    return {"id": fix_id, **fix, **dict(counts)}


def _environment_fix_counts(connection, fix):
    return connection.execute(
        f"""SELECT count(*) AS events, count(DISTINCT {PLAYER}) AS players FROM events
            WHERE {REPORTED_ENVIRONMENT} = ?
              AND (? IS NULL OR json_extract(payload, '$.app_version') = ?)
              AND (? IS NULL OR json_extract(payload, '$.build') = ?)""",
        (
            fix["from_environment"],
            fix["app_version"],
            fix["app_version"],
            fix["build"],
            fix["build"],
        ),
    ).fetchone()


def delete_environment_fix(storage, game_id, fix_id):
    storage.get_game(game_id)
    if storage.records:
        return tombstone(storage, "environment_fixes", game_id, id=fix_id, detail="Fix not found")
    with storage.connect(storage.game_path(game_id)) as connection:
        if connection.execute("DELETE FROM environment_fixes WHERE id=?", (fix_id,)).rowcount == 0:
            raise HTTPException(404, "Fix not found")


def saved_funnels(storage, game_id):
    storage.get_game(game_id)
    if storage.records:
        rows = storage.records.rows("funnels", game_id=game_id)
        return [
            {"id": row["id"], "name": row["name"], "updated_at": row["updated_at"]}
            | json.loads(row["definition"])
            for row in sorted(rows, key=lambda row: nocase(row["name"]))
        ]
    with storage.connect(storage.game_path(game_id)) as connection:
        return [
            {"id": row["id"], "name": row["name"], "updated_at": row["updated_at"]}
            | json.loads(row["definition"])
            for row in connection.execute("SELECT * FROM funnels ORDER BY name COLLATE NOCASE")
        ]


def save_funnel(storage, game_id, funnel_id, saved):
    storage.get_game(game_id)
    funnel_id = funnel_id or str(uuid4())
    definition = {key: value for key, value in saved.items() if key != "name"}
    if storage.records:
        with game_lock(game_id):
            storage.records.write(
                "funnels",
                [
                    {
                        "game_id": game_id,
                        "id": funnel_id,
                        "name": saved["name"],
                        "definition": json.dumps(definition),
                        "updated_at": timestamp(),
                    }
                ],
            )
        return {"id": funnel_id, **saved}
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute(
            """INSERT INTO funnels VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
               name=excluded.name, definition=excluded.definition,
               updated_at=excluded.updated_at""",
            (funnel_id, saved["name"], json.dumps(definition), timestamp()),
        )
    return {"id": funnel_id, **saved}


def delete_funnel(storage, game_id, funnel_id):
    storage.get_game(game_id)
    if storage.records:
        return tombstone(storage, "funnels", game_id, id=funnel_id, detail="Funnel not found")
    with storage.connect(storage.game_path(game_id)) as connection:
        if connection.execute("DELETE FROM funnels WHERE id=?", (funnel_id,)).rowcount == 0:
            raise HTTPException(404, "Funnel not found")
