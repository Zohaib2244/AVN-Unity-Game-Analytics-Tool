"""Pages answered by ClickHouse (PLAN.md phase 5): same routes, same JSON, another function.

Each module here gives one page's numbers from the `events` table through the shared read layer
(`ch/filters.py`, `ch/sessions.py`, ...). The Python around the queries only shapes bounded
results (one row per day, group or listed player); the answer's wording and rounding come from
the `*_answer` functions of the matching top-level module (ads.py, events.py, ...), so the page,
NutBot and MCP say the same thing. Reads run as the read-only user with the query limits of
`ClickHouse.read`.

Exact reads. A duplicate event (two identical SDK retries racing past the ingest ID check) is
visible until a background merge removes it. Pages that count events of a date range read with
FINAL (`exact`), which is cheap there because the range prunes the scan to its days. Whole-
history totals that are polled or shown on every visit (the Games list totals, the live meter)
read without it: reading every event's sorting key for each request would cost far more than a
duplicate that lives until the next merge (docs/clickhouse/DIFFERENCES.md).
"""


class _Exact:
    """A ClickHouse whose reads all use FINAL (see the module notes)."""

    def __init__(self, clickhouse):
        self._clickhouse = clickhouse

    def read(self, sql, parameters=None, **options):
        return self._clickhouse.read(sql, parameters, **{**options, "final": True})

    def __getattr__(self, name):
        return getattr(self._clickhouse, name)


def exact(clickhouse):
    return clickhouse if isinstance(clickhouse, _Exact) else _Exact(clickhouse)


def loose(clickhouse):
    """The same ClickHouse without FINAL, for estimates a duplicate does not change."""
    return clickhouse._clickhouse if isinstance(clickhouse, _Exact) else clickhouse


def rows(clickhouse, sql, parameters, **options):
    """A read's rows as dicts by column name."""
    result = clickhouse.read(sql, parameters, **options)
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def time_text(moment):
    """A DateTime64 from ClickHouse as models.timestamp() text (how SQLite stored times)."""
    from datetime import UTC

    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")
