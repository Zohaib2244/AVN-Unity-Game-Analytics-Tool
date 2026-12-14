"""Per-player lifetime facts in ClickHouse, as grouped queries over the events.

Three kinds of per-player rows (read by retention starts, Acquisition, Ad impact, the
Players chips and the install-source segments), worked out when asked instead of kept:

- `summary_sql`: one row per player: first and last client and server time, events, the first
  `first_open` and the first ATTRIBUTION_ANALYSIS Install record (with the envelope and the
  install source they carried), ad and banner revenue, `earned`, the highest level started and
  completed, purchases, the store click, ad shows.
- `days_sql`: per player, UTC day, version, build, country, platform and environment as sent
  (and the session, for events that declared no environment): events, session starts (count,
  first and last time, the UTC hours they fell in), revenue, purchases, ad shows.
- `values_sql`: the distinct (player, event, STATE, parameter, value) of the install records and
  of the AD_ANALYSIS Show / Revenue events the chips ask about.

Values are as sent (parameter values as text); environment fixes, the viewer's offset and filters
are applied by the readers, as today. "The first" event of a kind is the earliest by client time,
then event ID.
"""

from . import filters
from .filters import Binder

AD = "AD_ANALYSIS"
LEVEL = "LEVEL_ANALYSIS"
IAP = "IAP_ANALYSIS"
FIRST_OPEN = "first_open"
ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
# The parameters of an attribution event worth reading per player (STATE tells "an install record
# exists"), and of AD_ANALYSIS Show / Revenue events for the Players chips.
ATTRIBUTION_PARAMS = ("MEDIA_SOURCE", "CAMPAIGN", "CHANNEL", "AD", "SITE_ID", "AF_STATUS", "STATE")
AD_PARAMS = ("FORMAT", "NETWORK", "CREATIVE_ID")
AD_STATES = ("Show", "Revenue")

KEY = "(events.client_time, events.event_id)"
INSTALL_FIELDS = (
    ("media_source", "MEDIA_SOURCE"),
    ("campaign", "CAMPAIGN"),
    ("channel", "CHANNEL"),
    ("creative", "AD"),
    ("site", "SITE_ID"),
    ("status", "AF_STATUS"),
    ("click", "CLICK_TIME"),
)
OPEN_FIELDS = ("version", "build", "country", "platform", "environment", "session")
SUMMARY_COLUMNS = (
    "player",
    "first_time",
    "last_time",
    "first_server_time",
    "last_server_time",
    "events",
    "opens",
    "open_time",
    "open_event",
    *(f"open_{name}" for name in OPEN_FIELDS),
    "installs",
    "install_time",
    "install_event",
    *(name for name, _ in INSTALL_FIELDS),
    "campaign_max",
    "ad_revenue",
    "banner_revenue",
    "earned",
    "started_level",
    "completed_level",
    "purchases",
    "purchase_time",
    "iap_clicked",
    "ad_shows",
)
DAY_KEYS = ("player", "day", "app_version", "build", "country", "platform", "environment")
DAY_COLUMNS = (
    *DAY_KEYS,
    "session_id",
    "first_time",
    "events",
    "starts",
    "start_first_time",
    "start_last_time",
    "start_hours",
    "ad_revenue",
    "banner_revenue",
    "purchases",
    "ad_shows",
)


def _state(b):
    return filters.param(b, "STATE")


def _is(b, name, state=None):
    test = f"events.name = {b.text(name)}"
    if state is not None:
        test += f" AND {filters.has(b, 'STATE')} AND {_state(b)} = {b.text(state)}"
    return test


def sqlite_integer(text):
    """SQLite's CAST(text AS INTEGER): the leading whole number of the text, else 0."""
    return f"toInt64OrZero(trimLeft(extract({text}, '^ *[+-]?[0-9]+')))"


def _sent(b, column):
    """An envelope column as sent: NULL when the event had none."""
    if column in ("country", "environment"):
        return f"events.{column}"
    return f"nullIf(events.{column}, '')"


def _envelope(b):
    """The environment the event declared (lower-cased, as the SQLite facts keep it) and the
    session, kept only for an event that declared none (it inherits its session's)."""
    return {
        "version": _sent(b, "app_version"),
        "build": _sent(b, "build"),
        "country": "events.country",
        "platform": _sent(b, "platform"),
        "environment": "lower(events.environment)",
        "session": "if(isNull(events.environment), nullIf(events.session_id, ''), NULL)",
    }


def _where(b, game_id, players=None):
    clauses = [f"events.game_id = {b.game(game_id)}"]
    if players is not None:
        clauses.append(f"events.player IN {b.texts(players)}")
    return " AND ".join(clauses)


def summary_sql(b, game_id, players=None, *, cohort=None, exact=False):
    """SQL: one lifetime row per player (SUMMARY_COLUMNS), restricted by IDs or a cohort query."""
    player_scope = _where(b, game_id, players)
    if cohort is not None:
        player_scope += f" AND events.player IN ({cohort})"
    revenue = f"ifNull({filters.real(b, 'REVENUE')}, 0)"
    banner = f"ifNull({filters.real(b, 'BANNER_REVENUE')}, 0)"
    is_open = _is(b, FIRST_OPEN)
    is_install = _is(b, ATTRIBUTION, "Install")
    envelope = _envelope(b)
    opened = ", ".join(envelope[name] for name in OPEN_FIELDS)
    installed = ", ".join(
        f"if({filters.has(b, key)}, {filters.param(b, key)}, NULL)" for _, key in INSTALL_FIELDS
    )
    first_open = f"argMinIf(({opened}), {KEY}, {is_open})"
    first_install = f"argMinIf(({installed}), {KEY}, {is_install})"
    campaign = (
        f"if({filters.has(b, 'CAMPAIGN')}, {filters.param(b, 'CAMPAIGN')},"
        f" if({filters.has(b, 'MEDIA_SOURCE')}, {filters.param(b, 'MEDIA_SOURCE')}, NULL))"
    )
    level_number = filters.real(b, "LEVEL_NUMBER")
    completed_number = (
        f"if({filters.has(b, 'LEVEL_NUMBER')},"
        f" {sqlite_integer(filters.param(b, 'LEVEL_NUMBER'))}, NULL)"
    )
    ad_or_level = f"events.name IN {b.texts([AD, LEVEL])}"
    return f"""
        SELECT player, first_time, last_time, first_server_time, last_server_time, events,
               opens, if(opens = 0, NULL, open_key.1) AS open_time,
               if(opens = 0, NULL, open_key.2) AS open_event,
               {
        ", ".join(
            f"if(opens = 0, NULL, open_row.{i + 1}) AS open_{name}"
            for i, name in enumerate(OPEN_FIELDS)
        )
    },
               installs, if(installs = 0, NULL, install_key.1) AS install_time,
               if(installs = 0, NULL, install_key.2) AS install_event,
               {
        ", ".join(
            f"if(installs = 0, NULL, install_row.{i + 1}) AS {name}"
            for i, (name, _) in enumerate(INSTALL_FIELDS)
        )
    },
               campaign_max, ad_revenue, banner_revenue, earned, started_level,
               completed_level, purchases, purchase_time, iap_clicked, ad_shows
        FROM (
            SELECT events.player AS player,
                   min(events.client_time) AS first_time,
                   max(events.client_time) AS last_time,
                   min(events.server_time) AS first_server_time,
                   max(events.server_time) AS last_server_time,
                   count() AS events,
                   countIf({is_open}) AS opens,
                   minIf({KEY}, {is_open}) AS open_key,
                   {first_open} AS open_row,
                   countIf({is_install}) AS installs,
                   minIf({KEY}, {is_install}) AS install_key,
                   {first_install} AS install_row,
                   maxOrNullIf({campaign}, {is_install}) AS campaign_max,
                   sumIf({revenue}, {_is(b, AD, "Revenue")}) AS ad_revenue,
                   sumIf({banner}, events.name = {b.text(LEVEL)}) AS banner_revenue,
                   if(countIf({ad_or_level}) = 0, NULL,
                      sumIf({revenue} + {banner}, {ad_or_level})) AS earned,
                   maxOrNullIf({level_number}, {_is(b, LEVEL, "Started")}) AS started_level,
                   maxOrNullIf({completed_number}, {_is(b, LEVEL, "Completed")})
                       AS completed_level,
                   countIf({_is(b, IAP, "Purchased")}) AS purchases,
                   minOrNullIf(events.client_time, {_is(b, IAP, "Purchased")}) AS purchase_time,
                   toUInt8(countIf({_is(b, IAP, "Clicked")}) > 0) AS iap_clicked,
                   countIf({_is(b, AD, "Show")}) AS ad_shows
            FROM events {"FINAL" if exact else ""}
            WHERE {player_scope} AND events.player != ''
            GROUP BY player
        )"""


def days_sql(b, game_id, players=None):
    """SQL: the per-day rows of DAY_COLUMNS (events without a player too, with player NULL)."""
    revenue = f"ifNull({filters.real(b, 'REVENUE')}, 0)"
    banner = f"ifNull({filters.real(b, 'BANNER_REVENUE')}, 0)"
    start = "events.name = 'session_start'"
    envelope = _envelope(b)
    return f"""
        SELECT nullIf(events.player, '') AS player, toDate(events.client_time) AS day,
               {envelope["version"]} AS app_version, {envelope["build"]} AS build,
               events.country AS country, {envelope["platform"]} AS platform,
               {envelope["environment"]} AS environment, {envelope["session"]} AS session_id,
               min(events.client_time) AS first_time, count() AS events,
               countIf({start}) AS starts,
               minOrNullIf(events.client_time, {start}) AS start_first_time,
               maxOrNullIf(events.client_time, {start}) AS start_last_time,
               groupBitOrIf(bitShiftLeft(toUInt32(1), toHour(events.client_time)), {start})
                   AS start_hours,
               sumIf({revenue}, {_is(b, AD, "Revenue")}) AS ad_revenue,
               sumIf({banner}, events.name = {b.text(LEVEL)}) AS banner_revenue,
               countIf({_is(b, IAP, "Purchased")}) AS purchases,
               countIf({_is(b, AD, "Show")}) AS ad_shows
        FROM events
        WHERE {_where(b, game_id, players)}
        GROUP BY player, day, app_version, build, country, platform, environment, session_id"""


def values_sql(b, game_id, players=None):
    """SQL: the distinct (player, src, state, param, value) rows of the install records (every
    ATTRIBUTION_PARAMS parameter) and of AD_ANALYSIS Show / Revenue events (AD_PARAMS)."""
    state = f"if({filters.has(b, 'STATE')}, {_state(b)}, '')"
    attribution = (
        f"events.name = {b.text(ATTRIBUTION)} AND has({b.texts(ATTRIBUTION_PARAMS)}, kv.1)"
    )
    ads = (
        f"events.name = {b.text(AD)} AND {filters.has(b, 'STATE')}"
        f" AND {_state(b)} IN {b.texts(AD_STATES)} AND has({b.texts(AD_PARAMS)}, kv.1)"
    )
    return f"""
        SELECT DISTINCT events.player AS player, events.name AS src, {state} AS state,
               kv.1 AS param, kv.2 AS value
        FROM events
        ARRAY JOIN arrayZip(mapKeys(events.params), mapValues(events.params)) AS kv
        WHERE {_where(b, game_id, players)} AND events.player != ''
          AND events.name IN {b.texts([ATTRIBUTION, AD])} AND (({attribution}) OR ({ads}))"""


def summary(clickhouse, game_id, players):
    """Lifetime rows of these players (a bounded list), as {player: {column: value}}."""
    b = Binder()
    rows = clickhouse.read(summary_sql(b, game_id, list(players)), b.values).result_rows
    return {row[0]: dict(zip(SUMMARY_COLUMNS, row, strict=True)) for row in rows}


def first_open_cohort_sql(b, game_id, start, end, chosen=None):
    """SQL: (pid, cday, first_time, country, platform, app_version) of the players whose first
    `first_open` under the filters falls in [start, end), with the dimensions of that event: the
    cohort of Acquisition and Ad impact."""
    scope = filters.Scope(b, game_id, start, end, chosen)
    key = KEY
    dimensions = ", ".join(
        filters.DIMENSIONS[name] for name in ("country", "platform", "app_version")
    )
    return f"""
        SELECT pid, toDate(first_key.1) AS cday, first_key.1 AS first_time,
               picked.1 AS country, picked.2 AS platform, picked.3 AS app_version
        FROM (
            SELECT events.player AS pid, min({key}) AS first_key,
                   argMin(({dimensions}), {key}) AS picked
            FROM {scope.from_sql}
            WHERE {scope.where} AND events.name = {b.text(FIRST_OPEN)}
              AND {filters.IDENTIFIED}
            GROUP BY pid
        )"""
