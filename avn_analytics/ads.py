"""Ad analysis: what ads earn, how healthy the ad networks are, and how ads are served.

Three reads over the events a game's ad plugin sends (the names are the AVN events standard's
`AD_ANALYSIS` plus the extra states and `AD_HEALTH_ANALYSIS` that some games send):

- `AD_ANALYSIS` with STATE Show, Closed, Revenue, Blocked or Failed. One ad is one AD_ID: it is
  asked for (Blocked when the game's own rules say no, Failed when no ad was available), shown
  (Show), dismissed (Closed) and, after that, paid (Revenue: NETWORK, REVENUE in USD, AD_UNIT).
  Revenue arrives after Closed and is not sent for every Show, so a show without revenue is
  counted, not hidden.
- `AD_HEALTH_ANALYSIS` Snapshot: counters per ad format over a short window (load requests,
  loaded, failed, shows, impressions...). Each snapshot covers its own window, so they add up.
- `LEVEL_ANALYSIS` results can carry BANNER_REVENUE and BANNER_IMPRESSIONS: banners are not
  AD_ANALYSIS events, so their money is read from there and reported apart.

A game that sends none of these gets `available: false` and a sentence saying so, never zeros.
Revenue is taken to be USD (only some networks say so).
"""

import json
import math
from collections import defaultdict
from contextlib import contextmanager
from statistics import median

from . import activity as hourly_rows
from . import event_days, insights, player_lifetime, player_reads
from .acquisition import _day_after, _over

AD_EVENT = "AD_ANALYSIS"
HEALTH_EVENT = "AD_HEALTH_ANALYSIS"
LEVEL_EVENT = "LEVEL_ANALYSIS"
REVENUE_GROUPS = (
    "format",
    "placement",
    "network",
    "ad_unit",
    "country",
    "platform",
    "app_version",
    "day",
)
HEALTH_GROUPS = ("format", "country", "platform", "app_version", "day")
SERVING_GROUPS = ("placement", "format")
HEALTH_COUNTERS = event_days.HEALTH_COUNTERS  # the kept rows' sums (event_days.SUMS)
# The newer plugin also reports each load (LoadSent, Loaded, LoadFailed) and the creative shown;
# those are not requests to show an ad, so "wanted" leaves them out.
LOAD_STATES = "('LoadSent', 'Loaded', 'LoadFailed', 'Creative')"
MIN_CREATIVE_SHOWS = 30  # below this a creative's "left after it" share is noise
MAX_LOAD_TIMES = 200_000
MAX_GAP_ROWS = 200_000
ERROR_TEXT = 100  # characters of a load error that identify it


def _ratio(part, whole, digits=4):
    return round(part / whole, digits) if whole else None


def _money(value):
    return round(value or 0.0, 6)


def _choice(value, allowed, default, what):
    value = value or default
    if value not in allowed:
        raise ValueError(f"{what} is one of: {', '.join(allowed)}.")
    return value


def _dimensions(source):
    return {
        "country": source.dimensions["country"],
        "platform": source.dimensions["platform"],
        "app_version": source.dimensions["app_version"],
    }


@contextmanager
def _connected(storage, game_id, connection=None):
    """The caller's connection when one is shared (so its ad_events table is reused), else a new
    one for this read."""
    if connection is not None:
        yield connection
        return
    with storage.connect(storage.game_path(game_id)) as opened:
        yield opened


def _ad_events(connection, source, start, end, filters, player=None):
    """The range's AD_ANALYSIS events (one player's, if named) as a temp table of plain columns.

    Several reads of one request ask for the same table: it is built once per connection and
    these arguments."""
    from . import history

    start = history.clip(connection, start, end, filters)
    key = json.dumps([source.table, start, end, filters, player], sort_keys=True, default=str)
    connection.execute("CREATE TEMP TABLE IF NOT EXISTS ad_events_key (key TEXT)")
    built = connection.execute("SELECT key FROM temp.ad_events_key").fetchone()
    if built is not None and built[0] == key:
        return
    condition, args = insights.where(start, end, filters, source=source)
    if player:
        condition += f" AND {source.player}=?"
        args = [*args, player]
    param = source.param
    dimensions = _dimensions(source)
    connection.execute("DROP TABLE IF EXISTS temp.ad_events")
    connection.execute(
        f"""CREATE TEMP TABLE ad_events AS
            SELECT client_ts, server_ts, substr(client_ts, 1, 10) AS day, {source.player} AS player,
                   CAST({param("LEVEL_NUMBER")} AS INTEGER) AS level,
                   {source.session} AS session_id,
                   {dimensions["country"]} AS country, {dimensions["platform"]} AS platform,
                   {dimensions["app_version"]} AS app_version,
                   {param("STATE")} AS state, {param("FORMAT")} AS format,
                   {param("PLACEMENT")} AS placement, {param("AD_ID")} AS ad_id,
                   {param("NETWORK")} AS network, {param("AD_UNIT")} AS ad_unit,
                   {param("REASON")} AS reason, CAST({param("REVENUE")} AS REAL) AS revenue,
                   CAST({param("SECONDS_ON_SCREEN")} AS REAL) AS seconds,
                   CAST({param("REWARDED")} AS INTEGER) AS rewarded,
                   CAST({param("LOAD_MS")} AS REAL) AS load_ms, {param("ERROR")} AS error,
                   {param("CREATIVE_ID")} AS creative_id
            FROM {source.table} WHERE name=? AND {condition}""",
        [AD_EVENT, *args],
    )
    connection.execute("DELETE FROM temp.ad_events_key")
    connection.execute("INSERT INTO temp.ad_events_key VALUES (?)", (key,))


def _absent(what, sends):
    return {
        "available": False,
        "note": f"No {what} in this range. The game may not send {sends}, or nothing was "
        "recorded for these dates and filters.",
    }


def _revenue_live(connection, source, start, end, filters, player, group_by, then_by):
    """What revenue() reads, from every AD_ANALYSIS event of the range (None if there is none)."""
    from . import history

    start = history.clip(connection, start, end, filters)
    _ad_events(connection, source, start, end, filters, player)
    counts = dict(
        connection.execute(
            """SELECT count(DISTINCT CASE WHEN state='Show' THEN ad_id END) AS shown,
                      count(DISTINCT CASE WHEN state='Revenue' THEN ad_id END) AS paid,
                      count(*) FILTER (WHERE state='Revenue') AS impressions,
                      sum(revenue) FILTER (WHERE state='Revenue') AS revenue,
                      count(DISTINCT CASE WHEN state='Revenue' THEN player END) AS players
               FROM ad_events"""
        ).fetchone()
    )
    if not connection.execute("SELECT 1 FROM ad_events LIMIT 1").fetchone():
        return None
    condition, args = insights.where(start, end, filters, source=source)
    param = source.param
    banner = dict(
        connection.execute(
            f"""SELECT sum(CAST({param("BANNER_IMPRESSIONS")} AS INTEGER)) AS impressions,
                       sum(CAST({param("BANNER_REVENUE")} AS REAL)) AS revenue
                FROM {source.table} WHERE name=? AND {condition}""",
            [LEVEL_EVENT, *args],
        ).fetchone()
    )
    active = dict(
        connection.execute(
            f"""SELECT count(DISTINCT player) AS players, count(*) AS player_days FROM (
                    SELECT DISTINCT substr(client_ts, 1, 10) AS day, {source.player} AS player
                    FROM {source.table} WHERE {condition} AND {source.player} IS NOT NULL)""",
            args,
        ).fetchone()
    )
    groups = [
        dict(row)
        for row in connection.execute(
            f"""SELECT {group_by} AS value, count(*) AS impressions, sum(revenue) AS revenue,
                       count(DISTINCT player) AS players
                FROM ad_events WHERE state='Revenue' GROUP BY value
                ORDER BY {"value" if group_by == "day" else "revenue DESC"} LIMIT 40"""
        )
    ]
    matrix = (
        [
            dict(row)
            for row in connection.execute(
                f"""SELECT {group_by} AS value, {then_by} AS then_value,
                           count(*) AS impressions, sum(revenue) AS revenue
                    FROM ad_events WHERE state='Revenue' GROUP BY 1, 2"""
            )
        ]
        if then_by
        else []
    )
    return counts, banner, active, groups, matrix


def _revenue_kept(storage, connection, source, start, end, filters, group_by, then_by):
    """The same from the kept per-player-day rows (event_days.py): the money, the groups, the banner
    sums and the active players. Only how many different ads were shown and paid (count of
    distinct AD_ID) needs each event, so that is counted from the events themselves, narrowly.
    Returns None when the kept rows can't answer (the caller reads the events), or has no ads."""
    if not event_days.scoped(storage, connection, source, start, end, filters, [AD_EVENT]):
        return None
    connection.execute("DROP TABLE IF EXISTS temp.ad_money")
    connection.execute(
        """CREATE TEMP TABLE ad_money AS
           SELECT player, country, platform, app_version, day, state, format, placement, network,
                  ad_unit, events, revenue FROM temp.day_events"""
    )
    if not connection.execute("SELECT 1 FROM ad_money LIMIT 1").fetchone():
        return False
    banner = event_days.scoped(storage, connection, source, start, end, filters, [LEVEL_EVENT])
    if not banner:
        return None
    banner = dict(
        connection.execute(
            "SELECT sum(banner_impressions) AS impressions, sum(banner_revenue) AS revenue"
            " FROM temp.day_events"
        ).fetchone()
    )
    table = insights.scope_events(
        connection, start, end, filters, table="ad_active", source=source, rollup=True
    )
    active = dict(
        connection.execute(
            f"""SELECT count(DISTINCT player) AS players, count(*) AS player_days FROM (
                    SELECT DISTINCT substr(client_ts, 1, 10) AS day, player
                    FROM {table} WHERE player IS NOT NULL)"""
        ).fetchone()
    )
    condition, args = insights.where(start, end, filters, source=source)
    param = source.param
    counts = dict(
        connection.execute(
            f"""SELECT count(DISTINCT CASE WHEN {param("STATE")}='Show' THEN {param("AD_ID")} END)
                           AS shown,
                       count(DISTINCT CASE WHEN {param("STATE")}='Revenue' THEN {param("AD_ID")}
                           END) AS paid
                FROM {source.table} WHERE name=? AND {condition}""",
            [AD_EVENT, *args],
        ).fetchone()
    )
    counts.update(
        connection.execute(
            """SELECT coalesce(sum(events) FILTER (WHERE state='Revenue'), 0) AS impressions,
                      sum(revenue) FILTER (WHERE state='Revenue') AS revenue,
                      count(DISTINCT CASE WHEN state='Revenue' THEN player END) AS players
               FROM ad_money"""
        ).fetchone()
    )
    groups = [
        dict(row)
        for row in connection.execute(
            f"""SELECT {group_by} AS value, sum(events) AS impressions, sum(revenue) AS revenue,
                       count(DISTINCT player) AS players
                FROM ad_money WHERE state='Revenue' GROUP BY value
                ORDER BY {"value" if group_by == "day" else "revenue DESC"} LIMIT 40"""
        )
    ]
    matrix = (
        [
            dict(row)
            for row in connection.execute(
                f"""SELECT {group_by} AS value, {then_by} AS then_value,
                           sum(events) AS impressions, sum(revenue) AS revenue
                    FROM ad_money WHERE state='Revenue' GROUP BY 1, 2"""
            )
        ]
        if then_by
        else []
    )
    return counts, banner, active, groups, matrix


def revenue(
    storage,
    game_id,
    start,
    end,
    filters,
    group_by=None,
    limit=15,
    then_by=None,
    player=None,
    connection=None,
):
    """Ad money: impressions, revenue, eCPM and revenue per player, in total and by group.

    then_by splits each group once more (network, then format): every group gets a `split` of
    the second dimension's values with their own impressions, revenue and eCPM.
    """
    group_by, then_by = revenue_choices(group_by, then_by)
    storage.get_game(game_id)
    if player is None:
        event_days.refreshed(storage, game_id)
        if storage.settings.activity_rollup:
            hourly_rows.refreshed(storage, game_id)
    with _connected(storage, game_id, connection) as connection:
        source = insights.read_source(storage, connection)
        data = None
        if player is None:
            data = _revenue_kept(
                storage, connection, source, start, end, filters, group_by, then_by
            )
        if data is None:
            data = _revenue_live(connection, source, start, end, filters, player, group_by, then_by)
    return revenue_answer(data, group_by, then_by, limit)


def revenue_choices(group_by, then_by):
    """The revenue grouping asked for: (group_by, then_by or None), checked."""
    group_by = _choice(group_by, REVENUE_GROUPS, "format", "group_by")
    if then_by:
        then_by = _choice(then_by, REVENUE_GROUPS, "format", "then_by")
        then_by = None if then_by == group_by else then_by
    return group_by, then_by


def _ecpm(revenue, impressions):
    """Revenue per 1000 impressions to the cent, or None without impressions. The sum is cut to
    nine decimals first: added in another order (SQLite vs ClickHouse) it can differ in its last
    bit, which flipped a value sitting at half a cent (11.445 -> 11.44 or 11.45)."""
    if not impressions:
        return None
    return round(round(revenue or 0.0, 9) / impressions * 1000, 2)


def revenue_answer(data, group_by, then_by, limit):
    """revenue()'s answer from (counts, banner, active, groups, matrix), or None for no ads."""
    if not data:
        return _absent("ad events", "AD_ANALYSIS")
    counts, banner, activity, groups, matrix = data
    groups = groups[: max(1, min(int(limit), 40))]
    full = counts["revenue"] or 0.0
    banner_money = banner["revenue"] or 0.0
    total = full + banner_money
    result = {
        "available": True,
        "currency": "USD (assumed: only some networks state it)",
        "full_screen": {
            "impressions": counts["impressions"],
            "revenue": _money(full),
            "ecpm": _ecpm(full, counts["impressions"]),
            "players_paid_for": counts["players"],
        },
        "banner": {
            "impressions": banner["impressions"] or 0,
            "revenue": _money(banner_money),
            "ecpm": _ecpm(banner_money, banner["impressions"]),
            "note": "Banners are not AD_ANALYSIS events; this is read from the level results.",
        },
        "total_revenue": _money(total),
        "active_players": activity["players"],
        "revenue_per_active_player": round(total / activity["players"], 4)
        if activity["players"]
        else None,
        "arpdau": round(total / activity["player_days"], 4) if activity["player_days"] else None,
        "arpdau_means": "revenue per active player per day (total revenue / player-days)",
        "ads_shown": counts["shown"],
        "ads_shown_with_revenue_reported": counts["paid"],
        "share_of_shows_with_revenue": _ratio(counts["paid"], counts["shown"]),
        "group_by": group_by,
        "groups": [
            {
                "value": row["value"],
                "impressions": row["impressions"],
                "revenue": _money(row["revenue"]),
                "ecpm": _ecpm(row["revenue"], row["impressions"]),
                "players": row["players"],
                "share_of_full_screen_revenue": _ratio(row["revenue"] or 0, full),
            }
            for row in groups
        ],
    }
    if then_by:
        totals = defaultdict(float)
        for cell in matrix:
            totals[cell["then_value"]] += cell["revenue"] or 0.0
        result["then_by"] = then_by
        result["then_values"] = [
            value for value, _ in sorted(totals.items(), key=lambda item: -item[1])[:5]
        ]
        for group in result["groups"]:
            group["split"] = {
                str(cell["then_value"]): {
                    "impressions": cell["impressions"],
                    "revenue": _money(cell["revenue"]),
                    "ecpm": _ecpm(cell["revenue"], cell["impressions"]),
                }
                for cell in matrix
                if cell["value"] == group["value"]
            }
    if not counts["impressions"]:
        result["note"] = (
            "Ads were recorded but no Revenue events: this game may not send AD_ANALYSIS Revenue."
        )
    return result


def _health_table(storage, connection, source, start, end, filters):
    """The range's AD_HEALTH_ANALYSIS snapshots as temp.ad_health: one row stands for `events`
    snapshots (the kept per-player-day rows, event_days.py) or is one snapshot (events = 1);
    every count below adds `events` up and every counter is a sum."""
    connection.execute("DROP TABLE IF EXISTS temp.ad_health")
    if event_days.scoped(storage, connection, source, start, end, filters, [HEALTH_EVENT]):
        counters = ", ".join(f"health_{name} AS {name}" for name in HEALTH_COUNTERS)
        connection.execute(
            f"""CREATE TEMP TABLE ad_health AS
                SELECT day, player, country, platform, app_version, format, load_error AS error,
                       events, {counters}
                FROM temp.day_events"""
        )
        return
    from . import history

    start = history.clip(connection, start, end, filters)
    condition, args = insights.where(start, end, filters, source=source)
    param = source.param
    dimensions = _dimensions(source)
    counters = ", ".join(
        f"coalesce(CAST({param(name.upper())} AS INTEGER), 0) AS {name}" for name in HEALTH_COUNTERS
    )
    connection.execute(
        f"""CREATE TEMP TABLE ad_health AS
            SELECT substr(client_ts, 1, 10) AS day, {source.player} AS player,
                   {dimensions["country"]} AS country, {dimensions["platform"]} AS platform,
                   {dimensions["app_version"]} AS app_version,
                   {param("FORMAT")} AS format, {param("LAST_LOAD_ERROR")} AS error,
                   1 AS events, {counters}
            FROM {source.table} WHERE name=? AND {condition}""",
        [HEALTH_EVENT, *args],
    )


def _health_row(row):
    row = dict(row)
    return {
        "snapshots": row["snapshots"],
        "players": row["players"],
        "load_requests": row["load_requests"],
        "loaded": row["loaded"],
        "load_failed": row["load_failed"],
        "load_success_rate": _ratio(row["loaded"], row["loaded"] + row["load_failed"]),
        "load_failure_rate": _ratio(row["load_failed"], row["loaded"] + row["load_failed"]),
        "ad_requests": row["requests"],
        "not_ready": row["not_ready"],
        "not_ready_rate": _ratio(row["not_ready"], row["requests"]),
        "blocked_by_game_rules": row["blocked"],
        "show_calls": row["show_calls"],
        "show_calls_failed": row["show_calls_failed"],
        "displayed": row["displayed"],
        "displayed_per_show_call": _ratio(row["displayed"], row["show_calls"]),
        "impressions": row["impressions"],
        "recovered": row["recovered"],
        "timeouts": row["timeouts"],
    }


def health(storage, game_id, start, end, filters, group_by=None, limit=15, connection=None):
    """Whether ads load and show: network health counters by format, with the usual errors."""
    group_by = _choice(group_by, HEALTH_GROUPS, "format", "group_by")
    storage.get_game(game_id)
    sums = ", ".join(f"sum({name}) AS {name}" for name in HEALTH_COUNTERS)
    event_days.refreshed(storage, game_id)
    with _connected(storage, game_id, connection) as connection:
        source = insights.read_source(storage, connection)
        _health_table(storage, connection, source, start, end, filters)
        if not connection.execute("SELECT 1 FROM ad_health LIMIT 1").fetchone():
            return _absent("ad health snapshots", "AD_HEALTH_ANALYSIS")
        total = connection.execute(
            "SELECT sum(events) AS snapshots, count(DISTINCT player) AS players, "
            f"{sums} FROM ad_health"
        ).fetchone()
        groups = connection.execute(
            f"""SELECT {group_by} AS value, sum(events) AS snapshots,
                       count(DISTINCT player) AS players, {sums}
                FROM ad_health GROUP BY value
                ORDER BY {"value" if group_by == "day" else "load_requests DESC"} LIMIT ?""",
            (max(1, min(int(limit), 40)),),
        ).fetchall()
        errors = connection.execute(
            f"""SELECT substr(error, 1, {ERROR_TEXT}) AS error, format, sum(events) AS snapshots,
                       count(DISTINCT player) AS players
                FROM ad_health WHERE error IS NOT NULL AND error != ''
                GROUP BY 1, 2 ORDER BY snapshots DESC LIMIT 10"""
        ).fetchall()
    return health_answer(total, groups, errors, group_by)


def health_answer(total, groups, errors, group_by):
    """health()'s answer from its total row, group rows and last load errors."""
    return {
        "available": True,
        "means": (
            "Each snapshot covers a short window and its counts are added up here. "
            "load_success_rate = loaded / (loaded + load_failed): the plugin also counts loads "
            "the game did not ask for (refreshes, preloads), so load_requests can be lower than "
            "loaded and is shown only as a raw count."
        ),
        "total": _health_row(total),
        "group_by": group_by,
        "groups": [{"value": row["value"], **_health_row(row)} for row in groups],
        "last_load_errors": [dict(row) for row in errors],
    }


def serving(storage, game_id, start, end, filters, group_by=None, limit=15, connection=None):
    """How the game asks for ads: wanted, shown, held back by its rules, failed, and the pacing."""
    group_by = _choice(group_by, SERVING_GROUPS, "placement", "group_by")
    storage.get_game(game_id)
    with _connected(storage, game_id, connection) as connection:
        source = insights.read_source(storage, connection)
        _ad_events(connection, source, start, end, filters)
        if not connection.execute("SELECT 1 FROM ad_events LIMIT 1").fetchone():
            return _absent("ad events", "AD_ANALYSIS")
        rows = connection.execute(
            f"""SELECT {group_by} AS value,
                       count(DISTINCT ad_id) AS wanted,
                       count(DISTINCT CASE WHEN state='Show' THEN ad_id END) AS shown,
                       count(DISTINCT CASE WHEN state='Closed' THEN ad_id END) AS closed,
                       count(DISTINCT CASE WHEN state='Revenue' THEN ad_id END) AS paid,
                       count(DISTINCT CASE WHEN state='Blocked' THEN ad_id END) AS blocked,
                       count(DISTINCT CASE WHEN state='Failed' THEN ad_id END) AS failed,
                       count(DISTINCT CASE WHEN state='Closed' AND rewarded=1 THEN ad_id END)
                           AS rewarded,
                       count(DISTINCT CASE WHEN state='Closed' AND rewarded IS NOT NULL THEN ad_id
                           END) AS rewarded_asked,
                       avg(CASE WHEN state='Closed' THEN seconds END) AS seconds
                FROM ad_events WHERE ad_id IS NOT NULL AND state NOT IN {LOAD_STATES}
                GROUP BY value ORDER BY wanted DESC LIMIT ?""",
            (max(1, min(int(limit), 40)),),
        ).fetchall()
        reasons = connection.execute(
            f"""SELECT {group_by} AS value, state, coalesce(reason, 'unspecified') AS reason,
                       count(DISTINCT ad_id) AS ads
                FROM ad_events WHERE state IN ('Blocked', 'Failed') AND ad_id IS NOT NULL
                GROUP BY 1, 2, 3 ORDER BY ads DESC"""
        ).fetchall()
        condition, args = insights.where(start, end, filters, source=source)
        sessions = connection.execute(
            f"SELECT count(DISTINCT {source.session}) FROM {source.table} WHERE {condition}", args
        ).fetchone()[0]
        shows = connection.execute(
            "SELECT count(DISTINCT ad_id) FROM ad_events WHERE state='Show'"
        ).fetchone()[0]
        gaps = [
            row[0]
            for row in connection.execute(
                """SELECT (julianday(client_ts) - julianday(previous)) * 86400.0 FROM (
                       SELECT client_ts, lag(client_ts) OVER (
                                  PARTITION BY session_id ORDER BY client_ts) AS previous
                       FROM ad_events WHERE state='Show' AND format='Interstitial'
                             AND session_id IS NOT NULL)
                   WHERE previous IS NOT NULL LIMIT ?""",
                (MAX_GAP_ROWS,),
            )
        ]
    return serving_answer(
        rows, reasons, sessions, shows, len(gaps), median(gaps) if gaps else None, group_by
    )


def serving_answer(rows, reasons, sessions, shows, gap_count, gap_median, group_by):
    """serving()'s answer from its group rows, Blocked/Failed reasons, the range's sessions, the
    ads shown, and the gaps between interstitials in one session (how many, their median)."""
    by_value = {}
    for row in reasons:
        by_value.setdefault(row["value"], {}).setdefault(row["state"], {})[row["reason"]] = row[
            "ads"
        ]
    return {
        "available": True,
        "means": (
            "wanted = ads the game tried to show; shown = the ad started; blocked = the game's "
            "own rules held it back (cooldown, level gate...); failed = no ad was available. "
            "closed = the player dismissed it; with_revenue = a Revenue event followed."
        ),
        "group_by": group_by,
        "groups": [
            {
                "value": row["value"],
                "wanted": row["wanted"],
                "shown": row["shown"],
                "shown_share": _ratio(row["shown"], row["wanted"]),
                "blocked": row["blocked"],
                "blocked_by": by_value.get(row["value"], {}).get("Blocked", {}),
                "failed": row["failed"],
                "failed_by": by_value.get(row["value"], {}).get("Failed", {}),
                "closed": row["closed"],
                "with_revenue": row["paid"],
                "reward_given_share": _ratio(row["rewarded"], row["rewarded_asked"])
                if row["rewarded_asked"]
                else None,
                "average_seconds_on_screen": round(row["seconds"], 1) if row["seconds"] else None,
            }
            for row in rows
        ],
        "pacing": {
            "sessions": sessions,
            "ads_shown_per_session": round(shows / sessions, 2) if sessions else None,
            "interstitials_in_same_session_gaps": gap_count,
            "median_seconds_between_interstitials": round(gap_median, 1)
            if gap_median is not None
            else None,
        },
    }


# --- does ad exposure hurt the game? -------------------------------------------------------------

APP_EVENT = "APP_ANALYSIS"
FIRST_OPEN = "first_open"
EXPOSURE_BUCKETS = (("0", 0, 0), ("1-3", 1, 3), ("4-8", 4, 8), ("9+", 9, None))
IMPACT_RETENTION_DAYS = (1, 7)
MAX_IMPACT_PLAYERS = 200_000
MAX_AWAY_ROWS = 200_000


def _percentile(values, fraction):
    """Nearest-rank percentile of a list of numbers (None when empty)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _leaving_on_ads(connection, source, start, end, filters):
    """Background and Foreground events by cause, and launches that followed an ad on screen."""
    condition, args = insights.where(start, end, filters, source=source)
    param = source.param
    connection.execute("DROP TABLE IF EXISTS temp.app_events")
    connection.execute(
        f"""CREATE TEMP TABLE app_events AS
            SELECT {param("STATE")} AS state, {param("CAUSE")} AS cause,
                   CAST({param("AWAY_SECONDS")} AS REAL) AS away,
                   {param("PREV_EXIT_AD")} AS exit_ad, {param("PREV_EXIT_REASON")} AS reason
            FROM {source.table} WHERE name=? AND {condition}""",
        [APP_EVENT, *args],
    )
    if not connection.execute("SELECT 1 FROM app_events LIMIT 1").fetchone():
        return _absent("app events", "APP_ANALYSIS")
    backgrounds = connection.execute(
        "SELECT coalesce(cause, 'unspecified') AS cause, count(*) AS events FROM app_events "
        "WHERE state='Background' GROUP BY 1 ORDER BY events DESC, cause"
    ).fetchall()
    total = sum(row["events"] for row in backgrounds)
    away = [
        row[0]
        for row in connection.execute(
            "SELECT away FROM app_events WHERE state='Foreground' AND cause='Ad' "
            "AND away IS NOT NULL LIMIT ?",
            (MAX_AWAY_ROWS,),
        )
    ]
    launches = connection.execute(
        "SELECT count(*) FROM app_events WHERE state='Launch'"
    ).fetchone()[0]
    on_ad = connection.execute(
        """SELECT exit_ad AS format, coalesce(reason, 'unknown') AS reason, count(*) AS launches
           FROM app_events WHERE state='Launch' AND exit_ad IS NOT NULL
                 AND exit_ad NOT IN ('None', '') GROUP BY 1, 2 ORDER BY launches DESC, reason"""
    ).fetchall()
    return leaving_answer(backgrounds, away, launches, on_ad, total)


def leaving_answer(backgrounds, away, launches, on_ad, total, away_stats=None):
    formats = {}
    for row in on_ad:
        entry = formats.setdefault(row["format"], {"launches": 0, "previous_exit_reasons": {}})
        entry["launches"] += row["launches"]
        entry["previous_exit_reasons"][row["reason"]] = row["launches"]
    for entry in formats.values():
        entry["share_of_launches"] = _ratio(entry["launches"], launches)
    after_ad = sum(entry["launches"] for entry in formats.values())
    return {
        "available": True,
        "leaving_the_app": {
            "backgrounds": total,
            "by_cause": {
                row["cause"]: {"events": row["events"], "share": _ratio(row["events"], total)}
                for row in backgrounds
            },
        },
        "coming_back_from_an_ad": {
            **(
                away_stats
                if away_stats is not None
                else {
                    "events": len(away),
                    "median_away_seconds": round(median(away), 1) if away else None,
                    "p90_away_seconds": round(_percentile(away, 0.9), 1) if away else None,
                }
            ),
        },
        "launches_after_an_ad_on_screen": {
            "launches": launches,
            "after_an_ad": after_ad,
            "share_of_launches": _ratio(after_ad, launches),
            "by_format": dict(sorted(formats.items(), key=lambda item: -item[1]["launches"])),
        },
    }


def _first_day_retention(connection, source, start, end, filters):
    """Day 1 and day 7 retention of new players by how many ads they saw on their first day."""
    condition, args = insights.where(start, end, filters, source=source)
    table, player, param = source.table, source.player, source.param
    # The kept player rows (player_lifetime.py) give the cohort and the days each player was
    # active; the ads shown on the first day are then read through the player index.
    kept_days = (
        player_reads.impact_cohort(connection, source, start, end, filters, MAX_IMPACT_PLAYERS)
        if source.players_kept
        else None
    )
    first_day_only = (
        f"AND {source.time} >= impact_cohort.cday_us"
        f" AND {source.time} < impact_cohort.cday_us + {player_lifetime.D}"
        if kept_days is not None
        else "AND substr(client_ts, 1, 10) = impact_cohort.cday"
    )
    from . import history

    if kept_days is None or history.clip(connection, start, end, filters) != start:
        if error := history.unavailable(connection):
            return error.answer
    if kept_days is None:
        connection.execute("DROP TABLE IF EXISTS temp.impact_cohort")
        connection.execute(
            f"""CREATE TEMP TABLE impact_cohort AS
                SELECT {player} AS pid, substr(min(client_ts), 1, 10) AS cday
                FROM {table} WHERE name=? AND {condition} AND {player} IS NOT NULL
                GROUP BY pid LIMIT {MAX_IMPACT_PLAYERS}""",
            [FIRST_OPEN, *args],
        )
    if not connection.execute("SELECT 1 FROM impact_cohort LIMIT 1").fetchone():
        return _absent("first opens", "first_open (sent by the SDK)")
    cohort = [dict(row) for row in connection.execute("SELECT pid, cday FROM impact_cohort")]
    shown = dict(
        connection.execute(
            f"""SELECT impact_cohort.pid, count(DISTINCT {param("AD_ID")})
                FROM {table} JOIN impact_cohort ON {player} = impact_cohort.pid
                WHERE name=? AND {param("STATE")}='Show' {first_day_only}
                GROUP BY impact_cohort.pid""",
            [AD_EVENT],
        ).fetchall()
    )
    days = defaultdict(set)
    if kept_days is not None:
        days.update(kept_days)
    else:
        for pid, day in connection.execute(
            f"""SELECT DISTINCT impact_cohort.pid, substr(client_ts, 1, 10)
                FROM {table} JOIN impact_cohort ON {player} = impact_cohort.pid"""
        ):
            days[pid].add(day)
    newest = source.text(f"max({source.time})")  # through the time index, not every row
    last_day = connection.execute(f"SELECT substr({newest}, 1, 10) FROM {table}").fetchone()[0]
    for item in cohort:
        item["ads"] = shown.get(item["pid"], 0)
    return impact_retention_answer(cohort, days, last_day)


def impact_retention_answer(cohort, days, last_day):
    buckets = []
    for label, low, high in EXPOSURE_BUCKETS:
        members = [
            item for item in cohort if item["ads"] >= low and (high is None or item["ads"] <= high)
        ]
        row = {"ads_seen_on_first_day": label, "players": len(members)}
        for offset in IMPACT_RETENTION_DAYS:
            eligible = [item for item in members if _over(item, offset, last_day)]
            returned = sum(
                1 for item in eligible if _day_after(item["cday"], offset) in days[item["pid"]]
            )
            row[f"day_{offset}"] = {
                "eligible_players": len(eligible),
                "returned": returned,
                "rate": _ratio(returned, len(eligible)),
            }
        buckets.append(row)
    return {
        "available": True,
        "cohort_players": len(cohort),
        "means": (
            "Players who opened the game for the first time in the range, by the number of "
            "different ads shown on their first day (Show events). Day N is the share who came "
            "back on exactly that day after their first open; only players whose day N is "
            "already over are counted. This shows association, not cause: players who play "
            "more on day one also see more ads, so heavier players land in the higher buckets."
        ),
        "buckets": buckets,
    }


def impact(storage, game_id, start, end, filters):
    """Whether ads cost players: leaving the app on an ad, and first-day ads against retention."""
    storage.get_game(game_id)
    player_lifetime.refreshed(storage, game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = insights.read_source(storage, connection)
        leaving = _leaving_on_ads(connection, source, start, end, filters)
        retention = _first_day_retention(connection, source, start, end, filters)
    return impact_answer(leaving, retention)


def impact_answer(leaving, retention):
    if not leaving["available"] and not retention["available"]:
        if retention.get("history_from"):
            return retention
        return _absent("app events or first opens", "APP_ANALYSIS or first_open")
    return {
        "available": True,
        "means": (
            "Two reads. leaving_the_app: how often players leave the app and why (cause Ad = "
            "an ad took them away), how long they were away after an ad, and how many launches "
            "came after a run that ended while an ad was on screen (the previous run was "
            "closed or killed on an ad). first_day_retention: day 1 and day 7 retention of new "
            "players by how many ads they saw on their first day, as association, not cause."
        ),
        "leaving_on_ads": leaving,
        "first_day_retention": retention,
    }


def delivery(storage, game_id, start, end, filters):
    """From wanted to shown, per format: what the game asked for and lost (serving), whether the
    networks loaded (health), and how long loads took where the game's ad plugin reports them."""
    times, errors = {}, []
    with storage.connect(storage.game_path(game_id)) as connection:
        served = serving(storage, game_id, start, end, filters, "format", connection=connection)
        healthy = health(storage, game_id, start, end, filters, "format", connection=connection)
        source = insights.read_source(storage, connection)
        _ad_events(connection, source, start, end, filters)
        loads = defaultdict(list)
        for row in connection.execute(
            f"""SELECT format, load_ms FROM ad_events
                WHERE state='Loaded' AND load_ms IS NOT NULL LIMIT {MAX_LOAD_TIMES}"""
        ):
            loads[row["format"]].append(row["load_ms"])
        for name, values in loads.items():
            values.sort()
            times[name] = {
                "loads": len(values),
                "median_ms": round(_percentile(values, 0.5)),
                "p90_ms": round(_percentile(values, 0.9)),
            }
        errors = [
            dict(row)
            for row in connection.execute(
                f"""SELECT format, substr(coalesce(error, reason, 'unspecified'), 1, {ERROR_TEXT})
                           AS error, count(*) AS loads, count(DISTINCT player) AS players
                    FROM ad_events WHERE state='LoadFailed' GROUP BY 1, 2
                    ORDER BY loads DESC LIMIT 10"""
            )
        ]
    return delivery_answer(served, healthy, times, errors)


def delivery_answer(served, healthy, times, errors):
    return {
        "available": bool(served.get("available") or healthy.get("available")),
        "serving": served,
        "health": healthy,
        "load_times": times,
        "load_times_sent": bool(times),
        "load_failures": errors,
    }


def creatives(storage, game_id, start, end, filters, limit=20):
    """The ads players leave on: per creative, how often no level was played after it in that
    session, against the same share over every creative. Only creatives shown often enough are
    judged. A player whose last events never arrived counts as having left, so this leans high
    for everyone alike; it is the gap to the usual share that points at a creative."""
    storage.get_game(game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        source = insights.read_source(storage, connection)
        _ad_events(connection, source, start, end, filters)
        condition, args = insights.where(start, end, filters, source=source)
        connection.execute("DROP TABLE IF EXISTS temp.last_play")
        connection.execute(
            f"""CREATE TEMP TABLE last_play AS
                SELECT {source.player} AS player, {source.session} AS session_id,
                       max(client_ts) AS last_ts
                FROM {source.table} WHERE name=? AND {condition} GROUP BY 1, 2""",
            [LEVEL_EVENT, *args],
        )
        connection.execute("DROP TABLE IF EXISTS temp.shown_ads")
        connection.execute(
            """CREATE TEMP TABLE shown_ads AS
               SELECT ad_id, max(creative_id) AS creative, max(network) AS network,
                      max(format) AS format, max(player) AS player, max(session_id) AS session_id,
                      min(CASE WHEN state='Show' THEN client_ts END) AS shown_at
               FROM ad_events WHERE ad_id IS NOT NULL GROUP BY ad_id
               HAVING creative IS NOT NULL AND shown_at IS NOT NULL"""
        )
        total = dict(
            connection.execute(
                """SELECT count(*) AS shown, count(DISTINCT creative) AS creatives,
                          sum(CASE WHEN p.last_ts IS NULL OR p.last_ts <= s.shown_at THEN 1 ELSE 0
                              END) AS left_after
                   FROM shown_ads s LEFT JOIN last_play p
                     ON p.player = s.player AND p.session_id = s.session_id"""
            ).fetchone()
        )
        if not total["shown"]:
            return {
                "available": False,
                "note": "No shown ad in this range names its creative (CREATIVE_ID).",
            }
        rows = [
            dict(row)
            for row in connection.execute(
                """SELECT s.creative AS creative, max(s.network) AS network,
                          max(s.format) AS format, count(*) AS shown,
                          count(DISTINCT s.player) AS players,
                          sum(CASE WHEN p.last_ts IS NULL OR p.last_ts <= s.shown_at THEN 1 ELSE 0
                              END) AS left_after
                   FROM shown_ads s LEFT JOIN last_play p
                     ON p.player = s.player AND p.session_id = s.session_id
                   GROUP BY s.creative HAVING shown >= ?
                   ORDER BY 1.0 * left_after / shown DESC, shown DESC LIMIT ?""",
                (MIN_CREATIVE_SHOWS, max(1, min(int(limit), 100))),
            )
        ]
        judged = connection.execute(
            "SELECT count(*) FROM (SELECT 1 FROM shown_ads GROUP BY creative HAVING count(*) >= ?)",
            (MIN_CREATIVE_SHOWS,),
        ).fetchone()[0]
    return creatives_answer(total, rows, judged)


def creatives_answer(total, rows, judged):
    """creatives()'s answer from the totals, the judged creatives' rows and how many there are."""
    if not total["shown"]:
        return {
            "available": False,
            "note": "No shown ad in this range names its creative (CREATIVE_ID).",
        }
    return {
        "available": True,
        "means": (
            "left_share is the share of a creative's shows after which the player played no "
            "level in that session; usual_share is the same over every creative."
        ),
        "shown_with_creative": total["shown"],
        "creatives": total["creatives"],
        "creatives_judged": judged,
        "minimum_shows": MIN_CREATIVE_SHOWS,
        "usual_share": _ratio(total["left_after"], total["shown"]),
        "rows": [{**row, "left_share": _ratio(row["left_after"], row["shown"])} for row in rows],
    }


def placements(storage, game_id, start, end, filters, limit=40):
    """Serving and money by placement, from one ad_events table."""
    storage.get_game(game_id)
    with storage.connect(storage.game_path(game_id)) as connection:
        return {
            "serving": serving(
                storage, game_id, start, end, filters, "placement", limit, connection=connection
            ),
            "revenue": revenue(
                storage, game_id, start, end, filters, "placement", limit, connection=connection
            ),
        }
