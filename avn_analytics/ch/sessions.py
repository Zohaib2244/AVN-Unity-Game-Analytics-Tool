"""Sessions in ClickHouse: each session's state and outcome worked out in one grouped query.

The same rules as session_state.SessionState, which today replays every event of a range in
Python: a session's start (its session_start, else its first event), last event, last receipt,
the end that counts (the session_end with the highest `seq`, else the latest), whether it ended
last, the time away (Foreground AWAY_SECONDS up to the timeout), the trips to the background,
its length, and as of `now` its status, who closed it and why. The Sessions page numbers
(session_report.report) are aggregates of those rows, also in SQL; Python only formats the
finished numbers.

A session belongs to the day it started. Events are read a day beyond each end of the range, so
a session that crosses the edge is whole, and it is counted only if it began inside.

Order. Where SessionState depended on the order it saw events (the last row's player, version
and platform; which of two equal ends counts; the order of totals and ties), this uses the
events' order (client time, then event ID): the replay order the events table is sorted in.
"""

from datetime import UTC, datetime, timedelta

from .. import session_state
from ..session_report import AWAYS, CHANGING_DAYS, LENGTHS, TRIPS
from . import filters
from .filters import IDENTIFIED, JSON_NUMBER, Binder, Scope, python_round

EDGE = timedelta(days=1)
KEY = "(events.client_time, events.event_id)"


def _number_text(text):
    """A parameter value that is a JSON number, as Float64 (NULL otherwise). Used for `seq`, on
    every event, where reading the raw envelope for the value's type would cost a full read."""
    return f"if(match({text}, '{filters._sql_quote(JSON_NUMBER)}'), toFloat64OrNull({text}), NULL)"


def _sent_number(b, name, key):
    """The parameter of a `name` event when it was sent as a number (as SessionState reads it)."""
    return (
        f"if(events.name = {b.text(name)} AND {filters.has(b, key)}"
        f" AND {filters.typed_number(b, key)}, toFloat64OrNull({filters.param(b, key)}), NULL)"
    )


def _sent_text(b, name, key):
    """The parameter of a `name` event when it was sent as text, else NULL."""
    return (
        f"if(events.name = {b.text(name)} AND {filters.has(b, key)}"
        f" AND JSONType(events.raw, 'params', {b.text(key)}) = 'String',"
        f" {filters.param(b, key)}, NULL)"
    )


def events_sql(b, game_id, start, end, chosen=None):
    """Every event of the sessions that may have started in [start, end): the filtered events a
    day either side, of identified players, in a session."""
    first = filters.micros(start) - int(EDGE.total_seconds() * 1e6)
    last = filters.micros(end) + int(EDGE.total_seconds() * 1e6)
    scope = Scope(
        b,
        game_id,
        filters.timestamp_text(first),
        filters.timestamp_text(last),
        chosen,
    )
    seq = filters.param(b, "seq")
    state = f"if(events.name = 'APP_ANALYSIS', {filters.param(b, 'STATE')}, '')"
    cause_key = b.text("CAUSE")
    cause = (
        f"if(events.name = 'APP_ANALYSIS', if(mapContains(events.params, {cause_key})"
        f" AND JSONType(events.raw, 'params', {cause_key}) = 'String'"
        f" AND events.params[{cause_key}] != '', events.params[{cause_key}], 'Unknown'), '')"
    )
    return f"""
        SELECT events.session_id AS sid, events.player AS player, events.name AS name,
               events.client_time AS ct, events.server_time AS st, events.event_id AS eid,
               {filters.DIMENSIONS["app_version"]} AS version,
               {filters.DIMENSIONS["platform"]} AS platform,
               if({filters.has(b, "seq")}, {_number_text(seq)}, NULL) AS seq,
               {_sent_number(b, "session_start", "session_timeout_seconds")} AS timeout_v,
               {_sent_number(b, "session_end", "duration_seconds")} AS duration_v,
               {_sent_text(b, "session_end", "end_reason")} AS reason_v,
               {state} AS app_state,
               {cause} AS cause,
               if({state} = 'Foreground',
                  {_sent_number(b, "APP_ANALYSIS", "AWAY_SECONDS")}, NULL) AS away_v,
               {_sent_text(b, "APP_ANALYSIS", "PREV_EXIT")} AS prev_exit,
               {_sent_text(b, "APP_ANALYSIS", "PREV_EXIT_REASON")} AS prev_reason,
               {_sent_text(b, "APP_ANALYSIS", "PREV_EXIT_IMPORTANCE")} AS prev_importance,
               {_sent_text(b, "APP_ANALYSIS", "PREV_EXIT_AD")} AS prev_ad
        FROM {scope.from_sql}
        WHERE {scope.where} AND {IDENTIFIED} AND events.session_id != ''"""


def sessions_sql(
    b, game_id, start, end, chosen=None, now=None, *, everything=False, by_player=False
):
    """One row per session that started in [start, end) (every session read when `everything`),
    with SessionState.summary's values as of `now` and what the report adds up (including
    `end_delays`: how long each of its session_end events took to arrive, in seconds)."""
    now = now or session_state.clock()
    key = "(ct, eid)"
    grouped = f"""
        SELECT sid,
               argMax(player, {key}) AS player,
               argMax(version, {key}) AS version,
               argMax(platform, {key}) AS platform,
               min({key}) AS first_key,
               minOrNullIf(ct, name = 'session_start') AS started,
               min(ct) AS first_time,
               max(ct) AS last_time,
               max(st) AS received,
               maxOrNull(seq) AS top_seq,
               maxOrNullIf(ct, isNull(seq)) AS unnumbered,
               countIf(timeout_v > 0) AS timeouts,
               argMaxIf(timeout_v, {key}, timeout_v > 0) AS last_timeout,
               countIf(isNotNull(reason_v)) AS text_reasons,
               countIf(name = 'session_end') AS ends,
               groupArrayIf((toUnixTimestamp64Micro(st) - toUnixTimestamp64Micro(ct)) / 1e6,
                            name = 'session_end') AS end_delays,
               maxOrNullIf(duration_v, duration_v >= 0) AS reported,
               argMaxIf((seq, ct, reason_v),
                        (isNotNull(seq), ifNull(seq, 0),
                         if(isNull(seq), 1, -1) * toUnixTimestamp64Micro(ct)),
                        name = 'session_end') AS last_end,
               arraySort(groupArrayIf((ct, eid, assumeNotNull(away_v), cause),
                                      away_v >= 0)) AS returns_all,
               arraySort(groupArrayIf((ct, eid, cause),
                                      name = 'APP_ANALYSIS' AND app_state = 'Background'))
                   AS trips_all
        FROM ({events_sql(b, game_id, start, end, chosen)}) AS session_events
        GROUP BY sid{", session_events.player" if by_player else ""}"""
    timeout = f"if(timeouts > 0, last_timeout, toFloat64({session_state.DEFAULT_TIMEOUT}))"
    ended_last = (
        "ends > 0 AND multiIf(isNull(last_end.1), last_time <= last_end.2,"
        " isNotNull(top_seq) AND top_seq > assumeNotNull(last_end.1), 0,"
        " isNull(unnumbered) OR assumeNotNull(unnumbered) <= last_end.2)"
    )
    received_us = "toUnixTimestamp64Micro(received)"
    idle = f"(({b.integer(filters.micros(now))} - {received_us}) / 1e6)"
    final = "('quit', 'recovered')"
    grace = session_state.CLOSING_GRACE
    outcome = f"""multiIf(
            ends > 0 AND (isNull(end_reason) OR end_reason = 'recovered'),
                ('closed', 'client', ifNull(end_reason, 'recovered'), 0),
            ended_last AND end_reason IN {final}, ('closed', 'client', end_reason, 0),
            {idle} > timeout + {grace},
                if(ended_last, ('closed', 'client', end_reason, 0),
                   ('closed', 'server', 'inferred', 0)),
            ('open', NULL, NULL, toUInt8({idle} <= timeout)))"""
    seconds = (
        "if(ended_last AND isNotNull(reported), assumeNotNull(reported),"
        " greatest(0., (toUnixTimestamp64Micro(last_time) - toUnixTimestamp64Micro(started_at))"
        " / 1e6 - away_raw))"
    )
    chosen_range = (
        "" if everything else f"WHERE started_at >= {b.time(start)} AND started_at < {b.time(end)}"
    )
    return f"""
        SELECT sid AS session_id, player, version, platform, first_key,
               ifNull(started, first_time) AS started_at, last_time AS last_event_at,
               {timeout} AS timeout,
               last_end.3 AS end_reason,
               {ended_last} AS ended_last,
               arrayFilter(r -> r.3 <= timeout, returns_all) AS inside,
               arrayReduce('sumKahan', arrayMap(r -> r.3, inside)) AS away_raw,
               {outcome} AS outcome_row,
               outcome_row.1 AS status, outcome_row.2 AS closed_by, outcome_row.3 AS outcome_reason,
               outcome_row.4 AS in_progress,
               {seconds} AS seconds_raw,
               {filters.python_round_scaled("seconds_raw", 1)} AS tenths,
               tenths / 10. AS seconds,
               {python_round("away_raw", 1)} AS away_seconds,
               length(trips_all) AS trips,
               timeouts = 0 AND text_reasons = 0 AS old_way,
               arrayMap(r -> (r.3, r.4), returns_all) AS returns,
               arrayMap(r -> r.3, trips_all) AS trip_causes,
               arrayMap(r -> (r.1, r.2), trips_all) AS trip_keys,
               end_delays
        FROM ({grouped})
        {chosen_range}"""


def summaries(clickhouse, game_id, start, end, chosen=None, now=None, *, limit=None):
    """SessionState.summary of the sessions that started in the range, newest first (a page of
    them: Python only sees `limit` rows)."""
    b = Binder()
    sql = sessions_sql(b, game_id, start, end, chosen, now)
    sql = f"""SELECT session_id, player, started_at, last_event_at, status, closed_by,
                     outcome_reason, in_progress, seconds, away_seconds, trips, timeout, old_way
              FROM ({sql}) ORDER BY started_at DESC, session_id"""
    if limit is not None:
        sql += f" LIMIT {b.integer(limit)}"
    rows = clickhouse.read(sql, b.values).result_rows
    return [
        {
            "session_id": row[0],
            "player": row[1],
            "started_at": _text(row[2]),
            "last_event_at": _text(row[3]),
            "status": row[4],
            "closed_by": row[5],
            "end_reason": row[6],
            "in_progress": bool(row[7]),
            "seconds": row[8],
            "away_seconds": row[9],
            "trips": row[10],
            "timeout_seconds": row[11],
            "measured_old_way": bool(row[12]),
        }
        for row in rows
    ]


def _text(moment):
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def playtime(clickhouse, game_id, start, end, chosen=None, now=None):
    """session_report.playtime: sessions that started in the range, their players and play time
    (each session's length rounded to tenths of a second, then added up)."""
    b = Binder()
    sql = sessions_sql(b, game_id, start, end, chosen, now)
    row = clickhouse.read(
        f"SELECT count(), uniqExact(player), sum(tenths) FROM ({sql})", b.values
    ).result_rows[0]
    return {"sessions": row[0], "players": row[1], "play_seconds": round(row[2] / 10, 1)}


def _bars(counts, buckets):
    return [
        {"label": label, "sessions": number}
        for (_, label), number in zip(buckets, counts, strict=True)
    ]


def _bucket_sql(b, value, buckets):
    """SQL: the label of the first bucket a value fits (value <= top; the last has no top)."""
    parts = [
        f"{value} <= {b.number(top)}, {b.text(label)}" for top, label in buckets if top is not None
    ]
    return f"multiIf({', '.join(parts)}, {b.text(buckets[-1][1])})"


def _ordered_sum(values):
    """SQL: the sum of an array added left to right, as Python's sum() adds a list."""
    return f"arrayFold((total, x) -> total + x, {values}, toFloat64(0))"


def _median(values):
    """SQL: statistics.median of an array (the mean of the middle two of an even count)."""
    return (
        f"if(empty({values}), NULL, if(length({values}) % 2 = 1,"
        f" arraySort({values})[intDiv(length({values}), 2) + 1],"
        f" (arraySort({values})[intDiv(length({values}), 2)]"
        f" + arraySort({values})[intDiv(length({values}), 2) + 1]) / 2))"
    )


def _rounded(expression):
    return f"if(isNull({expression}), NULL, {python_round(f'assumeNotNull({expression})', 1)})"


def _mean_sql(values, count):
    return _rounded(f"if({count} = 0, NULL, {_ordered_sum(values)} / {count})")


def _ordered(values):
    """SQL: per-session values (an array column) of every session, in the order SessionState met
    the sessions, as one flat array."""
    return f"arrayFlatten(arrayMap(s -> s.2, arraySort(groupArray((first_key, {values})))))"


def _counts(b, value, buckets, where="1"):
    """SQL: one count per bucket of `value` (a column), as an array."""
    return (
        "["
        + ", ".join(
            f"countIf({where} AND {_bucket_sql(b, value, buckets)} = {b.text(label)})"
            for _, label in buckets
        )
        + "]"
    )


def _array_counts(b, values, buckets):
    """SQL: one count per bucket over an array column of every session, as an array."""
    return (
        "["
        + ", ".join(
            f"sum(arrayCount(x -> {_bucket_sql(b, 'x', buckets)} = {b.text(label)}, {values}))"
            for _, label in buckets
        )
        + "]"
    )


def report(
    clickhouse,
    game_id,
    start,
    end,
    chosen=None,
    timezone_offset_minutes=0,
    now=None,
    *,
    include_quality=False,
):
    """Compute totals, daily figures and optional quality rows from one session scan."""
    from ..insights import version_key

    now = now or session_state.clock()
    closed_count = "countIf(status = 'closed')"
    # Lengths of closed sessions in the order SessionState met them (sums are added in order).
    closed = "arrayMap(s -> s.2, arraySort(groupArrayIf((first_key, seconds), status = 'closed')))"
    b = Binder()
    sessions = sessions_sql(b, game_id, start, end, chosen, now)
    leaves = (
        "arraySort(arrayFlatten(groupArray(arrayMap((cause, at) -> (first_key, at, cause),"
        " trip_causes, trip_keys))))"
    )
    ad_aways = "arrayMap(r -> r.3, arrayFilter(r -> r.4 = 'Ad', inside))"
    day = filters.local_day(b, timezone_offset_minutes, "started_at")
    groups = "(), (day), (platform, version)" if include_quality else "(), (day)"
    kind = (
        "multiIf(grouping(day) = 0, 1, grouping(platform) = 0, 2, 0)"
        if include_quality
        else ("if(grouping(day) = 0, 1, 0)")
    )
    dimensions = "platform, version" if include_quality else "'', ''"
    quality = (
        f""", countIf(closed_by = 'client'), countIf(outcome_reason = 'inferred'),
              {_median("arrayFlatten(groupArray(end_delays))")}"""
        if include_quality
        else ""
    )
    found = clickhouse.read(
        f"""SELECT {kind} AS kind, day, {dimensions},
                   count(), uniqExact(player), sum(tenths), {closed_count},
                   countIf(in_progress = 1), countIf(status = 'open' AND in_progress = 0),
                   {_mean_sql(closed, closed_count)}, {_rounded(_median(closed))},
                   {_ordered_sum(_ordered("arrayMap(r -> r.3, inside)"))},
                   {_ordered_sum(_ordered(ad_aways))},
                   countIf(old_way), countIf(old_way = 0), minIf(started_at, old_way = 0),
                   groupUniqArrayIf(version, old_way = 0),
                   sumMapIf([assumeNotNull(outcome_reason)], [toUInt64(1)], status = 'closed'),
                   {_counts(b, "seconds", LENGTHS, "status = 'closed'")},
                   {_counts(b, "trips", TRIPS)},
                   {_array_counts(b, "arrayMap(r -> r.1, returns)", AWAYS)},
                   arrayMap(c -> (c, countEqual(arrayMap(t -> t.3, {leaves}), c)),
                            arrayDistinct(arrayMap(t -> t.3, {leaves})))
                   {quality}
            FROM (SELECT *, {day} AS day FROM ({sessions}))
            GROUP BY GROUPING SETS ({groups}) ORDER BY kind, day""",
        b.values,
    ).result_rows
    days, quality_rows = [], []
    for group, date, platform, version, *values in found:
        if group == 0:
            row = values[:19]
        elif group == 1:
            days.append(
                {
                    "day": date.isoformat(),
                    "sessions": values[0],
                    "average_seconds": values[6],
                    "median_seconds": values[7],
                }
            )
        else:
            client, inferred, delay = values[19:]
            quality_rows.append((platform, version, values[0], values[3], client, inferred, delay))
    (
        count,
        players,
        tenths,
        finished,
        in_progress,
        waiting,
        average,
        middle,
        away,
        ad_away,
        old_way,
        modern,
        modern_at,
        modern_versions,
        ends,
        lengths,
        trips,
        aways,
        causes,
    ) = row
    offset = timedelta(minutes=timezone_offset_minutes)
    change = None
    if modern and modern != count:
        at = _text(modern_at)
        change = {
            "version": min(modern_versions, key=version_key),
            "at": at,
            "day": (datetime.fromisoformat(at) + offset).date().isoformat(),
        }
    answer = {
        "sessions": count,
        "players": players,
        "play_seconds": round((tenths or 0) / 10, 1),
        "closed": finished,
        "in_progress": in_progress,
        "waiting": waiting,
        "average_seconds": average,
        "median_seconds": middle,
        "away_seconds": round(away, 1),
        "ad_away_seconds": round(ad_away, 1),
        "old_way": old_way,
        "ends": dict(zip(*ends, strict=True)),
        "days": days,
        "changing_from": (now + offset - timedelta(days=CHANGING_DAYS - 1)).date().isoformat(),
        "measure_change": change,
        "lengths": _bars(lengths, LENGTHS),
        "trips": _bars(trips, TRIPS),
        "aways": _bars(aways, AWAYS),
        # Counter.most_common: most first, ties in the order the causes were first met
        "leaves": [
            {"cause": cause, "trips": number}
            for cause, number in sorted(causes, key=lambda item: -item[1])
        ],
        "previous_runs": previous_runs(clickhouse, game_id, start, end, chosen),
    }

    if include_quality:
        answer["quality_rows"] = quality_rows
    return answer


def previous_runs(clickhouse, game_id, start, end, chosen=None):
    """session_report._previous_runs: launches after the app ended in the background (the
    APP_ANALYSIS Launch events of the range, in the sessions read for it): why, and which ad."""
    b = Binder()
    launches = f"""
        SELECT if(ifNull(prev_reason, '') = '', 'Unknown', prev_reason) AS reason,
               nullIf(ifNull(prev_importance, ''), '') AS importance,
               if(ifNull(prev_ad, '') = '', 'unknown', prev_ad) AS ad, (ct, eid) AS position
        FROM ({events_sql(b, game_id, start, end, chosen)})
        WHERE name = 'APP_ANALYSIS' AND app_state = 'Launch' AND prev_exit = 'Background'
          AND ct >= {b.time(start)} AND ct < {b.time(end)}"""
    combinations = clickhouse.read(
        f"""SELECT reason, importance, ad, count(), min(position)
            FROM ({launches}) GROUP BY reason, importance, ad""",
        b.values,
    ).result_rows
    formats, reasons = {}, {}
    for reason, importance, ad, count, start in combinations:
        uses, first = formats.get(ad, (0, start))
        formats[ad] = uses + count, min(first, start)
        ads, launches, first = reasons.setdefault((reason, importance), ({}, 0, start))
        ads[ad] = count
        reasons[(reason, importance)] = ads, launches + count, min(first, start)
    ordered = sorted(reasons.items(), key=lambda item: (-item[1][1], item[1][2]))
    return {
        "total": sum(launches for _, (_, launches, _) in ordered),
        "formats": sorted(formats, key=lambda ad: (-formats[ad][0], formats[ad][1])),
        "rows": [
            {
                "reason": reason,
                "importance": importance,
                "launches": launches,
                "ads": dict(sorted(ads.items())),
            }
            for (reason, importance), (ads, launches, _) in ordered
        ],
    }
