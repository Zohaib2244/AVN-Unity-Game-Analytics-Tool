"""Wave C pages for the read-only server comparison (scripts/ch_compare.py).

Each entry holds the keyword arguments of that script's `Page`: `sqlite(storage, case)` and
`clickhouse(clickhouse, storage, case)` answer the same question; `case` carries `game`, `start`,
`end`, `filters` and `offset` (the viewer's time zone). `ranged` False means the page is asked
once per game, not once per range.

Registered in the script with `PAGES += [Page(**entry) for entry in compare_wave_c.ENTRIES]`.
"""

from datetime import date, timedelta

from ... import acquisition_report, insights
from . import acquisition, retention


def _days(case):
    """The range as the Acquisition pages take it: UTC days, both included."""
    first = date.fromisoformat(case.start[:10])
    return first, date.fromisoformat(case.end[:10]) - timedelta(days=1)


ENTRIES = [
    {
        "name": "retention",
        "label": "Retention",
        "sqlite": lambda storage, case: insights.retention(
            storage, case.game, case.start, case.end, case.filters, case.offset
        ),
        "clickhouse": lambda clickhouse, storage, case: retention.retention(
            clickhouse, storage, case.game, case.start, case.end, case.filters, case.offset
        ),
    },
    {
        "name": "acquisition",
        "label": "Acquisition",
        "sqlite": lambda storage, case: acquisition_report.report(
            storage, case.game, case.start, case.end, case.filters, *_days(case)
        ),
        "clickhouse": lambda clickhouse, storage, case: acquisition.report(
            clickhouse, storage, case.game, case.start, case.end, case.filters, *_days(case)
        ),
    },
    {
        "name": "acquisition-cohorts",
        "label": "Acquisition cohorts (every paid campaign)",
        "sqlite": lambda storage, case: acquisition_report.cohorts(
            storage, case.game, case.start, case.end, case.filters, *_days(case)
        ),
        "clickhouse": lambda clickhouse, storage, case: acquisition.cohorts(
            clickhouse, storage, case.game, case.start, case.end, case.filters, *_days(case)
        ),
    },
]
