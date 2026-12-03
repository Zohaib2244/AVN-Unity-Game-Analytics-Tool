"""Per-player, per-day event counts, so "event X in this range" stops reading every event.

Ads, Economy, Store, Onboarding, Performance, Stability and `count_events` ask about one event name
over a date range, usually split by a few of its parameters (STATE, FORMAT, PLACEMENT ...). The
facts have no index on the event name, so each such question read every event of the range, and a
page asks several. This keeps one row per

    (event name, UTC day, player, app version, build, country, platform, reported environment,
     the event's *selected* parameters)

with how many events it stands for, the earliest and latest client time (integer microseconds)
and the sums of the numeric parameters the readers add up (REVENUE, PRICE, the ad-health
counters ...). A player's events of one kind on one day are therefore one row however many were
sent, and every count the readers make can be added up from these rows exactly:

- events: `sum(events)`; distinct players: the distinct `player` of the rows (rows keep the
  player, so distinct counts are never added up from buckets);
- a total: `sum(<sum column>)`; the day of an event: its row's day (UTC, as `substr(client_ts, 1,
  10)` always was).

What is kept is what was sent. The environment is not resolved: a row keeps the event's own
`environment` and, only when the event sent none, its `session_key` (the session id), so the
read applies the session's environment and the environment fixes exactly as for the facts
(`insights.FACT_ENVIRONMENT`); changing a session or adding a fix needs nothing rebuilt here.
Event setup, mappings, the dictionary and test-build exclusions are applied by the read.

Which parameters are *selected* (kept as columns, and so usable for grouping and filtering) and
which are summed is listed in KEYS and SUMS below: exactly what the readers group, filter or add up,
and nothing with unbounded values (ids, free text): a question that needs another parameter (or
a median, a distinct count of ids, a per-session or per-attempt answer) reads the facts as before.
To extend it for a game or a new reader, add an entry to KEYS or SUMS and bump VERSION: the
summary is then rebuilt from the facts by the worker, in short steps, and nothing reads it until
it has caught up to within `summaries.REFRESH_ROWS` facts of the newest (`_through`): the facts
newer than the kept rows are read live through the same grouping, which costs more than the
reader's own path, so a read far behind (after a deploy, a version bump, a layout swap or a
deletion) uses the facts as before. One long text (the ad plugin's last load error) is kept cut to
ERROR_TEXT characters, as the one reader that uses it cuts it too.

Rows are merged on arrival (`ON CONFLICT DO UPDATE`), so a player's day that spans several worker
chunks stays one row. A key that is absent is stored as an empty blob (`ABSENT`) because the key
columns are the primary key, and read back as NULL. Late events are not special: summaries follow
facts `id` (arrival) order and a late event just adds to its old day's row.

`scoped()` is the read: it builds a temporary table of plain columns for an event-name list, a date
range and the dashboard filters, from the kept rows of the whole UTC days in the range, the facts
newer than the kept rows (live, in the same snapshot) and the facts of the partial days at the
range's ends (live). A range with no whole UTC day, a facts layout without integer times, or a
game with irregular times does not use it (the caller reads the facts, as before).
"""

import logging
import sqlite3
from dataclasses import replace
from datetime import timedelta

from . import analytics, insights, segments, summaries, usage

log = logging.getLogger(__name__)
VERSION = 1
CATCH_UP_ROWS = summaries.CATCH_UP_ROWS
WORKER_ROWS = summaries.WORKER_ROWS
ABSENT = "x''"  # SQL: what a missing key value is stored as (a zero-length blob)
ERROR_TEXT = 100  # characters kept of a long text (the readers use no more)
DAY_US = 86_400_000_000

ANALYSIS = None  # in KEYS and SUMS: every event whose name ends in _ANALYSIS
HEALTH_COUNTERS = (
    "load_requests",
    "loaded",
    "load_failed",
    "requests",
    "not_ready",
    "blocked",
    "show_calls",
    "show_calls_failed",
    "displayed",
    "impressions",
    "recovered",
    "timeouts",
)

# Parameters kept as columns: (column, parameter, event names, characters kept or 0 for all).
KEYS = (
    ("state", "STATE", ANALYSIS, 0),
    ("format", "FORMAT", ("AD_ANALYSIS", "AD_HEALTH_ANALYSIS"), 0),
    ("placement", "PLACEMENT", ("AD_ANALYSIS",), 0),
    ("network", "NETWORK", ("AD_ANALYSIS",), 0),
    ("ad_unit", "AD_UNIT", ("AD_ANALYSIS",), 0),
    ("reason", "REASON", ("AD_ANALYSIS", "LEVEL_ANALYSIS", "IAP_ANALYSIS"), 0),
    ("load_error", "LAST_LOAD_ERROR", ("AD_HEALTH_ANALYSIS",), ERROR_TEXT),
    ("prev_exit_reason", "PREV_EXIT_REASON", ("APP_ANALYSIS",), 0),
    ("prev_exit", "PREV_EXIT", ("APP_ANALYSIS",), 0),
    ("prev_exit_ad", "PREV_EXIT_AD", ("APP_ANALYSIS",), 0),
    ("cause", "CAUSE", ("APP_ANALYSIS",), 0),
    ("powerups_used", "POWERUPS_USED", ("LEVEL_ANALYSIS",), 0),
    ("recovered", "RECOVERED", ("LEVEL_ANALYSIS",), 0),
    ("currency", "CURRENCY", ("ECONOMY_ANALYSIS",), 0),
    ("source", "SOURCE", ("ECONOMY_ANALYSIS", "POWERUP_ANALYSIS"), 0),
    ("powerup", "POWERUP", ("POWERUP_ANALYSIS",), 0),
    ("trig", "TRIGGER", ("POWERUP_ANALYSIS",), 0),
    ("tutorial", "TUTORIAL", ("TUTORIAL_ANALYSIS",), 0),
    ("screen", "SCREEN", ("SCREEN_ANALYSIS",), 0),
    ("action", "ACTION", ("SCREEN_ANALYSIS",), 0),
    ("closed_by", "CLOSED_BY", ("SCREEN_ANALYSIS",), 0),
    ("product", "PRODUCT", ("IAP_ANALYSIS",), 0),
    ("price_currency", "PRICE_CURRENCY", ("IAP_ANALYSIS",), 0),
)
# Numeric parameters added up per row: (column, parameter, event names, how). `real` and `int` sum
# the parameter cast to that type (NULL when none of the row's events sent one), `int0` counts a
# missing one as 0, `count` is how many of the row's events sent it.
SUMS = (
    ("revenue", "REVENUE", ("AD_ANALYSIS",), "real"),
    ("banner_revenue", "BANNER_REVENUE", ("LEVEL_ANALYSIS",), "real"),
    ("banner_impressions", "BANNER_IMPRESSIONS", ("LEVEL_ANALYSIS",), "int"),
    ("price", "PRICE", ("IAP_ANALYSIS",), "real"),
    ("amount", "AMOUNT", ("POWERUP_ANALYSIS",), "real"),
    ("amount_n", "AMOUNT", ("POWERUP_ANALYSIS",), "count"),
    *(
        (f"health_{name}", name.upper(), ("AD_HEALTH_ANALYSIS",), "int0")
        for name in HEALTH_COUNTERS
    ),
)
KEY_COLUMNS = tuple(column for column, *_ in KEYS)
SUM_COLUMNS = tuple(column for column, *_ in SUMS)
# The envelope values every row keeps (the dimensions the dashboard filters by, and the player).
BASE_COLUMNS = (
    "name",
    "day",
    "player",
    "app_version",
    "build",
    "country",
    "platform",
    "environment",
    "session_key",
)
PRIMARY_KEY = (*BASE_COLUMNS, *KEY_COLUMNS)
# What a reader's temporary table holds, in this order (scoped()): the dimensions are resolved
# (environment with fixes, 'unknown' for a missing version, build, country or platform).
READ_COLUMNS = (
    "day",
    "name",
    "player",
    "environment",
    "app_version",
    "build",
    "country",
    "platform",
    *KEY_COLUMNS,
    "events",
    "first_time",
    "last_time",
    *SUM_COLUMNS,
)


def _names(names):
    if names is ANALYSIS:
        return "substr(name, -9) = '_ANALYSIS'"  # case-sensitive, unlike LIKE
    marks = ", ".join(f"'{name}'" for name in names)
    return f"name = {marks}" if len(names) == 1 else f"name IN ({marks})"


def _param(key):
    return f"json_extract(params, '$.{key}')"


def _key_expression(entry, stored):
    _, param, names, cut = entry
    value = _param(param)
    if cut:
        value = (
            f"CASE WHEN typeof({value}) = 'text' THEN substr({value}, 1, {cut}) ELSE {value} END"
        )
    value = f"CASE WHEN {_names(names)} THEN {value} END"
    return f"coalesce({value}, {ABSENT})" if stored else value


def _sum_expression(entry):
    _, param, names, how = entry
    value = _param(param)
    inner = {
        "real": f"CAST({value} AS REAL)",
        "int": f"CAST({value} AS INTEGER)",
        "int0": f"coalesce(CAST({value} AS INTEGER), 0)",
        "count": f"CAST({value} AS REAL)",
    }[how]
    function = "count" if how == "count" else "sum"
    return f"{function}(CASE WHEN {_names(names)} THEN {inner} END)"  # a sum of nothing is NULL


def _table_sql():
    key = ",\n    ".join(f"{column} NOT NULL" for column in PRIMARY_KEY)
    sums = ",\n    ".join(SUM_COLUMNS)
    return f"""
CREATE TABLE IF NOT EXISTS player_day_events (
    {key},
    events INTEGER NOT NULL,
    first_time NOT NULL,
    last_time NOT NULL,
    {sums},
    PRIMARY KEY ({", ".join(PRIMARY_KEY)})
) WITHOUT ROWID;
"""


SCHEMA = _table_sql()


def _grouped_select(connection, stored):
    """The SELECT list (and GROUP BY positions) that turns facts into rows: `stored` gives the
    rows as they are kept (absent = ABSENT), else as readers see them (NULL, dimensions raw)."""
    time = analytics.time_column(connection)
    absent = (lambda value: f"coalesce({value}, {ABSENT})") if stored else (lambda value: value)
    base = [
        "name",
        "substr(client_ts, 1, 10)",
        absent("player"),
        absent("app_version"),
        absent("build"),
        absent("country"),
        absent("platform"),
        absent("environment"),
        absent("CASE WHEN environment IS NULL THEN session_id END"),
    ]
    keys = [_key_expression(entry, stored) for entry in KEYS]
    sums = [_sum_expression(entry) for entry in SUMS]
    expressions = [*base, *keys]
    return expressions, f"count(*), min({time}), max({time}), {', '.join(sums)}"


def _add(connection, low_id, high_id):
    """Add facts low_id < id <= high_id (inside the caller's transaction), merging into the
    rows already kept for the same key."""
    expressions, aggregates = _grouped_select(connection, stored=True)
    merge = ",\n".join(
        f"{column} = CASE WHEN {column} IS NULL THEN excluded.{column}"
        f" WHEN excluded.{column} IS NULL THEN {column} ELSE {column} + excluded.{column} END"
        for column in SUM_COLUMNS
    )
    connection.execute(
        f"""INSERT INTO player_day_events ({", ".join(PRIMARY_KEY)}, events, first_time,
                                           last_time, {", ".join(SUM_COLUMNS)})
            SELECT {", ".join(expressions)}, {aggregates}
            FROM analytics_facts WHERE id > ? AND id <= ?
            GROUP BY {", ".join(str(i + 1) for i in range(len(expressions)))}
            ON CONFLICT ({", ".join(PRIMARY_KEY)}) DO UPDATE SET
                events = events + excluded.events,
                first_time = min(first_time, excluded.first_time),
                last_time = max(last_time, excluded.last_time),
                {merge}""",
        (low_id, high_id),
    )


SUMMARY = summaries.Summary(
    name="event_days",
    version=VERSION,
    tables=("player_day_events",),
    ddl=SCHEMA,
    add=_add,
    setting="event_day_rollup",
    job="event counts by day",
)
enabled = SUMMARY.enabled
install = SUMMARY.install
refresh = SUMMARY.refresh
current = SUMMARY.current
behind = SUMMARY.behind


def catch_up(connection, max_rows=None, *, stop=None):
    return SUMMARY.catch_up(
        connection,
        max_rows=WORKER_ROWS if max_rows is None else max_rows,
        threshold=CATCH_UP_ROWS,
        stop=stop,
    )


# --- reading -------------------------------------------------------------------------------------

# The kept rows as readers see them (absent keys NULL), to resolve the environment and filter by
# the same SQL as the facts: scoped() copies the wanted rows into temp.event_days_kept first.
KEPT = replace(
    insights.ROLLUP,
    table="event_days_kept",
    environment=insights.FACT_ENVIRONMENT.replace("analytics_facts.", "event_days_kept."),
    dimensions={
        "environment": insights.FACT_ENVIRONMENT.replace("analytics_facts.", "event_days_kept."),
        **{
            name: f"coalesce({name}, 'unknown')"
            for name in ("app_version", "build", "country", "platform")
        },
    },
)


def whole_days(start, end):
    """(first_us, last_us) of the whole UTC days inside [start, end) as the facts' microsecond
    bounds compare them (`client_us >= first_us AND client_us < last_us`), or None when the
    range holds no whole day. The partial days before and after are read live."""
    try:
        low, high = analytics.bound_us(start), analytics.bound_us(end)
    except (TypeError, ValueError):
        return None
    first = -(-low // DAY_US) * DAY_US  # the first midnight at or after the start
    last = high // DAY_US * DAY_US  # the last midnight at or before the end
    if last <= first or not analytics.FIRST_US <= first < last <= analytics.LAST_US:
        return None
    return first, last, low, high


def _day(micros):
    return (analytics.EPOCH + timedelta(microseconds=micros)).strftime("%Y-%m-%d")


def refreshed(storage, game_id):
    """Add at most one chunk of new facts before a read, so the live tail stays short; the
    worker does the bulk (a rebuild after a deploy is never done inside a request)."""
    if not SUMMARY.enabled(storage.settings):
        return
    try:
        with storage.connect(storage.game_path(game_id)) as connection:
            connection.isolation_level = None
            SUMMARY.refresh(connection, max_rows=summaries.CHUNK_ROWS)
    except sqlite3.OperationalError as error:
        log.info("event counts by day not refreshed for %s: %s", game_id, error)


def _through(connection):
    """The kept rows' cursor when they can answer, else None (called inside the snapshot).

    A cursor at 0, or more than REFRESH_ROWS facts behind, is not used: every newer fact would go
    through the wide GROUP BY of the live tail, slower than the reader's own path.
    """
    ready, layout, irregular = analytics.facts_state(connection)
    if not ready or layout != analytics.SCHEMA_VERSION or irregular:
        return None
    through = SUMMARY.current(connection)
    if not through or summaries._newest(connection) - through > summaries.REFRESH_ROWS:
        return None
    return through


def scoped(storage, connection, source, start, end, filters, names, table="day_events"):
    """Copy the events called one of `names` in [start, end) into temp.<table> of READ_COLUMNS,
    one row per kept key (a row stands for `events` events); None when the kept rows can't give
    exactly the facts' answer, and the caller reads the facts.

    `names` is a list of event names or None for every event. The range's whole UTC days come from
    the kept rows plus the newer facts, its partial days from the facts; all in one snapshot.
    `filters` are the dashboard's (insights.where), segments included. Rows sharing a key may
    appear more than once: readers add `events` and the sum columns up.
    """
    if not (SUMMARY.enabled(storage.settings) and source.facts and source.integer_times):
        return None
    from . import history

    bounds = history.boundaries(connection)
    days = whole_days(start, end)
    if days is None:
        return None
    first, last, low, high = days
    plain = {key: value for key, value in (filters or {}).items() if key != "segments"}
    marks = ", ".join("?" * len(names)) if names is not None else ""
    with summaries.reading(connection, lambda: _through(connection), keep_temp=True) as through:
        if through is None:
            return None
        selection = (filters or {}).get("segments") or []
        segment_source = insights.pinned(connection, source) if bounds else insights.FACTS
        history.segment_guard(bounds, selection, segment_source)
        extra, extra_args = [], []
        for condition in selection:
            sql, values = segments.clause(condition, segment_source)
            extra.append(sql)
            extra_args += values
        connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
        connection.execute("DROP TABLE IF EXISTS temp.event_days_kept")
        restored = ", ".join(
            f"nullif({column}, {ABSENT}) AS {alias}"
            for column, alias in (
                ("player", "player"),
                ("app_version", "app_version"),
                ("build", "build"),
                ("country", "country"),
                ("platform", "platform"),
                ("environment", "environment"),
                ("session_key", "session_id"),
                *((key, key) for key in KEY_COLUMNS),
            )
        )
        named = f" AND name IN ({marks})" if names is not None else ""
        connection.execute(
            f"""CREATE TEMP TABLE event_days_kept AS
                SELECT name, day, {restored}, events, first_time, last_time,
                       {", ".join(SUM_COLUMNS)}
                FROM player_day_events WHERE day >= ? AND day < ?{named}""",
            [_day(first), _day(last), *(names or [])],
        )
        condition, args = insights.where(
            _day(first), _day(last), plain, source=KEPT, span="day >= ? AND day < ?"
        )
        dimensions = KEPT.dimensions
        select = ", ".join(
            [
                "day",
                "name",
                "player",
                f"{KEPT.environment} AS environment",
                *(f"{dimensions[name]} AS {name}" for name in insights.SCOPED_DIMENSIONS[1:]),
                *KEY_COLUMNS,
                "events",
                "first_time",
                "last_time",
                *SUM_COLUMNS,
            ]
        )
        connection.execute(
            f"""CREATE TEMP TABLE {table} AS
                SELECT {select} FROM event_days_kept
                WHERE {" AND ".join([condition, *extra])}""",
            [*args, *extra_args],
        )
        connection.execute("DROP TABLE temp.event_days_kept")
        expressions, aggregates = _grouped_select(connection, stored=False)
        facts = insights.FACTS
        live = ", ".join(
            [
                "substr(client_ts, 1, 10)",
                "name",
                "player",
                f"{facts.environment}",
                *(facts.dimensions[name] for name in insights.SCOPED_DIMENSIONS[1:]),
                *expressions[len(BASE_COLUMNS) :],
            ]
        )
        group = ", ".join(str(index + 1) for index in range(8 + len(KEYS)))
        # (time range, newer-than-cursor only): the whole days' facts above the kept rows, then the
        # partial days at both ends, whatever their ids.
        for lower, upper, newer in (
            (first, last, True),
            (low, first, False),
            (last, high, False),
        ):
            if lower >= upper:
                continue
            if not newer and bounds:
                clipped = history.clip(
                    connection, analytics.text_of_us(lower), analytics.text_of_us(upper), plain
                )
                lower = analytics.bound_us(clipped)
            condition, args = insights.where(
                lower, upper, plain, source=facts, span="client_us >= ? AND client_us < ?"
            )
            parts = [condition, *extra]
            parameters = [*args, *extra_args]
            if names is not None:
                parts.append(f"name IN ({marks})")
                parameters += names
            if newer:
                parts.append("id > ?")
                parameters.append(through)
            connection.execute(
                f"""INSERT INTO {table}
                    SELECT {live}, {aggregates}
                    FROM analytics_facts WHERE {" AND ".join(parts)} GROUP BY {group}""",
                parameters,
            )
    usage.mark("summary")
    return table
