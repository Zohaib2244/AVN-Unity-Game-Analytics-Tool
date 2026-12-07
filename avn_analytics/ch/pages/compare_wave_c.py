"""Wave C pages for the read-only server comparison (scripts/ch_compare.py).

Each entry holds the keyword arguments of that script's `Page`: `sqlite(storage, case)` and
`clickhouse(clickhouse, storage, case)` answer the same question; `case` carries `game`, `start`,
`end`, `filters` and `offset` (the viewer's time zone). `ranged` False means the page is asked
once per game, not once per range.

Device specs are left out: they ask a public website about one player's phone, so both sides
would mostly time that website. Story is left out too: it is one player's page, and the script
asks about ranges of whole games.

Registered in the script with `PAGES += [Page(**entry) for entry in compare_wave_c.ENTRIES]`.
"""

from datetime import date, timedelta

from ... import acquisition_report, ad_report, ads, cleanup, insights, journeys, separators
from . import acquisition, funnel, retention, versions
from . import ads as ch_ads
from . import journeys as ch_journeys
from . import separators as ch_separators

# A funnel every game can answer: opens, then any session start, then any level result.
FUNNEL = {
    "steps": [{"event": "first_open"}, {"event": "session_start"}, {"event": "LEVEL_ANALYSIS"}],
    "breakdown": "app_version",
}


def _funnel(case):
    return {**FUNNEL, "filters": case.filters}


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
    {
        "name": "ad-revenue",
        "label": "Ad revenue",
        "sqlite": lambda storage, case: ads.revenue(
            storage, case.game, case.start, case.end, case.filters, "format", 40
        ),
        "clickhouse": lambda clickhouse, storage, case: ch_ads.revenue(
            clickhouse, storage, case.game, case.start, case.end, case.filters, "format", 40
        ),
    },
    *(
        {
            "name": f"ad-{name}",
            "label": label,
            "sqlite": lambda storage, case, page=page, extra=extra: page(
                storage, case.game, case.start, case.end, case.filters, *extra
            ),
            "clickhouse": lambda clickhouse, storage, case, page=ported, extra=extra: page(
                clickhouse, storage, case.game, case.start, case.end, case.filters, *extra
            ),
        }
        for name, label, page, ported, extra in (
            ("delivery", "Ad delivery", ads.delivery, ch_ads.delivery, ()),
            ("placements", "Ad placements", ads.placements, ch_ads.placements, ()),
            ("creatives", "Ad creatives", ads.creatives, ch_ads.creatives, (40,)),
            ("states", "Ad states", ad_report.states, ch_ads.states, ()),
            ("failures", "Ad failures", ad_report.failures, ch_ads.failures, ()),
        )
    ),
    {
        "name": "versions",
        "label": "Version data",
        "sqlite": lambda storage, case: cleanup.versions(storage, case.game),
        "clickhouse": lambda clickhouse, storage, case: versions.versions(
            clickhouse, storage, case.game
        ),
        "ranged": False,
    },
    {
        "name": "funnel",
        "label": "Funnel (first open, session, level)",
        "sqlite": lambda storage, case: insights.funnel(
            storage, case.game, case.start, case.end, _funnel(case)
        ),
        "clickhouse": lambda clickhouse, storage, case: funnel.funnel(
            clickhouse, storage, case.game, case.start, case.end, _funnel(case)
        ),
    },
    {
        "name": "who-stays",
        "label": "Who stays (day 7, first day)",
        "sqlite": lambda storage, case: separators.analyse(
            storage, case.game, case.start, case.end, case.filters
        ),
        "clickhouse": lambda clickhouse, storage, case: ch_separators.analyse(
            clickhouse, storage, case.game, case.start, case.end, case.filters
        ),
    },
    {
        "name": "journeys",
        "label": "Journeys (first open to level, any session)",
        "sqlite": lambda storage, case: journeys.journeys(
            storage, case.game, case.start, case.end, {**_funnel(case), "span": "all"}
        ),
        "clickhouse": lambda clickhouse, storage, case: ch_journeys.journeys_page(
            clickhouse, storage, case.game, case.start, case.end, {**_funnel(case), "span": "all"}
        ),
    },
]
