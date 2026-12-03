"""Readers that answer from the kept player rows (player_lifetime.py) instead of every event.

Each function returns what the live reader computes from the facts, or None when the rows can't
answer exactly, and the caller then reads the facts as before. Why a case is not answered here is
stated where it is decided.
"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from . import analytics, insights, player_lifetime, readbudget, segments

EPOCH_START = "1970-01-01T00:00:00+00:00"
EPOCH_END = "9999-01-01T00:00:00+00:00"
DAY_FLOOR = "0001-01-01"
DAY_CEILING = "9999-12-31"


def _summarised(filters, source):
    return segments.summarised((filters or {}).get("segments"), source)


def retention_starts(storage, connection, source, start, end, filters, offset_minutes):
    """({player: [(first start moment, local day), (first moment, other local day)...]},
    anonymous events) for the players whose first qualifying session_start is in [start, end),
    each with every local day they started a session on: what insights.retention builds from
    every session_start of all time, only for the cohort's players.

    Not answered (None) when the viewer's day is not a whole number of hours from UTC: the rows
    keep which UTC hours had a session start, so whole-hour offsets are exact, half-hour ones (IST,
    Nepal...) would need minutes. Dictionary mappings of other events to session_start are the
    caller's check: the rows only count the event named session_start.
    """
    if int(offset_minutes) % 60:
        return None
    shift = int(offset_minutes) // 60
    with player_lifetime.reading(connection, storage.settings) as view:
        if view is None:
            return None
        inner = player_lifetime.days_source("c", view.through)
        outer = player_lifetime.days_source("pd", view.through)
        if not _summarised(filters, outer):
            return None
        whole, whole_args = insights.where(EPOCH_START, EPOCH_END, filters, source=outer)
        window, window_args = insights.where(start, end, filters, source=inner)
        low = analytics.bound_us(start) // player_lifetime.D
        high = analytics.bound_us(end) // player_lifetime.D
        first = {
            row[0]: row[1]
            for row in readbudget.ticked(
                connection.execute(
                    f"""SELECT pd.player, min(pd.start_first_us) AS first
                    FROM {view.days} AS pd
                    WHERE pd.starts > 0 AND pd.player IS NOT NULL AND {whole}
                      AND pd.player IN (SELECT c.player FROM {view.days} AS c
                                        WHERE c.starts > 0 AND c.player IS NOT NULL
                                          AND c.day >= {low} AND c.day <= {high} AND {window})
                    GROUP BY pd.player
                    HAVING first >= ? AND first < ?""",
                    [*whole_args, *window_args, analytics.bound_us(start), analytics.bound_us(end)],
                )
            )
        }
        connection.execute("DROP TABLE IF EXISTS temp.cohort_players")
        connection.execute("CREATE TEMP TABLE cohort_players (player PRIMARY KEY)")
        connection.executemany("INSERT INTO cohort_players VALUES (?)", [(p,) for p in first])
        starts = {}
        base = player_lifetime.ORDINAL_EPOCH
        rows = connection.execute(
            f"""SELECT pd.player, pd.day, pd.start_hours FROM {view.days} AS pd
                WHERE pd.starts > 0 AND {whole}
                  AND pd.player IN (SELECT player FROM temp.cohort_players)""",
            whole_args,
        )
        for player, day, hours in readbudget.ticked(rows):
            moment = datetime.fromtimestamp(0, UTC) + timedelta(microseconds=first[player])
            entry = starts.setdefault(
                player,
                [
                    (
                        moment,
                        date.fromordinal(
                            base + (first[player] + shift * player_lifetime.H) // player_lifetime.D
                        ),
                    )
                ],
            )
            for hour in range(24):
                if hours >> hour & 1:
                    local = (day * 24 + hour + shift) // 24
                    entry.append((moment, date.fromordinal(base + local)))
        connection.execute("DROP TABLE IF EXISTS temp.cohort_players")
        anonymous = _anonymous_events(
            connection, source, start, end, filters, storage.settings.activity_rollup
        )
    return starts, anonymous


def _anonymous_events(connection, source, start, end, filters, rollup):
    """Events in the range without a player: the hourly rows when they are exact for this range
    (they keep rows without a player), else the facts."""
    table = insights.scope_events(
        connection, start, end, filters, source=source, rollup=rollup, table="retention_anonymous"
    )
    count = connection.execute(
        f"SELECT coalesce(sum(events), 0) FROM temp.{table} WHERE player IS NULL"
    ).fetchone()[0]
    connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
    return count


@contextmanager
def churn_days(storage, connection, filters):
    """Yield (last day, rows) or None: the day the data runs to (any event under the filters) and
    (player, day number) for each day each identified player started a session on, ordered by
    player then day, as churn_risk reads them from every session_start. Rows must be consumed
    inside the block."""
    with player_lifetime.reading(connection, storage.settings) as view:
        if view is None:
            yield None
            return
        starting = player_lifetime.days_source("pd", view.through)
        anyday = player_lifetime.days_source("pd", view.through, by="day")
        if not (_summarised(filters, starting)):
            yield None
            return
        every, every_args = insights.where(DAY_FLOOR, DAY_CEILING, filters, source=anyday)
        last = connection.execute(
            f"SELECT max(pd.day) FROM {view.days} AS pd WHERE {every}", every_args
        ).fetchone()[0]
        started, started_args = insights.where(DAY_FLOOR, DAY_CEILING, filters, source=starting)
        rows = connection.execute(
            f"""SELECT pd.player, pd.day FROM {view.days} AS pd
                WHERE pd.starts > 0 AND pd.player IS NOT NULL AND {started}
                GROUP BY pd.player, pd.day ORDER BY pd.player, pd.day""",
            started_args,
        )
        yield (None if last is None else player_lifetime.day_text(last)), rows


MAX_REOPENED = 5_000  # players with several first_open events worked out from the facts


def first_open_cohort(connection, view, source, start, end, filters, limit, table="cohort_base"):
    """Create temp table `table` (pid, cday, first_us, country, platform, app_version) with the
    players whose first `first_open` falls in [start, end) under the filters, as the cohort queries
    of Acquisition, Who stays and Ad impact build it from the facts (GROUP BY player over every
    first_open of the range). Returns False when the kept rows can't say (a segment they don't
    answer, too many players who sent first_open more than once).

    A player with one first_open is read from player_summary. The few with several are read from
    the facts, because the earliest first_open the filters keep may not be the earliest overall.
    """
    open_ = player_lifetime.open_source("s", view.through)
    if not segments.summarised((filters or {}).get("segments"), open_):
        return False
    reopened = connection.execute(
        f"SELECT count(*) FROM {view.summary} AS s WHERE s.opens > 1"
    ).fetchone()[0]
    if reopened > MAX_REOPENED:
        return False
    condition, args = insights.where(start, end, filters, source=open_)
    connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
    connection.execute(
        f"""CREATE TEMP TABLE {table} AS
            SELECT s.player AS pid, {player_lifetime.day_of("s.open_us")} AS cday,
                   s.open_us AS first_us, {open_.dimensions["country"]} AS country,
                   {open_.dimensions["platform"]} AS platform,
                   {open_.dimensions["app_version"]} AS app_version
            FROM {view.summary} AS s
            WHERE s.opens = 1 AND s.open_us IS NOT NULL AND {condition}""",
        args,
    )
    if reopened:
        facts = insights.facts_source(connection)
        facts = replace(facts, players_through=view.through)
        condition, args = insights.where(start, end, filters, source=facts)
        dims = facts.dimensions
        connection.execute(
            f"""INSERT INTO {table}
                SELECT player, substr({facts.text(f"min({facts.time})")}, 1, 10),
                       min({facts.time}), {dims["country"]}, {dims["platform"]},
                       {dims["app_version"]}
                FROM {facts.table}
                WHERE name='first_open' AND {condition} AND player IS NOT NULL
                  AND player IN (SELECT s.player FROM {view.summary} AS s WHERE s.opens > 1)
                GROUP BY player""",
            args,
        )
    return True


UNATTRIBUTED = "Unattributed"


def acquisition_tables(storage, connection, source, start, end, filters, limit):
    """Build the temp tables `cohort` and `activity` that acquisition._load reads, from the kept
    player rows. Returns "ok", "empty" (no first open in the range), or None when the live path
    must build them.

    cohort: each first-time player with the install record the game sent (the earliest
    ATTRIBUTION_ANALYSIS Install event) and the day of their first open. activity: for each
    cohort player and each UTC day they sent any event, that day's ad and banner revenue, plus the
    player's highest completed level and whether they ever clicked a store button (repeated on
    every day row, which the reader takes the maximum of).
    """
    with player_lifetime.reading(connection, storage.settings, keep_temp=True) as view:
        if view is None or not first_open_cohort(
            connection, view, source, start, end, filters, limit
        ):
            return None
        connection.execute("DROP TABLE IF EXISTS temp.cohort")
        connection.execute(
            f"""CREATE TEMP TABLE cohort AS
                SELECT f.pid AS pid, f.cday AS cday,
                       coalesce(a.media_source, '{UNATTRIBUTED}') AS media_source,
                       coalesce(a.campaign, '{UNATTRIBUTED}') AS campaign,
                       coalesce(a.channel, '{UNATTRIBUTED}') AS channel,
                       coalesce(a.creative, '{UNATTRIBUTED}') AS creative,
                       coalesce(a.site, '{UNATTRIBUTED}') AS site,
                       coalesce(a.status, '{UNATTRIBUTED}') AS status,
                       a.player IS NOT NULL AS attributed, a.click AS click
                FROM temp.cohort_base f
                LEFT JOIN (SELECT * FROM {view.summary} WHERE installs > 0) AS a
                     ON a.player = f.pid
                ORDER BY f.pid LIMIT {int(limit)}"""
        )
        if not connection.execute("SELECT 1 FROM temp.cohort LIMIT 1").fetchone():
            connection.execute("DROP TABLE IF EXISTS temp.cohort_base")
            return "empty"
        connection.execute("DROP TABLE IF EXISTS temp.activity")
        connection.execute(
            f"""CREATE TEMP TABLE activity AS
                SELECT c.pid AS pid, date(pd.day * 86400, 'unixepoch') AS day,
                       sum(pd.ad_revenue) AS ad_revenue,
                       sum(pd.banner_revenue) AS banner_revenue,
                       s.completed_level AS level, s.iap_clicked AS clicked
                FROM temp.cohort AS c
                JOIN {view.days} AS pd ON pd.player = c.pid
                JOIN {view.summary} AS s ON s.player = c.pid
                GROUP BY c.pid, pd.day"""
        )
        connection.execute("DROP TABLE IF EXISTS temp.cohort_base")
    return "ok"


def impact_cohort(connection, source, start, end, filters, limit):
    """Build temp table `impact_cohort` (pid, cday, cday_us) for ads._first_day_retention from the
    kept rows and return {player: set of UTC days with any event}, or None when the facts must.
    cday_us is the start of the first-open day, so the reader can find that day's events through
    the player index instead of testing every event of the player."""
    with player_lifetime.reading(connection, source=source, keep_temp=True) as view:
        if view is None or not first_open_cohort(
            connection, view, source, start, end, filters, limit
        ):
            return None
        connection.execute("DROP TABLE IF EXISTS temp.impact_cohort")
        connection.execute(
            f"""CREATE TEMP TABLE impact_cohort AS
                SELECT pid, cday,
                       first_us - ((first_us % {player_lifetime.D} + {player_lifetime.D})
                                   % {player_lifetime.D}) AS cday_us
                FROM temp.cohort_base ORDER BY pid LIMIT {int(limit)}"""
        )
        days = {}
        rows = connection.execute(
            f"""SELECT DISTINCT c.pid, date(pd.day * 86400, 'unixepoch')
                FROM temp.impact_cohort AS c JOIN {view.days} AS pd ON pd.player = c.pid"""
        )
        for pid, day in readbudget.ticked(rows):
            days.setdefault(pid, set()).add(day)
        connection.execute("DROP TABLE IF EXISTS temp.cohort_base")
    return days


def who_stays_inputs(connection, source, start, end, filters, outcome, day, limit):
    """What separators.analyse reads about the cohort from the kept rows: temp table `sep_cohort`
    (pid, cday, first_ts, cut, country, platform, app_version, cday_us) like separators._cohort
    builds it, `has_purchases`, `met` (the players who reached the outcome, before the days that
    are still open are taken out) and each player's install-source media source. None when the
    facts must be read."""
    with player_lifetime.reading(connection, source=source, keep_temp=True) as view:
        if view is None or not first_open_cohort(
            connection, view, source, start, end, filters, limit
        ):
            return None
        D = player_lifetime.D
        connection.execute("DROP TABLE IF EXISTS temp.sep_cohort")
        connection.execute(
            f"""CREATE TEMP TABLE sep_cohort AS
                SELECT pid, cday, {analytics.decode_sql("first_us")} AS first_ts,
                       '9999' AS cut, country, platform, app_version,
                       first_us - ((first_us % {D} + {D}) % {D}) AS cday_us
                FROM temp.cohort_base ORDER BY pid LIMIT {int(limit)}"""
        )
        connection.execute("DROP TABLE IF EXISTS temp.cohort_base")
        has_purchases = (
            connection.execute(
                f"SELECT 1 FROM {view.summary} AS s WHERE s.purchases > 0 LIMIT 1"
            ).fetchone()
            is not None
        )
        if outcome == "pays":
            connection.execute(
                f"""UPDATE sep_cohort SET cut = coalesce((
                        SELECT {analytics.decode_sql("s.purchase_us")}
                        FROM {view.summary} AS s WHERE s.player = sep_cohort.pid), '9999')"""
            )
            met_sql = f"""SELECT DISTINCT c.pid FROM temp.sep_cohort AS c
                    JOIN {view.days} AS pd ON pd.player = c.pid
                    WHERE pd.purchases > 0
                      AND date(pd.day * 86400, 'unixepoch') <= date(c.cday, '+7 days')"""
        else:
            met_sql = f"""SELECT DISTINCT c.pid FROM temp.sep_cohort AS c
                    JOIN {view.days} AS pd ON pd.player = c.pid
                    WHERE date(pd.day * 86400, 'unixepoch') = date(c.cday, '+{int(day)} days')"""
        met = {row[0] for row in readbudget.ticked(connection.execute(met_sql))}
        sources = dict(
            connection.execute(
                f"""SELECT c.pid, s.media_source FROM temp.sep_cohort AS c
                    JOIN {view.summary} AS s ON s.player = c.pid WHERE s.installs > 0"""
            ).fetchall()
        )
    return {"has_purchases": has_purchases, "met": met, "media_source": sources}


def group_firsts(connection, source, cutoff, filters):
    """Create temp table `group_firsts` (player, first_ts) for player_groups.compare: each
    candidate's earliest event before `cutoff` under the environment filters, from the kept rows
    instead of every event of every candidate. Returns False when the facts must be read.

    A row's earliest event is before the cutoff exactly when the row has an event before it, and
    the earliest of those is the row's own, so the minimum over the rows the filters keep is the
    minimum over those events."""
    with player_lifetime.reading(connection, source=source) as view:
        if view is None:
            return False
        rows = player_lifetime.days_source("pd", view.through, by="first")
        if not _summarised(filters, rows):
            return False
        condition, args = insights.where("0001-01-01", cutoff, filters, source=rows)
        connection.execute("DROP TABLE IF EXISTS temp.group_firsts")
        connection.execute(
            f"""CREATE TEMP TABLE group_firsts AS
                SELECT pd.player AS player,
                       {analytics.decode_sql("min(pd.first_us)")} AS first_ts
                FROM {view.days} AS pd
                WHERE {condition} AND pd.player IS NOT NULL
                  AND pd.player IN (SELECT player FROM temp.group_candidates)
                GROUP BY pd.player""",
            args,
        )
    return True
