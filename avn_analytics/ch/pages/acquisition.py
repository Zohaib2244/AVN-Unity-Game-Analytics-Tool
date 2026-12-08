"""Acquisition (`insights/acquisition` and `insights/acquisition/cohorts`, acquisition_report.py)
from ClickHouse.

Both pages are built on legacy._load: the players whose first open (under the filters) is
in the range, each with their install record and, per UTC day of their whole history, the ad and
banner money they earned, plus the highest level they completed and whether they clicked a store
button. `load` combines first opens, install records and daily activity in one aggregation, yielding
one row per cohort player with their days as arrays. acquisition_report groups them and joins
the campaign costs (costs.py).

Read with FINAL: the money is a sum, which a duplicate event would change.
"""

from functools import partial

from ... import acquisition as legacy
from ... import acquisition_report
from ..filters import IDENTIFIED, Binder, Scope, has, param, real
from ..players import FIRST_OPEN, KEY, sqlite_integer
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
    scope = Scope(b, game_id, start, end, filters)
    game = b.game(game_id)
    first = f"events.name = {b.text(FIRST_OPEN)} AND {IDENTIFIED} AND {scope.where}"
    attribution = f"events.name = {b.text(legacy.ATTRIBUTION)}"
    install = f"{attribution} AND {has(b, 'STATE')} AND {param(b, 'STATE')} = 'Install'"
    sent = ", ".join(_text(b, key) for _, key in SOURCES)
    state = _text(b, "STATE")
    ad, level = b.text(legacy.AD_EVENT), b.text(legacy.LEVEL_EVENT)
    completed = f"if({has(b, 'LEVEL_NUMBER')}, {sqlite_integer(param(b, 'LEVEL_NUMBER'))}, NULL)"
    money = (
        f"if(events.name = {ad} AND {state} = 'Revenue', ifNull({real(b, 'REVENUE')}, 0), 0)"
        f" + if(events.name = {level}, ifNull({real(b, 'BANNER_REVENUE')}, 0), 0)"
    )
    picked = ", ".join(
        f"coalesce(record.{i + 1}, {b.text(legacy.UNATTRIBUTED)}) AS {name}"
        for i, (name, _) in enumerate(SOURCES)
    )
    data = rows(
        clickhouse,
        f"""SELECT pid, toString(toDate(first_open)) AS cday, {picked},
                   toUInt8(attributed) AS attributed, record.7 AS click, days, level, clicked,
                   first_open, sends, last_day, first_day
            FROM (
                SELECT *, max(sent_attribution) OVER () AS sends,
                       toString(max(last) OVER ()) AS last_day,
                       toString(min(earliest) OVER ()) AS first_day
                FROM (
                    SELECT pid, min(opened) AS first_open, min(day) AS earliest, max(day) AS last,
                           max(has_attribution) AS sent_attribution,
                           max(installed) AS attributed,
                           argMinIf(daily_install, install_key, installed) AS record,
                           groupArray((toString(day), money)) AS days, maxOrNull(level) AS level,
                           max(clicked) AS clicked
                    FROM (
                        SELECT events.player AS pid, toDate(events.client_time) AS day,
                               minOrNullIf(events.client_time, {first}) AS opened,
                               max({attribution}) AS has_attribution,
                               max({install}) AS installed,
                               minIf({KEY}, {install}) AS install_key,
                               argMinIf(({sent}, {_text(b, "CLICK_TIME")}), {KEY}, {install})
                                   AS daily_install,
                               sum({money}) AS money,
                               maxOrNullIf({completed}, events.name = {level}
                                           AND {state} = 'Completed') AS level,
                               max(events.name = {b.text(legacy.IAP_EVENT)}
                                   AND {state} = 'Clicked') AS clicked
                        FROM {scope.from_sql}
                        WHERE events.game_id = {game}
                        GROUP BY pid, day
                    )
                    GROUP BY pid
                )
            )
            ORDER BY first_open NULLS LAST, pid LIMIT {legacy.MAX_PLAYERS}""",
        b.values,
        spill_sort=True,
    )
    if not data or not data[0]["sends"]:
        return {
            "available": False,
            "note": "The game sends no attribution (ATTRIBUTION_ANALYSIS): "
            "install sources unknown.",
        }
    if data[0]["first_open"] is None:
        return dict(_NO_COHORT)
    first_day, last_day = data[0]["first_day"], data[0]["last_day"]
    cohort = []
    for item in data:
        if item.pop("first_open") is None:
            break
        for key in ("sends", "first_day", "last_day"):
            del item[key]
        item["days"] = dict(sorted(item["days"]))
        item["clicked"] = bool(item["clicked"])
        cohort.append(item)
    return {"players": cohort, "last_day": last_day, "first_day": first_day}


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
