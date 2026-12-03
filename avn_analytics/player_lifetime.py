"""Per-player lifetime rows beside the analytics facts: player pages stop replaying history.

Retention, churn risk, Acquisition and LTV, Who stays, Ad impact, the install-source segments and
the Players chips each used to read every event of every player they touch, often a player's whole
history. They need the same few lifetime facts of each player, and the days each player was active,
so this keeps them once, as the facts arrive (one `Summary`, one cursor, so the three tables always
describe the same facts):

- `player_summary`: one row per player (the facts' `player`, never another identity): first and last
  client and server time, events, the player's first `first_open` and first `ATTRIBUTION_ANALYSIS`
  Install event (the install source, campaign... exactly as sent) with the version, build,
  country, platform and environment that event carried, and lifetime sums and extremes: ad revenue
  (AD_ANALYSIS Revenue), banner revenue (LEVEL_ANALYSIS BANNER_REVENUE), the Players chips' `earned`
  (REVENUE + BANNER_REVENUE of AD and LEVEL events), the highest level started / completed, IAP
  purchases and clicks, ad shows. Every column is a sum, count, minimum or maximum, or the value of
  the earliest event (by client time, then facts `id`), so a chunk of new facts merges into it
  without reading the player's history again (the upsert in `_add`).
- `player_days`: rows per (player, UTC day, version, build, country, platform, reported environment)
  with the day's events, session starts (count, first and last time, and a mask of the UTC hours
  they fall in), revenue, purchases and ad shows. Rows are appended per chunk and never merged
  (a key spanning two chunks has two rows, which every read adds up, like activity.py). A fact
  without a player is kept too (player NULL), only so "the last day any data was sent" is
  exact. A fact that declares no environment of its own inherits its session's at read time, so
  such rows also carry the `session_id` (never for the rest); every other value is the
  fact's own, as sent.
- `player_values`: the distinct (player, event, STATE, parameter, value) pairs of the events the
  segments and chips ask about ("players who ever sent ATTRIBUTION_ANALYSIS with MEDIA_SOURCE X",
  "who saw a Show ad in FORMAT Y"): attribution parameters, and AD_ANALYSIS Show/Revenue FORMAT,
  NETWORK and CREATIVE_ID.

What is NOT kept per day is anything a later fact changes without being additive (a day's distinct
sessions, distinct AD_IDs): those readers keep their live path (see docs/analytics-pipeline.md).

Like activity.py, nothing here is read blindly: `reading()` yields a view of the kept rows plus the
newer facts worked out live in a snapshot, or None when the summary can't answer exactly (not
installed or behind by more than TAIL_LIMIT facts, stale after a deletion, facts layout other than
the current one, irregular times, AVN_PLAYER_ROLLUP off), and the callers then read the facts as
before. Event names, parameters and mappings are applied by the readers, never here.
"""

from contextlib import contextmanager
from dataclasses import dataclass

from . import analytics, summaries

VERSION = 1
TAIL_LIMIT = 300_000  # facts newer than the kept rows a read will work out live
MAX_TAIL_PLAYERS = 200_000

D = 86_400_000_000  # microseconds in a day
H = 3_600_000_000
ORDINAL_EPOCH = 719_163  # date.toordinal() of 1970-01-01

AD = "AD_ANALYSIS"
LEVEL = "LEVEL_ANALYSIS"
IAP = "IAP_ANALYSIS"
FIRST_OPEN = "first_open"
ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
# The parameters of an attribution event worth keeping per player (STATE tells "an install record
# exists"), and of AD_ANALYSIS Show / Revenue events for the Players chips.
ATTRIBUTION_PARAMS = ("MEDIA_SOURCE", "CAMPAIGN", "CHANNEL", "AD", "SITE_ID", "AF_STATUS", "STATE")
AD_PARAMS = ("FORMAT", "NETWORK", "CREATIVE_ID")
AD_STATES = ("Show", "Revenue")

TABLES = ("player_summary", "player_days", "player_values")


def schema(summary="player_summary", days="player_days", values="player_values", *, indexes=True):
    """The tables' DDL, under these names (temp ones for a read's live tail have no indexes)."""
    text = f"""
CREATE TABLE IF NOT EXISTS {summary} (
    player NOT NULL PRIMARY KEY,
    first_us INTEGER NOT NULL,
    last_us INTEGER NOT NULL,
    first_server_us INTEGER NOT NULL,
    last_server_us INTEGER NOT NULL,
    events INTEGER NOT NULL,
    opens INTEGER NOT NULL DEFAULT 0,
    open_us,
    open_id,
    open_version,
    open_build,
    open_country,
    open_platform,
    open_environment,
    open_session,
    installs INTEGER NOT NULL DEFAULT 0,
    install_us,
    install_id,
    media_source,
    campaign,
    channel,
    creative,
    site,
    status,
    click,
    campaign_max,
    ad_revenue REAL NOT NULL DEFAULT 0,
    banner_revenue REAL NOT NULL DEFAULT 0,
    earned REAL,
    started_level REAL,
    completed_level INTEGER,
    purchases INTEGER NOT NULL DEFAULT 0,
    purchase_us,
    iap_clicked INTEGER NOT NULL DEFAULT 0,
    ad_shows INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS {days} (
    player,
    day INTEGER NOT NULL,
    app_version,
    build,
    country,
    platform,
    environment,
    session_id,
    first_us INTEGER NOT NULL,
    events INTEGER NOT NULL,
    starts INTEGER NOT NULL,
    start_first_us,
    start_last_us,
    start_hours INTEGER NOT NULL,
    ad_revenue REAL NOT NULL,
    banner_revenue REAL NOT NULL,
    purchases INTEGER NOT NULL,
    ad_shows INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS {values} (
    player NOT NULL,
    src TEXT NOT NULL,
    state TEXT NOT NULL,
    param TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (src, param, value, state, player)
) WITHOUT ROWID;
"""
    if indexes:
        text += f"""
CREATE INDEX IF NOT EXISTS {days}_player ON {days}(player, day);
CREATE INDEX IF NOT EXISTS {days}_day ON {days}(day);
CREATE INDEX IF NOT EXISTS {values}_player ON {values}(player);
"""
    return text


SCHEMA = schema()


def _exprs(connection):
    """(client time, server time) as integer microseconds: the facts' columns in the current
    layout, else derived from their text (an older layout while it is migrated)."""
    if analytics.facts_state(connection)[1] == analytics.SCHEMA_VERSION:
        return "client_us", "server_us"
    return analytics.encode_sql("client_ts"), analytics.encode_sql("server_ts")


def _day(us):
    return f"(({us}) - ((({us}) % {D}) + {D}) % {D}) / {D}"


def _hour(us):
    return f"(((({us}) % {D}) + {D}) % {D}) / {H}"


def _p(key):
    return f"json_extract(params, '$.{key}')"


def _state():
    return _p("STATE")


def _greater(column):
    """The larger of the stored and the incoming value, either possibly NULL."""
    return (
        f"CASE WHEN {column} IS NULL THEN excluded.{column}"
        f" WHEN excluded.{column} IS NULL THEN {column}"
        f" WHEN excluded.{column} > {column} THEN excluded.{column} ELSE {column} END"
    )


def _lesser(column):
    return (
        f"CASE WHEN {column} IS NULL THEN excluded.{column}"
        f" WHEN excluded.{column} IS NULL THEN {column}"
        f" WHEN excluded.{column} < {column} THEN excluded.{column} ELSE {column} END"
    )


def _total(column):
    return (
        f"CASE WHEN {column} IS NULL THEN excluded.{column}"
        f" WHEN excluded.{column} IS NULL THEN {column}"
        f" ELSE {column} + excluded.{column} END"
    )


def _first_event(connection, summary, prefix, name, extra, fields, window, us, selected, *, count):
    """Take the earliest event of this kind per player in the chunk when it is earlier than the one
    the summary holds (kept in `<prefix>_us` and `<prefix>_id`), with the fields it carried."""
    earlier = f"s.{prefix}_us IS NULL OR (picked.us, picked.id) < (s.{prefix}_us, s.{prefix}_id)"
    assignments = ", ".join(
        f"{column} = CASE WHEN {earlier} THEN picked.{source} ELSE s.{column} END"
        for column, source in fields
    )
    connection.execute(
        f"""WITH picked AS (
                SELECT player, {us} AS us, id, {selected},
                       row_number() OVER (PARTITION BY player ORDER BY {us}, id) AS rank,
                       count(*) OVER (PARTITION BY player) AS n
                FROM analytics_facts
                WHERE {window} AND name='{name}'{extra} AND player IS NOT NULL)
            UPDATE {summary} AS s SET
                {count} = s.{count} + picked.n,
                {prefix}_us = CASE WHEN {earlier} THEN picked.us ELSE s.{prefix}_us END,
                {assignments}
            FROM picked WHERE picked.rank = 1 AND s.player = picked.player"""
    )


def add_rows(
    connection,
    low_id,
    high_id,
    *,
    summary="player_summary",
    days="player_days",
    values="player_values",
):
    """Add facts low_id < id <= high_id to these tables (inside the caller's transaction).

    The main tables take a chunk; a read's temp tables take the live tail the same way, so the
    live answer is built by the very statements that keep the rows.
    """
    us, server = _exprs(connection)
    window = f"id > {int(low_id)} AND id <= {int(high_id)}"
    # json_each has an `id` column too, so the values insert names the facts one
    qualified = f"analytics_facts.id > {int(low_id)} AND analytics_facts.id <= {int(high_id)}"
    state = _state()
    revenue = f"coalesce(CAST({_p('REVENUE')} AS REAL), 0)"
    banner = f"coalesce(CAST({_p('BANNER_REVENUE')} AS REAL), 0)"
    is_revenue = f"name='{AD}' AND {state}='Revenue'"
    is_started = f"name='{LEVEL}' AND {state}='Started'"
    is_completed = f"name='{LEVEL}' AND {state}='Completed'"
    is_purchase = f"name='{IAP}' AND {state}='Purchased'"
    connection.execute(
        f"""INSERT INTO {summary}
                (player, first_us, last_us, first_server_us, last_server_us, events,
                 campaign_max, ad_revenue, banner_revenue, earned, started_level,
                 completed_level, purchases, purchase_us, iap_clicked, ad_shows)
            SELECT player, min({us}), max({us}), min({server}), max({server}), count(*),
                   max(CASE WHEN name='{ATTRIBUTION}' AND {state}='Install'
                            THEN coalesce({_p("CAMPAIGN")}, {_p("MEDIA_SOURCE")}) END),
                   sum(CASE WHEN {is_revenue} THEN {revenue} ELSE 0 END),
                   sum(CASE WHEN name='{LEVEL}' THEN {banner} ELSE 0 END),
                   sum(CASE WHEN name IN ('{AD}', '{LEVEL}') THEN {revenue} + {banner} END),
                   max(CASE WHEN {is_started} THEN CAST({_p("LEVEL_NUMBER")} AS REAL) END),
                   max(CASE WHEN {is_completed} THEN CAST({_p("LEVEL_NUMBER")} AS INTEGER) END),
                   sum(CASE WHEN {is_purchase} THEN 1 ELSE 0 END),
                   min(CASE WHEN {is_purchase} THEN {us} END),
                   max(CASE WHEN name='{IAP}' AND {state}='Clicked' THEN 1 ELSE 0 END),
                   sum(CASE WHEN name='{AD}' AND {state}='Show' THEN 1 ELSE 0 END)
            FROM analytics_facts WHERE {window} AND player IS NOT NULL GROUP BY player
            ON CONFLICT(player) DO UPDATE SET
                first_us = min(first_us, excluded.first_us),
                last_us = max(last_us, excluded.last_us),
                first_server_us = min(first_server_us, excluded.first_server_us),
                last_server_us = max(last_server_us, excluded.last_server_us),
                events = events + excluded.events,
                campaign_max = {_greater("campaign_max")},
                ad_revenue = ad_revenue + excluded.ad_revenue,
                banner_revenue = banner_revenue + excluded.banner_revenue,
                earned = {_total("earned")},
                started_level = {_greater("started_level")},
                completed_level = {_greater("completed_level")},
                purchases = purchases + excluded.purchases,
                purchase_us = {_lesser("purchase_us")},
                iap_clicked = max(iap_clicked, excluded.iap_clicked),
                ad_shows = ad_shows + excluded.ad_shows""",
    )
    # The player's first first_open and first install record: the earliest event wins, by client
    # time then facts id (the order a scan by id breaks ties in).
    open_fields = (
        ("open_version", "app_version"),
        ("open_build", "build"),
        ("open_country", "country"),
        ("open_platform", "platform"),
        ("open_environment", "environment"),
        ("open_session", "session"),
        ("open_id", "id"),
    )
    _first_event(
        connection,
        summary,
        "open",
        FIRST_OPEN,
        "",
        open_fields,
        window,
        us,
        "app_version, build, country, platform, environment,"
        " CASE WHEN environment IS NULL THEN session_id END AS session",
        count="opens",
    )
    install_fields = tuple(
        (column, column)
        for column in ("media_source", "campaign", "channel", "creative", "site", "status", "click")
    ) + (("install_id", "id"),)
    selected = ", ".join(
        f"{_p(key)} AS {column}"
        for column, key in (
            ("media_source", "MEDIA_SOURCE"),
            ("campaign", "CAMPAIGN"),
            ("channel", "CHANNEL"),
            ("creative", "AD"),
            ("site", "SITE_ID"),
            ("status", "AF_STATUS"),
            ("click", "CLICK_TIME"),
        )
    )
    _first_event(
        connection,
        summary,
        "install",
        ATTRIBUTION,
        f" AND {state}='Install'",
        install_fields,
        window,
        us,
        selected,
        count="installs",
    )
    connection.execute(
        f"""INSERT INTO {days}
                (player, day, app_version, build, country, platform, environment, session_id,
                 first_us, events, starts, start_first_us, start_last_us, start_hours, ad_revenue,
                 banner_revenue, purchases, ad_shows)
            SELECT player, {_day(us)}, app_version, build, country, platform, environment,
                   CASE WHEN environment IS NULL THEN session_id END,
                   min({us}), count(*),
                   sum(name='session_start'),
                   min(CASE WHEN name='session_start' THEN {us} END),
                   max(CASE WHEN name='session_start' THEN {us} END),
                   coalesce(sum(DISTINCT CASE WHEN name='session_start'
                                              THEN 1 << ({_hour(us)}) END), 0),
                   sum(CASE WHEN {is_revenue} THEN {revenue} ELSE 0 END),
                   sum(CASE WHEN name='{LEVEL}' THEN {banner} ELSE 0 END),
                   sum(CASE WHEN {is_purchase} THEN 1 ELSE 0 END),
                   sum(CASE WHEN name='{AD}' AND {state}='Show' THEN 1 ELSE 0 END)
            FROM analytics_facts WHERE {window}
            GROUP BY player, {_day(us)}, app_version, build, country, platform, environment,
                     CASE WHEN environment IS NULL THEN session_id END"""
    )
    for event, keys, states in (
        (ATTRIBUTION, ATTRIBUTION_PARAMS, None),
        (AD, AD_PARAMS, AD_STATES),
    ):
        marks = ", ".join(f"'{key}'" for key in keys)
        only = (
            ""
            if states is None
            else f" AND CAST({state} AS TEXT) IN ({', '.join(repr(s) for s in states)})"
        )
        connection.execute(
            f"""INSERT OR IGNORE INTO {values} (player, src, state, param, value)
                SELECT DISTINCT player, name, coalesce(CAST({state} AS TEXT), ''), param.key,
                       CAST(param.value AS TEXT)
                FROM analytics_facts, json_each(analytics_facts.params) AS param
                WHERE {qualified} AND name='{event}'
                      AND player IS NOT NULL AND param.key IN ({marks})
                      AND param.value IS NOT NULL{only}"""
        )


def _add(connection, low_id, high_id):
    add_rows(connection, low_id, high_id)


SUMMARY = summaries.Summary(
    name="players",
    version=VERSION,
    tables=TABLES,
    ddl=SCHEMA,
    add=_add,
    setting="player_rollup",
    job="player rows",
)
TRIGGERS = SUMMARY.triggers
install = SUMMARY.install
refresh = SUMMARY.refresh
refreshed = SUMMARY.refreshed
behind = SUMMARY.behind
catch_up = SUMMARY.catch_up


def enabled(settings):
    """The kept rows may answer reads: AVN_PLAYER_ROLLUP is on and this server reads facts (the
    legacy read mode is the switch back to raw events, for everything)."""
    return bool(getattr(settings, "player_rollup", True)) and (
        getattr(settings, "analytics_read_mode", "facts") != "legacy"
    )


def current(connection):
    """The facts `id` the rows are kept up to when they are exact for reads, else None: the summary
    is current, the facts are in this release's layout with regular times (the rows hold integer
    microseconds)."""
    ready, layout, irregular = analytics.facts_state(connection)
    if not ready or irregular or layout != analytics.SCHEMA_VERSION:
        return None
    return SUMMARY.current(connection)


@dataclass(frozen=True)
class View:
    """What a read of the kept rows plus the newer facts looks like: three SQL table expressions
    (usable in FROM, aliased by the caller) and the cursor they hold."""

    through: int
    newest: int
    summary: str
    days: str
    values: str

    @property
    def tail(self):
        return self.newest - self.through


def _temp(connection):
    for name in ("pl_touched", "pl_summary", "pl_days", "pl_values"):
        connection.execute(f"DROP TABLE IF EXISTS temp.{name}")


def _build(connection, through, newest):
    if through == newest:
        return View(
            through, newest, "main.player_summary", "main.player_days", "main.player_values"
        )
    _temp(connection)
    connection.execute(
        f"""CREATE TEMP TABLE pl_touched AS SELECT DISTINCT player FROM analytics_facts
            WHERE id > {int(through)} AND player IS NOT NULL"""
    )
    if connection.execute("SELECT count(*) FROM temp.pl_touched").fetchone()[0] > MAX_TAIL_PLAYERS:
        _temp(connection)
        return None
    for statement in analytics._statements(
        schema("temp.pl_summary", "temp.pl_days", "temp.pl_values", indexes=False)
    ):
        connection.execute(statement)
    connection.execute(
        "INSERT INTO temp.pl_summary SELECT * FROM main.player_summary"
        " WHERE player IN (SELECT player FROM temp.pl_touched)"
    )
    add_rows(
        connection,
        through,
        newest,
        summary="temp.pl_summary",
        days="temp.pl_days",
        values="temp.pl_values",
    )
    return View(
        through,
        newest,
        "(SELECT * FROM main.player_summary"
        " WHERE player NOT IN (SELECT player FROM temp.pl_touched)"
        " UNION ALL SELECT * FROM temp.pl_summary)",
        "(SELECT * FROM main.player_days UNION ALL SELECT * FROM temp.pl_days)",
        "(SELECT * FROM main.player_values UNION SELECT * FROM temp.pl_values)",
    )


@contextmanager
def reading(connection, settings=None, *, source=None, keep_temp=False):
    """Yield a View of the player rows as of one snapshot, or None when they can't answer exactly.

    Everything read through the view must be consumed inside this block (or copied into a temp
    table with keep_temp, like insights.scope_events does). The kept rows and the facts newer than
    them are read in the same snapshot, and the newer facts are folded in by the same statements
    that keep the rows, so the answer equals reading every fact.
    """
    # `settings` or the `source` a read already has (players_kept: the setting is on and the facts
    # are read) say whether the kept rows may be used at all; the legacy read mode never does.
    if (settings is not None and not enabled(settings)) or (
        source is not None and not source.players_kept
    ):
        yield None
        return
    view = None
    with summaries.reading(connection, lambda: current(connection), keep_temp=keep_temp) as through:
        try:
            if through is not None:
                newest = summaries._newest(connection)
                if newest - through <= TAIL_LIMIT:
                    view = _build(connection, through, newest)
            yield view
        finally:
            if view is not None and view.tail:
                _temp(connection)


def day_text(day):
    """The UTC date text (YYYY-MM-DD) of a `day` number."""
    from datetime import date

    return date.fromordinal(day + ORDINAL_EPOCH).isoformat()


def day_sql(column="day"):
    """SQL: the UTC date text of a `day` number."""
    return f"date({column} * 86400, 'unixepoch')"


def us_text(column):
    """SQL: the text models.timestamp() wrote for these microseconds (the facts' client_ts)."""
    return analytics.decode_sql(column)


def days_source(alias, through=None, *, by="start"):
    """An insights.Source over the player_days rows (aliased `alias` in the caller's FROM), so
    insights.where() applies filters, test environments and segments to them exactly as it does
    to facts: the rows' dimensions are the facts' own, and the environment is worked out the same
    way (the session's, for a fact that declared none).

    by="start" makes the time range test the first session_start time of the row (a row without
    session starts is never in range); by="day" tests the start of the row's day; by="first" tests
    the time of the row's earliest event of any kind.
    """
    from .insights import FACT_ENVIRONMENT, Source

    environment = FACT_ENVIRONMENT.replace("analytics_facts.", f"{alias}.")
    time = {
        "start": f"{alias}.start_first_us",
        "day": f"({alias}.day * {D})",
        "first": f"{alias}.first_us",
    }[by]
    return Source(
        table=alias,
        player=f"{alias}.player",
        session=f"{alias}.session_id",
        environment=environment,
        dimensions={
            "environment": environment,
            **{
                name: f"coalesce({alias}.{name}, 'unknown')"
                for name in ("app_version", "build", "country", "platform")
            },
        },
        params="NULL",
        fields={name: f"{alias}.{name}" for name in ("session_id", "app_version", "build")},
        facts=True,
        time=time,
        server_time=time,
        integer_times=True,
        players_through=through,
    )


def open_source(alias, through=None):
    """An insights.Source over player_summary rows (aliased `alias`) that describes each player's
    first `first_open` event as an event: its time, version, build, country, platform and
    environment. insights.where() then applies a range, filters, test environments and segments to
    it exactly as it does to that event in the facts. Only exact for a player with one first_open
    (the callers read players with several from the facts)."""
    from .insights import FACT_ENVIRONMENT, Source

    environment = (
        FACT_ENVIRONMENT.replace("analytics_facts.environment", f"{alias}.open_environment")
        .replace("analytics_facts.session_id", f"{alias}.open_session")
        .replace("analytics_facts.platform", f"{alias}.open_platform")
        .replace("analytics_facts.app_version", f"{alias}.open_version")
        .replace("analytics_facts.build", f"{alias}.open_build")
    )
    return Source(
        table=alias,
        player=f"{alias}.player",
        session=f"{alias}.open_session",
        environment=environment,
        dimensions={
            "environment": environment,
            "app_version": f"coalesce({alias}.open_version, 'unknown')",
            "build": f"coalesce({alias}.open_build, 'unknown')",
            "country": f"coalesce({alias}.open_country, 'unknown')",
            "platform": f"coalesce({alias}.open_platform, 'unknown')",
        },
        params="NULL",
        facts=True,
        time=f"{alias}.open_us",
        server_time=f"{alias}.open_us",
        integer_times=True,
        players_through=through,
    )


def day_of(column):
    """SQL: the UTC date text (YYYY-MM-DD) of a time in integer microseconds."""
    return f"date(({_day(column)}) * 86400, 'unixepoch')"
