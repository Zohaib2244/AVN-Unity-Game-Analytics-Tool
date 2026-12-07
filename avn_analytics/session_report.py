"""The Sessions page: how long sessions are, how they end, why players left and whether the numbers
can be trusted. Use kept session lengths and closure inputs when the range covers the whole session.

A session belongs to the day it started. Events are read a day beyond each end of the range, so a
session that crosses the edge is whole, and is counted only if it began inside.
"""

from collections import Counter, defaultdict

from .insights import (
    EXCLUDE_FIELDS,
    FILTER_FIELDS,
    version_key,
)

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


def _bars(values, buckets):
    counts = Counter()
    for value in values:
        counts[next(label for top, label in buckets if top is None or value <= top)] += 1
    return [{"label": label, "sessions": counts[label]} for _, label in buckets]
