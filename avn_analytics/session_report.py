"""The Sessions page: how long sessions are, how they end, why players left and whether the numbers
can be trusted. Use kept session lengths and closure inputs when the range covers the whole session.

A session belongs to the day it started. Events are read a day beyond each end of the range, so a
session that crosses the edge is whole, and is counted only if it began inside.
"""

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

from . import activity, analytics, readbudget, session_state, summaries, usage
from .insights import (
    EXCLUDE_FIELDS,
    FILTER_FIELDS,
    LEGACY,
    facts_source,
    read_source,
    rolled,
    rollup_through,
    version_key,
    where,
)
from .models import timestamp
from .session_state import WATCHED_SQL, SessionState, seconds_between

EDGE = timedelta(days=1)
CHANGING_DAYS = 2  # phones deliver late, so today and yesterday can still change
LENGTHS = (
    (10, "Under 10s"),
    (30, "10–30s"),
    (60, "30s–1m"),
    (300, "1–5m"),
    (900, "5–15m"),
    (1800, "15–30m"),
    (None, "Over 30m"),
)
AWAYS = (
    (10, "Under 10s"),
    (30, "10–30s"),
    (60, "30s–1m"),
    (300, "1–5m"),
    (1800, "5–30m"),
    (None, "Over 30m, new session"),
)
TRIPS = ((0, "None"), (1, "1"), (2, "2"), (3, "3"), (4, "4"), (None, "5 or more"))
PLAIN_FILTERS = {"platform", "app_version"}  # what the ingest tally can be filtered by


def _bars(values, buckets):
    counts = Counter()
    for value in values:
        counts[next(label for top, label in buckets if top is None or value <= top)] += 1
    return [{"label": label, "sessions": counts[label]} for _, label in buckets]


def _middle(values):
    return round(median(values), 1) if values else None


def _mean(values):
    return round(sum(values) / len(values), 1) if values else None


class _Session:
    __slots__ = ("state", "player", "version", "platform", "end_delays")

    def __init__(self):
        self.state = SessionState()
        self.player = self.version = self.platform = None
        self.end_delays = []


def _edges(start, end):
    return (
        timestamp(datetime.fromisoformat(start) - EDGE),
        timestamp(datetime.fromisoformat(end) + EDGE),
    )


def _kept_sessions(connection, source, first, last, filters, through):
    """The session rows that fully cover the selected facts, with no newer facts to replay."""
    condition, args = where(first, last, filters, source=rolled(source))
    connection.execute(
        f"""CREATE TEMP TABLE covered_sessions AS
            WITH selected AS (
                SELECT session_id AS covered_id, min(player) AS covered_player,
                       min(first_ts) AS covered_first, max(last_ts) AS covered_last,
                       sum(events) AS selected_events,
                       coalesce(min(first_ts) FILTER (WHERE name='session_start'),
                                min(first_ts)) AS started_at
                FROM activity_hours
                WHERE {condition} AND player IS NOT NULL AND session_id IS NOT NULL
                GROUP BY session_id
                -- A session split between players (a login part-way) is replayed: the kept
                -- row belongs to one player, so its counts can't stand for both.
                HAVING count(DISTINCT player) = 1
                   AND sum(CASE WHEN name='session_start' THEN events ELSE 0 END) <= 1
                   AND sum(CASE WHEN name='session_end' THEN events ELSE 0 END) <= 1
            )
            SELECT covered_id,
                   {analytics.encode_sql("covered_first")} AS covered_first,
                   {analytics.encode_sql("covered_last")} AS covered_last, a.seconds, a.has_end,
                   a.end_reason, a.ended_last, a.received, a.timeout, covered_player, started_at
            FROM selected JOIN activity_sessions AS a
              ON a.session_id=covered_id AND a.player=covered_player
             AND a.events=selected_events
            WHERE NOT EXISTS (
                SELECT 1 FROM analytics_facts WHERE session_id=covered_id AND id > ?
            )""",
        (*args, through),
    )
    connection.execute(
        "CREATE UNIQUE INDEX temp.covered_session_id ON covered_sessions(covered_id)"
    )
    return {row[0]: tuple(row)[3:9] for row in connection.execute("SELECT * FROM covered_sessions")}


def _read(connection, source, start, end, filters, through=None, *, details=True):
    """Replay partial or changed sessions, and read the detail fields of complete sessions."""
    first, last = _edges(start, end)
    condition, args = where(first, last, filters, source=source)
    sessions, launches = defaultdict(_Session), []
    dimensions = source.dimensions
    kept = _kept_sessions(connection, source, first, last, filters, through) if through else {}
    join = extra = ordering = ""
    if kept:
        join = f"LEFT JOIN covered_sessions ON covered_id={source.session}"
        # The original replay visits facts in time/index order. Keep the first and last rows
        # for the session order and the last version/platform, plus every report detail event.
        extra = (
            f"AND (covered_id IS NULL OR name IN ({WATCHED_SQL}) "
            f"OR {source.time} IN (covered_first, covered_last))"
        )
        ordering = f"ORDER BY {source.time}, id"
        if not details:
            extra = "AND covered_id IS NULL"
    if analytics.archived_fact_id(connection):
        rows = activity.session_facts(
            connection,
            f"{condition} AND {source.identified}",
            args,
            source.time,
            details=True,
            bounds=(first, last),
            order="ORDER BY ordered_time, id",
        )
    else:
        rows = connection.execute(
            f"""SELECT {source.session} AS session_id, {source.player} AS player, name, client_ts,
                       server_ts, {source.param("seq")} AS seq,
                       CASE WHEN name IN ({WATCHED_SQL}) THEN {source.params} END AS params,
                       {dimensions["app_version"]} AS app_version,
                       {dimensions["platform"]} AS platform
                FROM {source.table} {join} WHERE {condition} AND {source.identified}
                {extra} {ordering}""",
            args,
        )
    for row in readbudget.ticked(rows):
        name, client_ts, server_ts = row["name"], row["client_ts"], row["server_ts"]
        if row["session_id"] is None:
            continue
        session = sessions[row["session_id"]]
        session.state.add(name, client_ts, server_ts, row["seq"], row["params"])
        session.player = row["player"]
        session.version, session.platform = row["app_version"], row["platform"]
        if not details:
            continue
        if name == "session_end":
            session.end_delays.append(seconds_between(client_ts, server_ts))
        elif name == "APP_ANALYSIS" and start <= client_ts < end:
            params = json.loads(row["params"] or "{}")
            if params.get("STATE") == "Launch" and params.get("PREV_EXIT") == "Background":
                launches.append(params)
    return sessions, launches, kept


def _archive_source(connection, source, filters):
    """An archived game reads sessions from the facts (plus the kept replay rows), and refuses
    segments its retained history can't answer."""
    if not analytics.archived_fact_id(connection):
        return source
    if not source.facts:
        source = facts_source(connection)
    from .history import boundaries, segment_guard

    segment_guard(boundaries(connection), (filters or {}).get("segments"), source)
    return source


def _through(connection, source, start, end, filters, settings):
    if source.integer_times and activity.SUMMARY.enabled(settings):
        return rollup_through(connection, source, *_edges(start, end), filters)
    return None


def _chosen_ids(sessions, start, end):
    return [
        key
        for key, item in readbudget.ticked(sessions.items())
        if start <= item.state.started_at < end
    ]


def _playtime(rows):
    players = set()
    lengths = []
    for player, seconds in readbudget.ticked(rows):
        players.add(player)
        lengths.append(seconds)
    return {
        "sessions": len(lengths),
        "players": len(players),
        "play_seconds": round(session_state.total(lengths), 1),
    }


def playtime(connection, source, start, end, filters, settings):
    """The Sessions totals without loading detail events for entirely covered sessions."""
    source = _archive_source(connection, source, filters)
    through = _through(connection, source, start, end, filters, settings)
    sessions, _, kept = _read(connection, source, start, end, filters, through, details=False)

    def rows():
        if kept:
            yield from (
                (player, round(seconds, 1))
                for player, seconds in connection.execute(
                    "SELECT covered_player, seconds FROM covered_sessions "
                    "WHERE started_at>=? AND started_at<?",
                    (start, end),
                )
            )
        for key in _chosen_ids(sessions, start, end):
            # An archived game replays every session, kept ones too: those were counted above.
            if key in kept:
                continue
            session = sessions[key]
            yield session.player, round(session.state.seconds, 1)

    return _playtime(rows())


def _outcome(session, kept, now):
    result = session.state.summary(now)
    if kept:
        seconds, *inputs = kept
        status, closed_by, reason, in_progress = session_state.outcome(*inputs, now)
        result.update(
            status=status,
            closed_by=closed_by,
            end_reason=reason,
            in_progress=in_progress,
            seconds=round(seconds, 1),
        )
    return result


def _previous_runs(launches):
    """Launches after the app ended in the background: why, and with which ad open."""
    rows = {}
    formats = Counter()
    for params in readbudget.ticked(launches):
        reason = params.get("PREV_EXIT_REASON") or "Unknown"
        importance = params.get("PREV_EXIT_IMPORTANCE") or None
        # "None" is an answer: no ad was open. Absent is an older app that can't say.
        ad = params.get("PREV_EXIT_AD") or "unknown"
        row = rows.setdefault(
            (reason, importance),
            {"reason": reason, "importance": importance, "launches": 0, "ads": Counter()},
        )
        row["launches"] += 1
        row["ads"][ad] += 1
        formats[ad] += 1
    ordered = sorted(rows.values(), key=lambda row: row["launches"], reverse=True)
    return {
        "total": len(launches),
        "formats": [name for name, _ in formats.most_common()],
        "rows": [{**row, "ads": dict(row["ads"])} for row in ordered],
    }


def _measure_change(chosen):
    """The first day and version measured the new way, when older sessions are in the range too."""
    modern = [session for session in chosen if session.state.new_sdk]
    if not modern or len(modern) == len(chosen):
        return None
    version = min((session.version for session in modern), key=version_key)
    return {"version": version, "at": min(session.state.started_at for session in modern)}


def _keeps(filters, platform, app_version):
    values = {"platform": platform, "app_version": app_version}
    for field, dimension in FILTER_FIELDS.items():
        chosen = filters.get(field) or []
        if dimension in PLAIN_FILTERS and chosen and values[dimension] not in chosen:
            return False
    for field, dimension in EXCLUDE_FIELDS.items():
        if dimension in PLAIN_FILTERS and values[dimension] in (filters.get(field) or []):
            return False
    return True


def tally_answers(filters):
    """Whether the ingest tally can be read under these filters: it has no player, environment
    or country, so it cannot answer those."""
    supported = {"app_versions", "exclude_app_versions", "platforms", "exclude_platforms"}
    return not any(value for key, value in (filters or {}).items() if key not in supported)


def kept_tally(rows, filters):
    """The tally rows (dicts by platform, app_version, delivery) the filters keep."""
    return [dict(row) for row in rows if _keeps(filters or {}, row["platform"], row["app_version"])]


def _tally(connection, start, end, filters):
    if not tally_answers(filters):
        return None
    rows = connection.execute(
        """SELECT platform, app_version, delivery, sum(accepted) AS accepted,
                  sum(duplicates) AS duplicates, sum(rejected) AS rejected
           FROM ingest_tally WHERE day>=? AND day<=? GROUP BY platform, app_version, delivery""",
        (start[:10], end[:10]),
    ).fetchall()
    return kept_tally(rows, filters)


def _delivery(connection, source, start, end, filters, tally):
    """Events per delivery path, and how late a session_end arrived on it."""
    condition, args = where(start, end, filters, source=source)
    # Delivery is absent from both facts layouts. Apply the range, filters and end-only
    # restriction to facts first, then look up just that envelope field by event ID.
    delivery = LEGACY.envelope("delivery")
    if source.facts:
        delivery = f"(SELECT {delivery} FROM events WHERE events.event_id=analytics_facts.event_id)"
    delays = defaultdict(list)
    events = Counter()
    only_ends = "AND name='session_end'" if tally is not None else ""
    archived = analytics.archived_fact_id(connection)
    if archived:
        rows = activity.session_facts(
            connection,
            f"{condition} {only_ends}",
            args,
            source.time,
            bounds=(start, end),
            deliveries=True,
        )
    else:
        rows = connection.execute(
            f"""SELECT {delivery} AS delivery, name, {source.time} AS client_time,
                       {source.server_time} AS server_time
                FROM {source.table} WHERE {condition} {only_ends}""",
            args,
        )
    for row in readbudget.ticked(rows):
        if row["delivery"]:
            if row["name"] == "session_end":
                delays[row["delivery"]].append(
                    seconds_between(row["client_ts"], row["server_ts"])
                    if archived
                    else seconds_between(row["client_time"], row["server_time"])
                )
            if tally is None:
                events[row["delivery"]] += 1
    return delivery_rows(events, {name: _middle(values) for name, values in delays.items()}, tally)


def delivery_rows(events, middles, tally):
    """The delivery table: `events` per delivery path in the order they were met (the scanned
    events', when the tally can't answer), the median end delay per path, and the tally."""
    events = Counter(events)
    for row in tally or []:
        if row["delivery"]:
            events[row["delivery"]] += row["accepted"]
    return [
        {"delivery": name, "events": count, "median_end_delay": middles.get(name)}
        for name, count in events.most_common()
    ]


def _quality(chosen, outcomes, tally):
    """By platform and app version: is the fix working, and is anything being refused?"""
    rows = defaultdict(lambda: {"sessions": 0, "closed": 0, "client": 0, "inferred": 0})
    delays = defaultdict(list)
    for session, outcome in zip(chosen, outcomes, strict=True):
        key = (session.platform, session.version)
        row = rows[key]
        row["sessions"] += 1
        row["closed"] += outcome["status"] == "closed"
        row["client"] += outcome["closed_by"] == "client"
        row["inferred"] += outcome["end_reason"] == "inferred"
        delays[key] += session.end_delays
    return quality_rows(rows, {key: _middle(values) for key, values in delays.items()}, tally)


def quality_rows(sessions, middles, tally):
    """The data-quality table from the chosen sessions' counts per (platform, app version)
    ({"sessions", "closed", "client", "inferred"}), their median end delays and the tally."""
    rows = defaultdict(lambda: {"sessions": 0, "closed": 0, "client": 0, "inferred": 0})
    rows.update(sessions)
    counts = defaultdict(Counter)
    for row in tally or []:
        for field in ("accepted", "duplicates", "rejected"):
            counts[(row["platform"], row["app_version"])][field] += row[field]
    result = []
    for key in rows.keys() | counts.keys():
        row, count = rows[key], counts[key]
        sent = count["accepted"] + count["duplicates"]
        share = 100 / row["closed"] if row["closed"] else None
        result.append(
            {
                "platform": key[0],
                "app_version": key[1],
                **row,
                "client_percent": round(row["client"] * share, 1) if share else None,
                "inferred_percent": round(row["inferred"] * share, 1) if share else None,
                "median_end_delay": middles.get(key),
                "events": sent if tally is not None else None,
                "duplicate_percent": round(100 * count["duplicates"] / sent, 2) if sent else None,
                "rejected": count["rejected"] if tally is not None else None,
            }
        )
    return sorted(result, key=lambda row: (version_key(row["app_version"]), row["platform"]))[::-1]


def report(storage, game_id, start, end, filters, timezone_offset_minutes=0):
    storage.get_game(game_id)
    now = session_state.clock()
    with (
        storage.connect(storage.game_path(game_id)) as connection,
        summaries.reading(connection, lambda: read_source(storage, connection)) as source,
    ):
        source = _archive_source(connection, source, filters)
        through = _through(connection, source, start, end, filters, storage.settings)
        sessions, launches, kept = _read(connection, source, start, end, filters, through)
        usage.mark("summary" if kept else "facts" if source.facts else "raw")
        chosen_ids = _chosen_ids(sessions, start, end)
        tally = _tally(connection, start, end, filters)
        delivery = _delivery(connection, source, start, end, filters, tally)
    chosen = [sessions[key] for key in chosen_ids]
    outcomes = [
        _outcome(sessions[key], kept.get(key), now) for key in readbudget.ticked(chosen_ids)
    ]
    finished = [item for item in outcomes if item["status"] == "closed"]
    lengths = [item["seconds"] for item in finished]
    offset = timedelta(minutes=timezone_offset_minutes)
    days = defaultdict(list)
    for item in outcomes:
        day = (datetime.fromisoformat(item["started_at"]) + offset).date().isoformat()
        days[day].append(item)
    returns = [away for item in chosen for away in item.state.returns]
    inside = [(away, cause) for item in chosen for away, cause in item.state.returns_inside]
    away_total = sum(away for away, _ in inside)
    ad_away = sum(away for away, cause in inside if cause == "Ad")
    leaves = Counter(cause for item in chosen for cause in item.state.trips)
    change = _measure_change(chosen)
    return {
        **_playtime(
            (item.player, outcome["seconds"])
            for item, outcome in zip(chosen, outcomes, strict=True)
        ),
        "closed": len(finished),
        "in_progress": sum(item["in_progress"] for item in outcomes),
        "waiting": sum(item["status"] == "open" and not item["in_progress"] for item in outcomes),
        "average_seconds": _mean(lengths),
        "median_seconds": _middle(lengths),
        "away_seconds": round(away_total, 1),
        "ad_away_seconds": round(ad_away, 1),
        "old_way": sum(item["measured_old_way"] for item in outcomes),
        "ends": dict(Counter(item["end_reason"] for item in finished)),
        "days": [
            {
                "day": day,
                "sessions": len(items),
                "average_seconds": _mean(
                    [item["seconds"] for item in items if item["status"] == "closed"]
                ),
                "median_seconds": _middle(
                    [item["seconds"] for item in items if item["status"] == "closed"]
                ),
            }
            for day, items in sorted(days.items())
        ],
        "changing_from": (now + offset - timedelta(days=CHANGING_DAYS - 1)).date().isoformat(),
        "measure_change": {
            **change,
            "day": (datetime.fromisoformat(change["at"]) + offset).date().isoformat(),
        }
        if change
        else None,
        "lengths": _bars(lengths, LENGTHS),
        "trips": _bars([item["trips"] for item in outcomes], TRIPS),
        "aways": _bars([away for away, _ in returns], AWAYS),
        "leaves": [{"cause": name, "trips": count} for name, count in leaves.most_common()],
        "previous_runs": _previous_runs(launches),
        "quality": _quality(chosen, outcomes, tally),
        "delivery": delivery,
        "ingest_counts_available": tally is not None,
    }
