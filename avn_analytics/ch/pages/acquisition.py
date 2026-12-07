"""Acquisition (`insights/acquisition` and `insights/acquisition/cohorts`, acquisition_report.py)
from ClickHouse.

Both pages are built on legacy._load: the players whose first open (under the filters) is
in the range, each with their install record and, per UTC day of their whole history, the ad and
banner money they earned, plus the highest level they completed and whether they clicked a store
button. `load` gives the same in two queries (the cohort with its install records, then one row
per cohort player with their days as arrays); acquisition_report groups them, joins the campaign
costs (costs.py, unchanged) and words the page.

Read with FINAL: the money is a sum, which a duplicate event would change.
"""

from functools import partial

from ... import acquisition as legacy
from ... import acquisition_report
from ..filters import Binder, has, param, real
from ..players import KEY, first_open_cohort_sql, sqlite_integer
from . import exact, rows

SOURCES = (
    ("media_source", "MEDIA_SOURCE"),
    ("campaign", "CAMPAIGN"),
    ("channel", "CHANNEL"),
    ("creative", "AD"),
    ("site", "SITE_ID"),
    ("status", "AF_STATUS"),
)
_NO_COHORT = {
    "available": False,
    "note": "No player opened the game for the first time in this range (with these filters).",
}


def _text(b, key):
    return f"if({has(b, key)}, {param(b, key)}, NULL)"


def load(clickhouse, storage, game_id, start, end, filters):
    """legacy._load from ClickHouse: {"players", "last_day", "first_day"} or the sentence
    to give when the game doesn't have the data."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    game = b.game(game_id)
    (sends,) = clickhouse.read(
        f"""SELECT count() > 0 FROM (SELECT 1 FROM events WHERE events.game_id = {game}
            AND events.name = {b.text(legacy.ATTRIBUTION)} LIMIT 1)""",
        b.values,
    ).result_rows[0]
    if not sends:
        return {
            "available": False,
            "note": "The game sends no attribution (ATTRIBUTION_ANALYSIS): "
            "install sources unknown.",
        }

    # The cohort and each player's first install record (of all time, under no filter). A tuple
    # keeps the values that were not sent (argMin skips a bare NULL).
    b = Binder()
    game = b.game(game_id)
    unattributed = b.text(legacy.UNATTRIBUTED)
    sent = ", ".join(_text(b, key) for _, key in SOURCES)
    picked = ", ".join(
        f"coalesce(installs.record.{i + 1}, {unattributed}) AS {name}"
        for i, (name, _) in enumerate(SOURCES)
    )
    install = (
        f"events.name = {b.text(legacy.ATTRIBUTION)} AND {has(b, 'STATE')}"
        f" AND {param(b, 'STATE')} = 'Install'"
    )
    first_opens = f"""SELECT pid, cday, first_time
        FROM ({first_open_cohort_sql(b, game_id, start, end, filters)})
        ORDER BY first_time, pid LIMIT {legacy.MAX_PLAYERS}"""
    cohort = rows(
        clickhouse,
        f"""SELECT cohort.pid AS pid, toString(cohort.cday) AS cday, {picked},
                   toUInt8(installs.pid != '') AS attributed,
                   if(installs.pid != '', installs.record.7, NULL) AS click
            FROM ({first_opens}) AS cohort
            LEFT JOIN (SELECT events.player AS pid,
                              argMin(({sent}, {_text(b, "CLICK_TIME")}), {KEY}) AS record
                       FROM events
                       WHERE events.game_id = {game} AND {install} AND events.player != ''
                       GROUP BY pid) AS installs ON installs.pid = cohort.pid
            ORDER BY cohort.first_time, cohort.pid""",
        b.values,
    )
    if not cohort:
        return dict(_NO_COHORT)
    for item in cohort:
        item["attributed"] = int(item["attributed"])

    # What each cohort player did, per UTC day of all their events.
    state = f"if({has(b, 'STATE')}, {param(b, 'STATE')}, NULL)"
    ad, level = b.text(legacy.AD_EVENT), b.text(legacy.LEVEL_EVENT)
    completed = f"if({has(b, 'LEVEL_NUMBER')}, {sqlite_integer(param(b, 'LEVEL_NUMBER'))}, NULL)"
    money = (
        f"if(events.name = {ad} AND {state} = 'Revenue', ifNull({real(b, 'REVENUE')}, 0), 0)"
        f" + if(events.name = {level}, ifNull({real(b, 'BANNER_REVENUE')}, 0), 0)"
    )
    days, highest, clicked = {}, {}, set()
    for row in rows(
        clickhouse,
        f"""SELECT pid, groupArray((day, money)) AS days, maxOrNull(level) AS level,
                   max(clicked) AS clicked
            FROM (SELECT events.player AS pid, toString(toDate(events.client_time)) AS day,
                         sum({money}) AS money,
                         maxOrNullIf({completed}, events.name = {level}
                                     AND {state} = 'Completed') AS level,
                         max(events.name = {b.text(legacy.IAP_EVENT)}
                             AND {state} = 'Clicked') AS clicked
                  FROM events
                  WHERE events.game_id = {game}
                        AND events.player IN (SELECT pid FROM ({first_opens}))
                  GROUP BY pid, day)
            GROUP BY pid""",
        b.values,
    ):
        days[row["pid"]] = dict(sorted(row["days"]))
        if row["level"] is not None:
            highest[row["pid"]] = row["level"]
        if row["clicked"]:
            clicked.add(row["pid"])

    b = Binder()
    newest, oldest = clickhouse.read(
        f"""SELECT toString(toDate(max(events.client_time))),
                   toString(toDate(min(events.client_time)))
            FROM events WHERE events.game_id = {b.game(game_id)}""",
        b.values,
    ).result_rows[0]
    for item in cohort:
        item["days"] = days.get(item["pid"], {})
        item["level"] = highest.get(item["pid"])
        item["clicked"] = item["pid"] in clicked
    return {"players": cohort, "last_day": newest, "first_day": oldest}


def report(clickhouse, storage, game_id, start, end, filters, start_day, end_day, group_by=None):
    return acquisition_report.report(
        storage,
        game_id,
        start,
        end,
        filters,
        start_day,
        end_day,
        group_by,
        loader=partial(load, clickhouse),
    )


def cohorts(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters,
    start_day,
    end_day,
    campaign=None,
    source=None,
):
    return acquisition_report.cohorts(
        storage,
        game_id,
        start,
        end,
        filters,
        start_day,
        end_day,
        campaign,
        source,
        loader=partial(load, clickhouse),
    )


def acquisition(clickhouse, storage, game_id, start, end, filters, group_by=None, limit=15):
    return legacy.acquisition(
        storage, game_id, start, end, filters, group_by, limit, loader=partial(load, clickhouse)
    )


def ltv(clickhouse, storage, game_id, start, end, filters, group_by=None, days=None, limit=15):
    return legacy.ltv(
        storage,
        game_id,
        start,
        end,
        filters,
        group_by,
        days,
        limit,
        loader=partial(load, clickhouse),
    )
