"""Economy, onboarding and store: SQL aggregates with shared tool answers."""

from collections import defaultdict

from ... import systems as old
from ...ads import _choice
from ..filters import Binder, Scope, has, param, real
from ..players import sqlite_integer
from . import exact, rows


class _Read:
    def __init__(self, clickhouse, storage, game_id, start, end, filters):
        storage.get_game(game_id)
        self.ch, self.game = exact(clickhouse), game_id
        self.b = Binder()
        self.scope = Scope(self.b, game_id, start, end, filters)

    def text(self, key):
        return f"if({has(self.b, key)}, {param(self.b, key)}, NULL)"

    def number(self, key, integer=False):
        value = real(self.b, key)
        return (
            f"if(isNull({value}), NULL, {sqlite_integer(param(self.b, key))})" if integer else value
        )

    def table(self, name, columns):
        columns = ", ".join(f"{value} AS {key}" for key, value in columns.items())
        return f"""SELECT events.player AS player, events.session_id AS session_id,
                    events.client_time AS time, 1 AS events, {columns}
                   FROM {self.scope.from_sql} WHERE {self.scope.where}
                    AND events.name = {self.b.text(name)}"""

    def rows(self, query):
        return rows(self.ch, query, self.b.values)

    def exists(self, table):
        return self.rows(f"SELECT count() AS n FROM ({table})")[0]["n"] > 0


def _flow(r, table, currency, state):
    where = f"currency = {r.b.text(currency)} AND state = {r.b.text(state)}"
    total = r.rows(f"""SELECT ifNull(sum(amount),0) AS amount, count() AS events,
                          uniqExact(player) AS players FROM ({table}) WHERE {where}""")[0]
    sources = r.rows(f"""SELECT ifNull(source,'unspecified') AS source, ifNull(sum(amount),0)
                AS amount,
                              count() AS events FROM ({table}) WHERE {where}
                         GROUP BY source ORDER BY amount DESC, source LIMIT 10""")
    details = r.rows(f"""SELECT detail, ifNull(sum(amount),0) AS amount, count() AS events
                         FROM ({table}) WHERE {where} AND detail IS NOT NULL AND detail != ''
                         GROUP BY detail ORDER BY amount DESC, detail LIMIT 5""")
    return old.flow_answer(total, sources, details)


def _currencies(r, band):
    table = r.table(
        old.ECONOMY_EVENT,
        {
            "currency": f"ifNull(nullIf({r.text('CURRENCY')}, ''), 'unknown')",
            **{
                name: r.text(key)
                for name, key in [("state", "STATE"), ("source", "SOURCE"), ("detail", "DETAIL")]
            },
            **{name: r.number(key) for name, key in [("amount", "AMOUNT"), ("balance", "BALANCE")]},
            "level": r.number("LEVEL_NUMBER", True),
        },
    )
    if not r.exists(table):
        return old._absent("economy events", "ECONOMY_ANALYSIS")
    names = r.rows(f"""SELECT currency FROM ({table}) GROUP BY currency
                         ORDER BY count() DESC, currency LIMIT {old.MAX_CURRENCIES}""")
    currencies = []
    for item in names:
        name = item["currency"]
        earned, spent = (_flow(r, table, name, state) for state in ("Earned", "Spent"))
        bands = r.rows(f"""SELECT intDiv(greatest(level,1)-1,{band}) AS band, count() AS n,
                                  quantileExactInclusive(0.5)(balance) AS median
                           FROM ({table}) WHERE currency = {r.b.text(name)}
                             AND balance IS NOT NULL AND level IS NOT NULL
                           GROUP BY band ORDER BY band LIMIT {old.MAX_BANDS}""")
        balance = [
            {
                "levels": f"{v['band'] * band + 1}-{(v['band'] + 1) * band}",
                "first_level": v["band"] * band + 1,
                "balance_readings": v["n"],
                "median_balance": round(v["median"], 1),
            }
            for v in bands
        ]
        from_ads = next(
            (v["amount"] for v in earned["by_source"] if v["source"] == "rewarded_ad"), 0.0
        )
        currencies.append(
            {
                "currency": name,
                "earned": earned,
                "spent": spent,
                "net": old._money(earned["amount"] - spent["amount"]),
                "share_of_earned_from_rewarded_ads": old._ratio(from_ads, earned["amount"]),
                "median_balance_by_level_band": balance,
            }
        )
    return old.currencies_answer(currencies, band)


def _powerups(r):
    table = r.table(
        old.POWERUP_EVENT,
        {
            **{
                name: r.text(key)
                for name, key in [
                    ("state", "STATE"),
                    ("powerup", "POWERUP"),
                    ("source", "SOURCE"),
                    ("trig", "TRIGGER"),
                ]
            },
            "units": f"ifNull({r.number('AMOUNT')}, 1)",
        },
    )
    if not r.exists(table):
        return {**old._absent("power-up events", "POWERUP_ANALYSIS"), "powerups": []}
    found = r.rows(f"""SELECT ifNull(powerup,'unknown') AS powerup, state, count() AS events,
                              uniqExact(player) AS players, sum(units) AS amount
                       FROM ({table}) WHERE state IN ('Obtained','Used') GROUP BY powerup,state
                       ORDER BY powerup,state""")
    breakdown = r.rows(f"""SELECT ifNull(powerup,'unknown') AS powerup, state,
                    ifNull(if(state='Obtained',source,trig),'unspecified') AS how, sum(units)
                AS amount
                    FROM ({table}) WHERE state IN ('Obtained','Used') GROUP BY powerup,state,how
                    ORDER BY amount DESC, how""")
    players = {
        v["powerup"]: v["players"]
        for v in r.rows(f"""SELECT ifNull(powerup,'unknown') AS powerup,
                                 uniqExact(player) AS players FROM ({table}) GROUP BY powerup""")
    }
    return old.powerups_answer(found, breakdown, players)


def _completion(r):
    table = r.table(
        old.LEVEL_EVENT, {"state": r.text("STATE"), "used": r.number("POWERUPS_USED", True)}
    )
    found = r.rows(f"""SELECT used > 0 AS with_powerups, count() AS results,
                              countIf(state='Completed') AS completed
                        FROM ({table}) WHERE state IN ('Completed','Failed') AND used IS NOT NULL
                        GROUP BY with_powerups""")
    return old.completion_answer(found)


def economy(clickhouse, storage, game_id, start, end, filters, view=None, band=None):
    view = _choice(view, old.ECONOMY_VIEWS, "currency", "view")
    try:
        band = old.DEFAULT_BAND if band is None else int(band)
    except (TypeError, ValueError):
        band = 0
    if not 1 <= band <= old.MAX_BAND:
        raise ValueError(f"band is a whole number of levels from 1 to {old.MAX_BAND}.")
    r = _Read(clickhouse, storage, game_id, start, end, filters)
    return (
        _currencies(r, band)
        if view == "currency"
        else old.economy_answer(_powerups(r), _completion(r))
    )


def _tutorials(r):
    table = r.table(
        old.TUTORIAL_EVENT,
        {"state": r.text("STATE"), "tutorial": r.text("TUTORIAL"), "seconds": r.number("SECONDS")},
    )
    if not r.exists(table):
        return old._absent("tutorial events", "TUTORIAL_ANALYSIS")
    found = r.rows(f"""SELECT ifNull(tutorial,'unknown') AS tutorial,
                    uniqExactIf(player,state='Shown') AS shown,
                    uniqExactIf(player,state='Completed') AS completed,
                    uniqExactIf(player,state='Interrupted') AS interrupted,
                    quantileExactInclusiveOrNullIf(0.5)(seconds,state='Completed') AS median
                    FROM ({table}) GROUP BY tutorial ORDER BY shown DESC,tutorial""")
    return old.tutorials_answer(
        found, {v["tutorial"]: [v["median"]] for v in found if v["median"] is not None}
    )


def _first(r):
    b, scope = r.b, r.scope
    cohort = f"""SELECT events.player AS pid, argMin(events.session_id, (events.client_time,
                events.event_id)) AS sid,
                        min(events.client_time) AS t0 FROM {scope.from_sql} WHERE {scope.where}
                        AND events.player != '' AND events.name='first_open' GROUP BY pid
                        ORDER BY t0,pid LIMIT 200000"""
    found = r.rows(f"""SELECT c.pid AS pid, countIf(finished) AS finishes,
                       maxOrNullIf({r.number("LEVEL_NUMBER", True)}, finished) AS level,
                       (toUnixTimestamp64Micro(minIf(events.client_time, finished))
                         - toUnixTimestamp64Micro(c.t0))/1e6 AS seconds
                  FROM events INNER JOIN ({cohort}) c ON events.player=c.pid
                  WHERE events.game_id={b.game(r.game)} AND (events.name='first_open' OR
                    (events.session_id=c.sid AND events.name='LEVEL_ANALYSIS'
                     AND {param(b, "STATE")}='Completed' AS finished))
                  GROUP BY c.pid,c.t0""")
    if not found:
        return old._absent("first opens", "first_open (sent by the SDK)")
    completed = [
        {"pid": row["pid"], "level": row["level"], "seconds": row["seconds"]}
        for row in found
        if row["finishes"]
    ]
    return old.first_session_answer(len(found), completed)


def onboarding(clickhouse, storage, game_id, start, end, filters):
    r = _Read(clickhouse, storage, game_id, start, end, filters)
    return old.onboarding_answer(_tutorials(r), _first(r))


def _screens(r, limit, active):
    table = r.table(
        old.SCREEN_EVENT,
        {
            **{
                name: r.text(key)
                for name, key in [
                    ("state", "STATE"),
                    ("screen", "SCREEN"),
                    ("action", "ACTION"),
                    ("closed_by", "CLOSED_BY"),
                ]
            },
            "seconds": r.number("SECONDS_OPEN"),
        },
    )
    if not r.exists(table):
        return old._absent("screen events", "SCREEN_ANALYSIS")
    found = r.rows(f"""SELECT ifNull(screen,'unknown') AS screen, countIf(state='Opened') AS opens,
                        uniqExactIf(player,state='Opened') AS players,
                        quantileExactInclusiveOrNull(0.5)(seconds) AS median
                        FROM ({table}) GROUP BY screen ORDER BY opens DESC,screen LIMIT {limit}""")
    seconds = {v["screen"]: [v["median"]] for v in found if v["median"] is not None}
    closed = old._by(
        (v["screen"], (v["closed_by"], v["n"]))
        for v in r.rows(f"""SELECT ifNull(screen,'unknown') AS screen,
                   closed_by,count() AS n FROM ({table}) WHERE state='Closed' AND closed_by != ''
                   GROUP BY screen,closed_by ORDER BY n DESC,closed_by""")
    )
    actions = old._by(
        (v["screen"], (v["action"], v["n"], v["players"]))
        for v in r.rows(f"""SELECT ifNull(screen,'unknown') AS screen,
                   action,count() AS n,uniqExact(player) AS players FROM ({table}) WHERE
                action != ''
                   GROUP BY screen,action ORDER BY n DESC,action""")
    )
    return old.screens_answer(found, seconds, closed, actions, active)


def _purchases(r, limit):
    table = r.table(
        old.IAP_EVENT,
        {
            **{
                name: r.text(key)
                for name, key in [
                    ("state", "STATE"),
                    ("product", "PRODUCT"),
                    ("currency", "PRICE_CURRENCY"),
                    ("reason", "REASON"),
                ]
            },
            "price": r.number("PRICE"),
        },
    )
    if not r.exists(table):
        return old._absent("purchase events", "IAP_ANALYSIS")
    counts = "countIf(state='Clicked') AS clicks, countIf(state='Purchased') AS purchases"
    found = r.rows(f"""SELECT ifNull(product,'unknown') AS product, {counts},
                    countIf(state='Failed') AS failures,countIf(state='SubActivated') AS
                subscriptions,
                    uniqExactIf(player,state='Clicked') AS clicking,uniqExactIf(player,
                state='Purchased') AS buyers
                    FROM ({table}) GROUP BY product
                    ORDER BY clicks+purchases+failures+subscriptions DESC,product LIMIT {limit}""")
    money, totals = defaultdict(dict), defaultdict(float)
    for v in r.rows(f"""SELECT ifNull(product,'unknown') AS product,ifNull(currency,
                'unspecified') AS currency,
                            ifNull(sum(price),0) AS amount FROM ({table}) WHERE state='Purchased'
                            GROUP BY product,currency"""):
        money[v["product"]][v["currency"]] = old._money(v["amount"])
        totals[v["currency"]] += v["amount"]
    reasons = old._by(
        (v["product"], (v["reason"], v["n"]))
        for v in r.rows(f"""SELECT ifNull(product,'unknown') AS product,
                    ifNull(reason,'unspecified') AS reason,count() AS n FROM ({table}) WHERE
                state='Failed'
                    GROUP BY product,reason ORDER BY n DESC,reason""")
    )
    total = r.rows(f"SELECT {counts} FROM ({table})")[0]
    return old.purchases_answer(
        found, money, totals, reasons, (total["clicks"], total["purchases"])
    )


def store(clickhouse, storage, game_id, start, end, filters, limit=15):
    limit = old._limit(limit)
    r = _Read(clickhouse, storage, game_id, start, end, filters)
    active = r.rows(
        f"SELECT uniqExact(events.player) AS n FROM {r.scope.from_sql} WHERE {r.scope.where}"
    )[0]["n"]
    return old.store_answer(_screens(r, limit, active), _purchases(r, limit), active)
