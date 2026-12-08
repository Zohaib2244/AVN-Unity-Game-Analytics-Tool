"""The Ads page (`insights/ads/*`: revenue, delivery, placements, creatives, states, failures and
one failure) from ClickHouse.

The SQLite pages copy the range's AD_ANALYSIS events into a temporary table of plain columns
(ads._ad_events) and count it several times. Here that table is a subquery (`_ad_events`) with
the same columns, values as SQLite read them (a parameter that was not sent is NULL, numbers are
cast as SQLite casts them), and each count is the same SQL; the wording of every answer is the
SQLite page's own (ads.revenue_answer, ad_report.states_answer, ...).

Rows that tie in an ORDER BY are put in the order SQLite's sorter gave them on the test games
(`_top`; docs/clickhouse/DIFFERENCES.md, "Order of rows that tie (Ads)").

Read with FINAL: every number is a count or a sum, which a duplicate event would change.
"""

from ... import ad_report, ads
from ..filters import DIMENSIONS, SESSION, Binder, Scope, has, param, real
from ..players import sqlite_integer
from . import exact, rows, time_text

ERROR_TEXT = ads.ERROR_TEXT


def _text(b, key):
    return f"if({has(b, key)}, {param(b, key)}, NULL)"


def _integer(b, key):
    return f"if({has(b, key)}, {sqlite_integer(param(b, key))}, NULL)"


def _ms(column):
    """A time as SQLite's julianday() reads it: whole milliseconds (rounded)."""
    return f"intDiv(toUnixTimestamp64Micro({column}) + 500, 1000)"


def _ad_events(b, game_id, start, end, filters, player=None):
    """SQL: the range's AD_ANALYSIS events (one player's, if named) as ads._ad_events's columns."""
    scope = Scope(b, game_id, start, end, filters)
    where = f"{scope.where} AND events.name = {b.text(ads.AD_EVENT)}"
    if player:
        where += f" AND events.player = {b.text(player)}"
    return f"""
        SELECT events.client_time AS client_time, events.server_time AS server_time,
               toString(toDate(events.client_time)) AS day,
               nullIf(events.player, '') AS player,
               {_integer(b, "LEVEL_NUMBER")} AS level, {SESSION} AS session_id,
               {DIMENSIONS["country"]} AS country, {DIMENSIONS["platform"]} AS platform,
               {DIMENSIONS["app_version"]} AS app_version,
               {_text(b, "STATE")} AS state, {_text(b, "FORMAT")} AS format,
               {_text(b, "PLACEMENT")} AS placement, {_text(b, "AD_ID")} AS ad_id,
               {_text(b, "NETWORK")} AS network, {_text(b, "AD_UNIT")} AS ad_unit,
               {_text(b, "REASON")} AS reason, {real(b, "REVENUE")} AS revenue,
               {real(b, "SECONDS_ON_SCREEN")} AS seconds,
               {_integer(b, "REWARDED")} AS rewarded,
               {real(b, "LOAD_MS")} AS load_ms, {_text(b, "ERROR")} AS error,
               {_text(b, "CREATIVE_ID")} AS creative_id,
               {_ms("events.server_time")} - {_ms("events.client_time")} AS late_ms
        FROM {scope.from_sql} WHERE {where}"""


def _any(clickhouse, b, table):
    (found,) = clickhouse.read(
        f"SELECT count() FROM (SELECT 1 FROM ({table}) LIMIT 1)", b.values
    ).result_rows[0]
    return bool(found)


def _distinct(value, test):
    """SQLite's count(DISTINCT CASE WHEN test THEN value END): NULL values never count."""
    return f"uniqExactIf({value}, ({test}) AND isNotNull({value}))"


def _top(grouped, order, keys, limit):
    """SQL: the first `limit` rows of `grouped` by `order`, rows that tie in the order SQLite's
    sorter gives them: first value first when every row fits under the limit, last first when
    the limit cuts (its ORDER BY ... LIMIT keeps the rows in a heap)."""
    by_value = ", ".join(f"{key} ASC NULLS FIRST" for key in keys)
    limit = int(limit)
    return f"""
        SELECT * EXCEPT (tie_rows, tie_rank) FROM (
            SELECT *, count() OVER () AS tie_rows,
                   toInt64(row_number() OVER (ORDER BY {by_value})) AS tie_rank
            FROM ({grouped}))
        ORDER BY {order}, if(tie_rows > {limit}, -tie_rank, tie_rank)
        LIMIT {limit}"""


# --- revenue ----------------------------------------------------------------------------------


def _revenue_data(clickhouse, game_id, start, end, filters, player, group_by, then_by):
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters, player)
    if not _any(clickhouse, b, table):
        return None
    paid = "state = 'Revenue'"
    (counts,) = rows(
        clickhouse,
        f"""SELECT {_distinct("ad_id", "state = 'Show'")} AS shown,
                   {_distinct("ad_id", paid)} AS paid,
                   countIf({paid}) AS impressions, sumKahanIf(revenue, {paid}) AS revenue,
                   {_distinct("player", paid)} AS players
            FROM ({table})""",
        b.values,
    )
    groups = rows(
        clickhouse,
        _top(
            f"""SELECT {group_by} AS value, count() AS impressions,
                       sumKahan(revenue) AS revenue, {_distinct("player", "1")} AS players
                FROM ({table}) WHERE {paid} GROUP BY value""",
            "value" if group_by == "day" else "revenue DESC",
            ["value"],
            40,
        ),
        b.values,
    )
    matrix = (
        rows(
            clickhouse,
            f"""SELECT {group_by} AS value, {then_by} AS then_value,
                       count() AS impressions, sumKahan(revenue) AS revenue
                FROM ({table}) WHERE {paid} GROUP BY value, then_value
                ORDER BY value NULLS FIRST, then_value NULLS FIRST""",
            b.values,
        )
        if then_by
        else []
    )
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    level = f"events.name = {b.text(ads.LEVEL_EVENT)}"
    (banner,) = rows(
        clickhouse,
        f"""SELECT sumIf({_integer(b, "BANNER_IMPRESSIONS")}, {level}) AS impressions,
                   sumKahanIf({real(b, "BANNER_REVENUE")}, {level}) AS revenue,
                   uniqExactIf(events.player, events.player != '') AS players,
                   uniqExactIf((toDate(events.client_time), events.player), events.player != '')
                       AS player_days
            FROM {scope.from_sql} WHERE {scope.where}""",
        b.values,
    )
    active = {"players": banner.pop("players"), "player_days": banner.pop("player_days")}
    return counts, banner, active, groups, matrix


def revenue(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters,
    group_by=None,
    limit=15,
    then_by=None,
    player=None,
):
    group_by, then_by = ads.revenue_choices(group_by, then_by)
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    data = _revenue_data(clickhouse, game_id, start, end, filters, player, group_by, then_by)
    return ads.revenue_answer(data, group_by, then_by, limit)


# --- health -----------------------------------------------------------------------------------


def health(clickhouse, storage, game_id, start, end, filters, group_by=None, limit=15):
    group_by = ads._choice(group_by, ads.HEALTH_GROUPS, "format", "group_by")
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    counters = ", ".join(
        f"ifNull({_integer(b, name.upper())}, 0) AS {name}" for name in ads.HEALTH_COUNTERS
    )
    table = f"""
        SELECT toString(toDate(events.client_time)) AS day, nullIf(events.player, '') AS player,
               {DIMENSIONS["country"]} AS country, {DIMENSIONS["platform"]} AS platform,
               {DIMENSIONS["app_version"]} AS app_version, {_text(b, "FORMAT")} AS format,
               {_text(b, "LAST_LOAD_ERROR")} AS error, {counters}
        FROM {scope.from_sql}
        WHERE {scope.where} AND events.name = {b.text(ads.HEALTH_EVENT)}"""
    if not _any(clickhouse, b, table):
        return ads._absent("ad health snapshots", "AD_HEALTH_ANALYSIS")
    sums = ", ".join(f"sum({name}) AS {name}" for name in ads.HEALTH_COUNTERS)
    players = _distinct("player", "1")
    (total,) = rows(
        clickhouse,
        f"SELECT count() AS snapshots, {players} AS players, {sums} FROM ({table})",
        b.values,
    )
    groups = rows(
        clickhouse,
        _top(
            f"""SELECT {group_by} AS value, count() AS snapshots, {players} AS players, {sums}
                FROM ({table}) GROUP BY value""",
            "value" if group_by == "day" else "load_requests DESC",
            ["value"],
            max(1, min(int(limit), 40)),
        ),
        b.values,
    )
    errors = rows(
        clickhouse,
        _top(
            f"""SELECT substringUTF8(error, 1, {ERROR_TEXT}) AS cut, format,
                       count() AS snapshots, {players} AS players
                FROM ({table}) WHERE isNotNull(error) AND error != ''
                GROUP BY cut, format""",
            "snapshots DESC",
            ["cut", "format"],
            10,
        ),
        b.values,
    )
    errors = [{"error": row.pop("cut"), **row} for row in errors]
    return ads.health_answer(total, groups, errors, group_by)


# --- serving ----------------------------------------------------------------------------------


def serving(clickhouse, storage, game_id, start, end, filters, group_by=None, limit=15):
    group_by = ads._choice(group_by, ads.SERVING_GROUPS, "placement", "group_by")
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters)
    if not _any(clickhouse, b, table):
        return ads._absent("ad events", "AD_ANALYSIS")
    found = rows(
        clickhouse,
        _top(
            f"""SELECT {group_by} AS value, uniqExact(ad_id) AS wanted,
                   {_distinct("ad_id", "state = 'Show'")} AS shown,
                   {_distinct("ad_id", "state = 'Closed'")} AS closed,
                   {_distinct("ad_id", "state = 'Revenue'")} AS paid,
                   {_distinct("ad_id", "state = 'Blocked'")} AS blocked,
                   {_distinct("ad_id", "state = 'Failed'")} AS failed,
                   {_distinct("ad_id", "state = 'Closed' AND rewarded = 1")} AS rewarded_ads,
                   {_distinct("ad_id", "state = 'Closed' AND isNotNull(rewarded)")}
                       AS rewarded_asked,
                   avgOrNullIf(seconds, state = 'Closed') AS on_screen
            FROM ({table})
            WHERE isNotNull(ad_id) AND state NOT IN {ads.LOAD_STATES}
            GROUP BY value""",
            "wanted DESC",
            ["value"],
            max(1, min(int(limit), 40)),
        ),
        b.values,
    )
    for row in found:
        row["rewarded"], row["seconds"] = row.pop("rewarded_ads"), row.pop("on_screen")
    reasons = rows(
        clickhouse,
        f"""SELECT {group_by} AS value, state, coalesce(reason, 'unspecified') AS reason,
                   uniqExact(ad_id) AS ads
            FROM ({table}) WHERE state IN ('Blocked', 'Failed') AND isNotNull(ad_id)
            GROUP BY value, state, reason ORDER BY ads DESC, value, state, reason""",
        b.values,
    )
    (shows,) = clickhouse.read(
        f"SELECT {_distinct('ad_id', "state = 'Show'")} FROM ({table})", b.values
    ).result_rows[0]
    (gaps,) = clickhouse.read(
        f"""SELECT arraySort(groupArray({ads.MAX_GAP_ROWS})(gap)) FROM (
                SELECT (shown_ms - lagInFrame(shown_ms) OVER w) / 1000 AS gap,
                       row_number() OVER w AS nth
                FROM (SELECT session_id, client_time, {_ms("client_time")} AS shown_ms
                      FROM ({table})
                      WHERE state = 'Show' AND format = 'Interstitial'
                            AND isNotNull(session_id))
                WINDOW w AS (PARTITION BY session_id ORDER BY client_time
                             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW))
            WHERE nth > 1""",
        b.values,
    ).result_rows[0]
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    (sessions,) = clickhouse.read(
        f"SELECT uniqExact({SESSION}) FROM {scope.from_sql} WHERE {scope.where}", b.values
    ).result_rows[0]
    return ads.serving_answer(found, reasons, sessions, shows, len(gaps), _median(gaps), group_by)


def _median(ordered):
    """statistics.median of a sorted list (None when empty)."""
    if not ordered:
        return None
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


# --- the Ads page's own reads -----------------------------------------------------------------


def delivery(clickhouse, storage, game_id, start, end, filters):
    served = serving(clickhouse, storage, game_id, start, end, filters, "format")
    healthy = health(clickhouse, storage, game_id, start, end, filters, "format")
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters)
    times = {}
    for row in rows(
        clickhouse,
        f"""SELECT format, length(loads) AS count,
                   loads[greatest(1, toUInt64(ceil(0.5 * count)))] AS median_ms,
                   loads[greatest(1, toUInt64(ceil(0.9 * count)))] AS p90_ms
            FROM (SELECT format, arraySort(groupArray(load_ms)) AS loads
                  FROM (SELECT format, load_ms FROM ({table})
                        WHERE state = 'Loaded' AND isNotNull(load_ms)
                        LIMIT {ads.MAX_LOAD_TIMES})
                  GROUP BY format)""",
        b.values,
    ):
        times[row["format"]] = {
            "loads": row["count"],
            "median_ms": round(row["median_ms"]),
            "p90_ms": round(row["p90_ms"]),
        }
    errors = rows(
        clickhouse,
        _top(
            f"""SELECT format,
                       substringUTF8(coalesce(error, reason, 'unspecified'), 1, {ERROR_TEXT})
                           AS cut,
                       count() AS loads, {_distinct("player", "1")} AS players
                FROM ({table}) WHERE state = 'LoadFailed' GROUP BY format, cut""",
            "loads DESC",
            ["format", "cut"],
            10,
        ),
        b.values,
    )
    errors = [
        {"format": r["format"], "error": r["cut"], "loads": r["loads"], "players": r["players"]}
        for r in errors
    ]
    return ads.delivery_answer(served, healthy, times, errors)


def placements(clickhouse, storage, game_id, start, end, filters, limit=40):
    storage.get_game(game_id)
    return {
        "serving": serving(clickhouse, storage, game_id, start, end, filters, "placement", limit),
        "revenue": revenue(clickhouse, storage, game_id, start, end, filters, "placement", limit),
    }


def creatives(clickhouse, storage, game_id, start, end, filters, limit=20):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters)
    scope = Scope(b, game_id, start, end, filters)
    shown = f"""
        SELECT ad_id, max(creative_id) AS creative, max(network) AS network,
               max(format) AS format, max(player) AS player, max(session_id) AS session_id,
               minOrNullIf(client_time, state = 'Show') AS shown_at
        FROM ({table}) WHERE isNotNull(ad_id) GROUP BY ad_id
        HAVING isNotNull(creative) AND isNotNull(shown_at)"""
    # The latest level result of each player's session (None when they played no level after).
    joined = f"""
        SELECT s.creative AS creative, s.network AS network, s.format AS format,
               s.player AS player,
               NOT (p.played AND p.last_time > s.shown_at) AS left_after
        FROM ({shown}) AS s
        LEFT JOIN (SELECT nullIf(events.player, '') AS player, {SESSION} AS session_id,
                          max(events.client_time) AS last_time, 1 AS played
                   FROM {scope.from_sql}
                   WHERE {scope.where} AND events.name = {b.text(ads.LEVEL_EVENT)}
                   GROUP BY player, session_id) AS p
               ON p.player = s.player AND p.session_id = s.session_id"""
    (total,) = rows(
        clickhouse,
        f"""SELECT count() AS shown, uniqExact(creative) AS creatives,
                   toInt64(sum(left_after)) AS left_after
            FROM ({joined})""",
        b.values,
    )
    minimum = b.integer(ads.MIN_CREATIVE_SHOWS)
    found = rows(
        clickhouse,
        _top(
            f"""SELECT creative, max(network) AS network, max(format) AS format,
                       count() AS shown, {_distinct("player", "1")} AS players,
                       toInt64(sum(left_after)) AS left_after
                FROM ({joined}) GROUP BY creative HAVING shown >= {minimum}""",
            "left_after / shown DESC, shown DESC",
            ["creative"],
            max(1, min(int(limit), 100)),
        ),
        b.values,
    )
    (judged,) = clickhouse.read(
        f"""SELECT count() FROM (SELECT creative FROM ({shown}) GROUP BY creative
                                 HAVING count() >= {minimum})""",
        b.values,
    ).result_rows[0]
    return ads.creatives_answer(total, found, judged)


# --- ad_report: states, failures, one failure ------------------------------------------------

LATE = f"late_ms > {ad_report.LATE_SECONDS * 1000}"
REASON = f"if(state = 'LoadFailed', substringUTF8(error, 1, {ad_report.REASON_TEXT}), reason)"


def _late_baseline(clickhouse, b, table):
    (late, every) = clickhouse.read(
        f"SELECT countIf({LATE}), count() FROM ({table})", b.values
    ).result_rows[0]
    return ads._ratio(late, every)


def states(clickhouse, storage, game_id, start, end, filters, player=None):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters, player)
    if not _any(clickhouse, b, table):
        return ads._absent("ad events", "AD_ANALYSIS")
    counted = {
        "load_sent": "LoadSent",
        "loaded": "Loaded",
        "load_failed": "LoadFailed",
        "asked": "Show",
        "blocked": "Blocked",
        "show_failed": "Failed",
        "displayed": "Displayed",
        "creative": "Creative",
        "shown": "Closed",
        "paid": "Revenue",
    }
    columns = ", ".join(f"countIf(state = '{state}') AS {name}" for name, state in counted.items())
    money = "ifNull(sumKahanIf(revenue, state = 'Revenue'), 0)"
    shown_players = _distinct("player", "state = 'Show'")
    found = rows(
        clickhouse,
        f"""SELECT format, {columns}, {money} AS revenue, {shown_players} AS players
            FROM ({table}) WHERE isNotNull(format) GROUP BY format
            ORDER BY revenue DESC, asked DESC, format""",
        b.values,
    )
    (total,) = rows(
        clickhouse,
        f"""SELECT {shown_players} AS players, countIf(state = 'Show') AS asked,
                   countIf(state = 'Closed') AS shown, {money} AS revenue
            FROM ({table})""",
        b.values,
    )
    return ad_report.states_answer(found, total)


def _texts(found, *columns):
    for row in found:
        for column in columns:
            row[column] = time_text(row[column])
    return found


def failures(clickhouse, storage, game_id, start, end, filters, player=None):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters, player)
    found = rows(
        clickhouse,
        f"""SELECT format, state, {REASON} AS why, count() AS times,
                   {_distinct("player", "1")} AS players, countIf({LATE}) AS late,
                   min(client_time) AS first_seen, max(client_time) AS last_seen
            FROM ({table})
            WHERE state IN ('LoadFailed', 'Failed', 'Blocked') AND isNotNull(format)
            GROUP BY format, state, why
            ORDER BY times DESC, format, state, why NULLS FIRST""",
        b.values,
    )
    for row in _texts(found, "first_seen", "last_seen"):
        row["reason"] = row.pop("why")
    order = ("format", "state", "reason", "times", "players", "late", "first_seen", "last_seen")
    found = [{name: row[name] for name in order} for row in found]
    return ad_report.failures_answer(found, _late_baseline(clickhouse, b, table))


def failure(clickhouse, storage, game_id, start, end, filters, format, kind, reason, player=None):
    state = ad_report.failure_state(kind)
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    table = _ad_events(b, game_id, start, end, filters, player)
    same = f"state = {b.text(state)} AND format = {b.text(format)} AND " + (
        f"isNull({REASON})" if reason == "(no reason sent)" else f"{REASON} = {b.text(reason)}"
    )
    (head,) = rows(
        clickhouse,
        f"""SELECT count() AS times, {_distinct("player", "1")} AS players,
                   countIf({LATE}) AS late, min(client_time) AS first_seen,
                   max(client_time) AS last_seen, avgOrNull(load_ms) AS load_ms,
                   minOrNull(level) AS level_low, maxOrNull(level) AS level_high,
                   {_ms("max(client_time)")} - {_ms("min(client_time)")} AS span_ms,
                   arraySort(groupArray({ad_report.MAX_ROWS})(level)) AS levels
            FROM ({table}) WHERE {same}""",
        b.values,
    )
    if not head["times"]:
        return {"available": False, "note": "That failure didn't happen in these days."}
    _texts([head], "first_seen", "last_seen")
    unit, cut = ("hour", 13) if head["span_ms"] <= 3 * 86_400_000 else ("day", 10)
    at = f"substring(formatDateTime(client_time, '%Y-%m-%dT%H'), 1, {cut})"
    when = rows(
        clickhouse,
        f"""SELECT {at} AS at, count() AS times FROM ({table}) WHERE {same}
            GROUP BY at ORDER BY at""",
        b.values,
    )

    def group(column, limit=8):
        return rows(
            clickhouse,
            _top(
                f"""SELECT {column} AS value, count() AS times,
                           {_distinct("player", "1")} AS players
                    FROM ({table}) WHERE {same} GROUP BY value""",
                "times DESC",
                ["value"],
                limit,
            ),
            b.values,
        )

    seconds = "(late_ms / 1000)"
    latest = rows(
        clickhouse,
        f"""SELECT client_time AS client_ts, player, country, level, app_version, ad_unit,
                   toInt64(if({seconds} >= 0, floor({seconds} + 0.5), ceil({seconds} - 0.5)))
                       AS sent_after_seconds
            FROM ({table}) WHERE {same} ORDER BY client_time DESC LIMIT 8""",
        b.values,
    )
    _texts(latest, "client_ts")
    level_median = _median(head.pop("levels"))
    return ad_report.failure_answer(
        format,
        kind,
        reason,
        head,
        _late_baseline(clickhouse, b, table),
        unit,
        when,
        {name: group(name) for name in ("ad_unit", "country", "app_version", "placement")},
        group("player", 5) if not player else [],
        level_median,
        latest,
    )


# Tool-only ad impact (the page revenue/health/serving reads above are shared).
def impact(clickhouse, storage, game_id, start, end, filters):
    from ... import ads as old
    from ..filters import Scope
    from ..players import first_open_cohort_sql

    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)

    def text(key):
        return f"if({has(b, key)}, {param(b, key)}, NULL)"

    table = f"""SELECT {text("STATE")} AS state, {text("CAUSE")} AS cause,
                       {real(b, "AWAY_SECONDS")} AS away, {text("PREV_EXIT_AD")} AS exit_ad,
                       {text("PREV_EXIT_REASON")} AS reason
                FROM {scope.from_sql} WHERE {scope.where} AND events.name='APP_ANALYSIS' """

    def read(query):
        return rows(clickhouse, query, b.values)

    counted = read(
        f"""SELECT kv.1 AS kind, kv.2 AS value, kv.3 AS reason, count() AS n,
                   countIf(state = 'Launch') AS launches,
                   countIf(on_return AND isNotNull(away)) AS returns,
                   quantileExactInclusiveOrNullIf(0.5)(away, on_return) AS median,
                   quantileExactOrNullIf(0.9)(away, on_return) AS p90
            FROM (
                SELECT *, arrayConcat(
                    [('all', '', '')],
                    if(state = 'Background', [('background', ifNull(cause, 'unspecified'), '')],
                       []),
                    if(state = 'Launch' AND exit_ad NOT IN ('None', ''),
                       [('on_ad', ifNull(exit_ad, ''), ifNull(reason, 'unknown'))], [])
                ) AS kinds, state = 'Foreground' AND cause = 'Ad' AS on_return
                FROM ({table})
            ) ARRAY JOIN kinds AS kv GROUP BY kind, value, reason"""
    )
    totals = next((row for row in counted if row["kind"] == "all"), None)
    if totals is None:
        leaving = old._absent("app events", "APP_ANALYSIS")
    else:
        backgrounds = sorted(
            (
                {"cause": row["value"], "events": row["n"]}
                for row in counted
                if row["kind"] == "background"
            ),
            key=lambda row: (-row["events"], row["cause"]),
        )
        on_ad = sorted(
            (
                {"format": row["value"], "reason": row["reason"], "launches": row["n"]}
                for row in counted
                if row["kind"] == "on_ad"
            ),
            key=lambda row: (-row["launches"], row["reason"], row["format"]),
        )
        leaving = old.leaving_answer(
            backgrounds,
            [],
            totals["launches"],
            on_ad,
            sum(v["events"] for v in backgrounds),
            {
                "events": totals["returns"],
                "median_away_seconds": round(totals["median"], 1) if totals["returns"] else None,
                "p90_away_seconds": round(totals["p90"], 1) if totals["returns"] else None,
            },
        )
    first_opens = first_open_cohort_sql(b, game_id, start, end, filters)
    cohort_sql = f"""SELECT pid,cday,first_time FROM ({first_opens})
                     ORDER BY first_time,pid LIMIT {old.MAX_IMPACT_PLAYERS}"""
    history = read(f"""SELECT c.pid AS pid, toString(c.cday) AS cday,
                groupUniqArray(toString(toDate(events.client_time))) AS days,
                uniqExactIf(if({has(b, "AD_ID")},{param(b, "AD_ID")},NULL),
                    events.name='AD_ANALYSIS' AND {param(b, "STATE")}='Show'
                    AND toDate(events.client_time)=c.cday) AS ads
                FROM events INNER JOIN ({cohort_sql}) c ON events.player=c.pid
                WHERE events.game_id={b.game(game_id)}
                GROUP BY c.pid,c.cday,c.first_time ORDER BY c.first_time,c.pid""")
    if not history:
        retention = old._absent("first opens", "first_open (sent by the SDK)")
    else:
        days = {v["pid"]: set(v.pop("days")) for v in history}
        last = read(
            f"SELECT toString(event_date) AS day FROM events WHERE game_id={b.game(game_id)} "
            "ORDER BY event_date DESC LIMIT 1"
        )[0]["day"]
        retention = old.impact_retention_answer(history, days, last)
    return old.impact_answer(leaving, retention)
