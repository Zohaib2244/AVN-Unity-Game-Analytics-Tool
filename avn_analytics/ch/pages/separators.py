"""Who stays (`insights/separators`, separators.analyse) from ClickHouse; also the first-day facts
of Churn risk (churn_risk._missing_early).

The cohort is the players whose first open under the filters is in the range (the Acquisition
cohort, `first_open_cohort_sql`), each with the outcome (came back on day N, or paid in their first
7 days), whether their day is over, two sessions in their first days, and who they are (country,
platform and version of that first open, their latest device snapshot and session device model,
their first install source). separators.analyse turns per-player sets into per-fact counts in
Python; here the counts are made in SQL: per kind of event (the MAX_KEYS most common among the
counted players) how many sent it and how many of those met the outcome, the same for sending it
at least the usual number of times (the median, at least 2), for two sessions and for each value
of each category. Python receives those rows only, and separators.ranked / answer word the page.

Two facts that hold exactly the same players (or exactly the other players) are reported once.
Here a set of players is told apart by its size and the XOR of its players' 64-bit hashes instead
of the set itself: two different sets could share both only by a hash collision.

Read with FINAL: how many times a player sent an event is a count, which a duplicate changes.
"""

from ... import separators
from ...stories import Labeler
from ..filters import IDENTIFIED, SESSION, Binder, Scope, has, micros, param, timestamp_text
from ..players import KEY, first_open_cohort_sql
from . import exact, rows
from .performance import latest_devices, latest_models

# Later than any time the events can hold (DateTime64(6) ends in 2299): nothing is cut.
NEVER = "toDateTime64('2299-12-31 00:00:00', 6, 'UTC')"
CATEGORY_COLUMNS = {
    "country": "c.country",
    "platform": "c.platform",
    "app_version": "c.app_version",
    "tier": "d.tier",
    "ram_band": "d.ram_band",
    "model": "m.model",
    "os_version": "m.os_version",
    "media_source": "i.media_source",
}


def _key(b):
    """SQL: separators' event key, the name and the STATE when one was sent."""
    state = f"if({has(b, 'STATE')}, {param(b, 'STATE')}, '')"
    return f"concat(events.name, if({state} = '', '', concat(' ', {state})))"


def _players(b, game_id, start, end, filters, outcome, day, window_days):
    """SQL WITH clause: `flags` has one row per cohort player (pid, h: their hash, eligible, met,
    two: two sessions in their first days, and each category), `early` one row per cohort player
    and kind of event of their first days (pid, key, n)."""
    game = b.game(game_id)
    over = max(day, window_days - 1)
    # Even the latest cohort can have met the outcome only by this point. Keep earlier events
    # for the first-day comparison, which includes play recorded before first_open.
    last_event = timestamp_text(micros(end) + (over + 1) * 86_400_000_000)
    history = Scope(b, game_id, end=last_event)
    purchased = (
        f"(events.name = {b.text(separators.IAP_EVENT)} AND {param(b, 'STATE')} = 'Purchased')"
    )
    if outcome == "pays":
        met = (
            f"{purchased} AND toDate(events.client_time) <= addDays(c.cday, {separators.PAY_DAYS})"
        )
        cut = f"""
            SELECT events.player AS buyer, min(events.client_time) AS bought
            FROM events
            WHERE {history.where} AND {purchased} AND events.player IN cohort_ids
            GROUP BY buyer"""
    else:
        met = f"toDate(events.client_time) = addDays(c.cday, {int(day)})"
        cut = f"SELECT '' AS buyer, {NEVER} AS bought LIMIT 0"
    early = (
        f"toDate(events.client_time) < addDays(c.cday, {int(window_days)})"
        " AND events.client_time < c.cut"
    )
    install = f"events.name = {b.text(separators.ATTRIBUTION)} AND {param(b, 'STATE')} = 'Install'"
    media = f"if({has(b, 'MEDIA_SOURCE')}, {param(b, 'MEDIA_SOURCE')}, NULL)"
    categories = ", ".join(
        f"CAST({column} AS Nullable(String)) AS {name}" for name, column in CATEGORY_COLUMNS.items()
    )
    return f"""
        WITH cohort AS (
                SELECT pid, cday, country, platform, app_version
                FROM ({first_open_cohort_sql(b, game_id, start, end, filters)})
                ORDER BY pid LIMIT {separators.MAX_PLAYERS}),
             cohort_ids AS (SELECT pid FROM cohort),
             cut_cohort AS (
                SELECT cohort.pid AS pid, cohort.cday AS cday,
                       if(bought_at.buyer != '', bought_at.bought, {NEVER}) AS cut
                FROM cohort LEFT JOIN ({cut}) AS bought_at ON bought_at.buyer = cohort.pid),
             per AS (
                SELECT events.player AS pid, max({met}) AS met,
                       uniqExactIf({SESSION}, {early} AND isNotNull({SESSION})) >= 2 AS two
                FROM events INNER JOIN cut_cohort AS c ON c.pid = events.player
                WHERE {history.where}
                GROUP BY pid),
             early AS (
                SELECT events.player AS pid, {_key(b)} AS key, count() AS n
                FROM events INNER JOIN cut_cohort AS c ON c.pid = events.player
                WHERE {history.where} AND {early}
                      AND events.name NOT IN {b.texts(separators.skipped_names(outcome))}
                GROUP BY pid, key),
             flags AS (
                SELECT c.pid AS pid, cityHash64(c.pid) AS h,
                       addDays(c.cday, {int(over)}) < (
                           SELECT max(toDate(events.client_time)) FROM events
                           WHERE events.game_id = {game}) AS eligible,
                       p.met AS met, p.two AS two,
                       c.country AS country, c.platform AS platform, c.app_version AS app_version
                FROM cohort AS c LEFT JOIN per AS p ON p.pid = c.pid),
             categorized AS (
                SELECT c.pid AS pid, c.h AS h, c.eligible AS eligible, c.met AS met, {categories}
                FROM flags AS c
                LEFT JOIN ({latest_devices(b, game_id, "cohort_ids")}) AS d ON d.pid = c.pid
                LEFT JOIN ({latest_models(b, game_id, "cohort_ids")}) AS m ON m.pid = c.pid
                LEFT JOIN (SELECT events.player AS pid, argMin(tuple({media}), {KEY}).1
                                  AS media_source
                           FROM events
                           WHERE events.game_id = {game} AND {install} AND {IDENTIFIED}
                                 AND events.player IN cohort_ids
                           GROUP BY pid) AS i ON i.pid = c.pid)"""


def analyse(clickhouse, storage, game_id, start, end, filters, outcome="day_7", window_days=1):
    label, day, window_days = separators.checked(outcome, window_days)
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    if outcome == "pays":
        b = Binder()
        (sends,) = clickhouse.read(
            f"""SELECT count() > 0 FROM (SELECT 1 FROM events
                WHERE events.game_id = {b.game(game_id)}
                      AND events.name = {b.text(separators.IAP_EVENT)}
                      AND {param(b, "STATE")} = 'Purchased' LIMIT 1)""",
            b.values,
        ).result_rows[0]
        if not sends:
            return dict(separators.NO_PURCHASES)

    b = Binder()
    players = _players(b, game_id, start, end, filters, outcome, day, window_days)
    (totals,) = rows(
        clickhouse,
        f"""{players}
            SELECT count() AS cohort, countIf(eligible) AS counted,
                   countIf(eligible AND met) AS reached, groupBitXorIf(h, eligible) AS everyone,
                   countIf(eligible AND two) AS two_players,
                   countIf(eligible AND two AND met) AS two_reached,
                   groupBitXorIf(h, eligible AND two) AS two_signature
            FROM flags""",
        b.values,
    )
    if not totals["cohort"]:
        return dict(separators.NO_COHORT)
    eligible, met = totals["counted"], totals["reached"]
    refused = separators.too_few(eligible, met, label)
    if refused:
        return refused

    def counted(feature, players, reached, signature):
        return {**feature, "count": players, "reached": reached, "signature": (players, signature)}

    labeler = Labeler(storage.get_dictionary(game_id))
    features = []
    for row in rows(
        clickhouse,
        f"""{players}
            SELECT key, players, reached, signature, usual,
                   length(repeat) AS repeat_players, arrayCount(x -> x.2, repeat) AS repeat_reached,
                   arrayReduce('groupBitXor', arrayMap(x -> x.3, repeat)) AS repeat_signature
            FROM (SELECT key, players, reached, signature, usual,
                         arrayFilter(x -> x.1 >= usual, each) AS repeat
                  FROM (SELECT key, players, reached, signature, each,
                               greatest(2, arraySort(arrayMap(x -> x.1, each))
                                               [intDiv(players, 2) + 1]) AS usual
                        FROM (SELECT e.key AS key, count() AS players,
                                     countIf(f.met) AS reached, groupBitXor(f.h) AS signature,
                                     groupArray((e.n, f.met, f.h)) AS each
                              FROM early AS e INNER JOIN flags AS f ON f.pid = e.pid
                              WHERE f.eligible
                              GROUP BY key
                              ORDER BY players DESC, key
                              LIMIT {separators.MAX_KEYS})))
            ORDER BY players DESC, key""",
        b.values,
    ):
        feature = separators.event_feature(labeler, row["key"], window_days)
        features.append(counted(feature, row["players"], row["reached"], row["signature"]))
        if row["repeat_players"] and row["repeat_players"] != row["players"]:
            feature = separators.event_feature(labeler, row["key"], window_days, row["usual"])
            features.append(
                counted(
                    feature,
                    row["repeat_players"],
                    row["repeat_reached"],
                    row["repeat_signature"],
                )
            )
    features.append(
        counted(
            separators.sessions_feature(window_days),
            totals["two_players"],
            totals["two_reached"],
            totals["two_signature"],
        )
    )
    pairs = ", ".join(f"('{name}', {name})" for name in CATEGORY_COLUMNS)
    found = rows(
        clickhouse,
        f"""{players}
            SELECT pair.1 AS category, assumeNotNull(pair.2) AS value, count() AS players,
                   countIf(met) AS reached, groupBitXor(h) AS signature
            FROM categorized ARRAY JOIN [{pairs}] AS pair
            WHERE eligible AND isNotNull(pair.2) AND pair.2 NOT IN ('', 'unknown')
            GROUP BY category, value
            ORDER BY category, value""",
        b.values,
    )
    for name in separators.CATEGORIES:
        for row in found:
            if row["category"] == name:
                feature = separators.category_feature(name, row["value"])
                features.append(counted(feature, row["players"], row["reached"], row["signature"]))
    everyone = totals["everyone"]
    ranked = separators.ranked(
        features,
        met,
        eligible,
        lambda feature: feature["signature"],
        lambda signature: (eligible - signature[0], everyone ^ signature[1]),
    )
    return separators.answer(ranked, outcome, window_days, eligible, met, len(features))
