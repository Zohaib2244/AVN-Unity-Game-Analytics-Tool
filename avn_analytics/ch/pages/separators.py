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

from ... import separators, stability
from ...stories import Labeler
from ..filters import SESSION, Binder, has, param, real
from ..players import KEY, first_open_cohort_sql
from . import exact, rows
from .performance import _ram_band, _text


def _key(b):
    """SQL: separators' event key, the name and the STATE when one was sent."""
    state = f"if({has(b, 'STATE')}, {param(b, 'STATE')}, '')"
    return f"concat(events.name, if({state} = '', '', concat(' ', {state})))"


def _players(b, game_id, start, end, filters, outcome, day, window_days, last_day):
    """One scan of each cohort player's history. Only events in the comparison window
    accumulate an array. Outcome and device/attribution facts are scalar aggregates."""
    cday = "c.cday"
    when = "events.client_time"
    event_day = f"toDate({when})"
    state = param(b, "STATE")
    early = f"{event_day} < addDays({cday}, {window_days})"
    purchased = f"events.name = {b.text(separators.IAP_EVENT)} AND {state} = 'Purchased'"
    if outcome == "pays":
        purchase = f"minOrNullIf({when}, {purchased})"
        met = f"ifNull(toDate(bought) <= addDays(cday, {separators.PAY_DAYS}), 0)"
        before_buy = "arrayFilter(x -> isNull(bought) OR x.1 < bought, compared)"
    else:
        purchase = "NULL"
        met = "returned"
        before_buy = "compared"
    snapshot = (
        f"events.name = {b.text(stability.DEVICE_EVENT)}"
        f" AND if({has(b, 'STATE')}, {state}, 'Snapshot') = 'Snapshot'"
    )
    model = f"events.name = {b.text(stability.SESSION_EVENT)} AND {has(b, 'device_model')}"
    install = f"events.name = {b.text(separators.ATTRIBUTION)} AND {state} = 'Install'"
    skipped = b.texts(separators.skipped_names(outcome))
    cohort = first_open_cohort_sql(b, game_id, start, end, filters)
    latest = b(str(last_day), "Date")
    return f"""
        SELECT pid, cityHash64(pid) AS h, addDays(cday, {max(day, window_days - 1)}) < {latest}
                   AS eligible,
               {met} AS met,
               length(arrayDistinct(arrayMap(x -> x.3, arrayFilter(x -> x.3 != '', early)))) >= 2
                   AS two,
               country, platform, app_version, device.1 AS tier,
               {_ram_band("device.2")} AS ram_band, mobile.1 AS model, mobile.2 AS os_version,
               media.1 AS media_source,
               arrayReduce('sumMap', [keys], [arrayMap(x -> toUInt64(1), keys)]) AS counts
        FROM (
            SELECT *, {before_buy} AS early,
                   arrayMap(x -> x.2, arrayFilter(x -> x.4, early)) AS keys
            FROM (
                SELECT c.pid AS pid, {cday} AS cday, c.country AS country, c.platform AS platform,
                       c.app_version AS app_version,
                       max({event_day} = addDays({cday}, {day})) AS returned,
                       {purchase} AS bought,
                       groupArrayIf(({when}, {_key(b)}, ifNull({SESSION}, ''),
                                     events.name NOT IN {skipped}), {early}) AS compared,
                       argMaxIf((CAST(lower({_text(b, "TIER")}) AS Nullable(String)),
                                 {real(b, "RAM_MB")}), {KEY}, {snapshot}) AS device,
                       argMaxIf((CAST({param(b, "device_model")} AS Nullable(String)),
                                 {_text(b, "os_version")}), {KEY}, {model}) AS mobile,
                       argMinIf(tuple({_text(b, "MEDIA_SOURCE")}), {KEY}, {install}) AS media
                FROM events
                INNER JOIN ({cohort} ORDER BY pid LIMIT {separators.MAX_PLAYERS}) AS c
                    ON c.pid = events.player
                WHERE events.game_id = {b.game(game_id)}
                GROUP BY c.pid, c.cday, c.country, c.platform, c.app_version
            )
        )
    """


def _facts_sql(players):
    categories = ", ".join(
        f"('{category}', ifNull(toString({category}), ''), toUInt64(1))"
        for category in separators.CATEGORIES
    )
    return f"""
        SELECT kind, key, players, eligible_players, reached, signature, usual,
               length(repeat) AS repeat_players, arrayCount(x -> x.2, repeat) AS repeat_reached,
               arrayReduce('groupBitXor', arrayMap(x -> x.3, repeat)) AS repeat_signature
        FROM (
            SELECT *, greatest(2, arraySort(arrayMap(x -> x.1, each))
                                  [intDiv(players, 2) + 1]) AS usual,
                   arrayFilter(x -> x.1 >= usual, each) AS repeat
            FROM (
                SELECT fact.1 AS kind, fact.2 AS key, count() AS players,
                       countIf(eligible) AS eligible_players, countIf(eligible AND met) AS reached,
                       groupBitXorIf(h, eligible) AS signature,
                       groupArrayIf((fact.3, met, h), kind = 'event') AS each
                FROM ({players})
                ARRAY JOIN arrayConcat(
                    [('_total', '', toUInt64(1))],
                    if(eligible, arrayConcat(
                        if(two, [('_sessions', '', toUInt64(1))], []),
                        arrayFilter(x -> x.2 NOT IN ('', 'unknown'), [{categories}]),
                        arrayMap((key, n) -> ('event', key, n), counts.1, counts.2)), [])
                ) AS fact
                GROUP BY kind, key
                QUALIFY kind != 'event' OR
                    row_number() OVER (PARTITION BY kind ORDER BY players DESC, key)
                        <= {separators.MAX_KEYS}
            )
        )
        ORDER BY players DESC, key
    """


def analyse(clickhouse, storage, game_id, start, end, filters, outcome="day_7", window_days=1):
    label, day, window_days = separators.checked(outcome, window_days)
    storage.get_game(game_id)
    b = Binder()
    game = b.game(game_id)
    if outcome == "pays":
        (sends,) = clickhouse.read(
            f"""SELECT count() > 0 FROM (SELECT 1 FROM events
                WHERE events.game_id = {game} AND events.name = {b.text(separators.IAP_EVENT)}
                      AND {param(b, "STATE")} = 'Purchased' LIMIT 1)""",
            b.values,
        ).result_rows[0]
        if not sends:
            return dict(separators.NO_PURCHASES)

    last = clickhouse.read(
        f"SELECT event_date FROM events WHERE game_id = {game} ORDER BY event_date DESC LIMIT 1",
        b.values,
    ).result_rows
    if not last:
        return dict(separators.NO_COHORT)
    b = Binder()
    players = _players(b, game_id, start, end, filters, outcome, day, window_days, last[0][0])
    found = rows(exact(clickhouse), _facts_sql(players), b.values, spill_sort=True)
    totals = next((row for row in found if row["kind"] == "_total"), None)
    if totals is None:
        return dict(separators.NO_COHORT)
    eligible, met = totals["eligible_players"], totals["reached"]
    if refused := separators.too_few(eligible, met, label):
        return refused

    def counted(feature, players, reached, signature):
        return {**feature, "count": players, "reached": reached, "signature": (players, signature)}

    labeler = Labeler(storage.get_dictionary(game_id))
    features = []
    for row in found:
        if row["kind"] != "event":
            continue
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
    two = next((row for row in found if row["kind"] == "_sessions"), None)
    features.append(
        counted(
            separators.sessions_feature(window_days),
            two["players"] if two else 0,
            two["reached"] if two else 0,
            two["signature"] if two else 0,
        )
    )
    for name in separators.CATEGORIES:
        for row in sorted(found, key=lambda row: row["key"]):
            if row["kind"] == name:
                feature = separators.category_feature(name, row["key"])
                features.append(counted(feature, row["players"], row["reached"], row["signature"]))
    everyone = totals["signature"]
    ranked = separators.ranked(
        features,
        met,
        eligible,
        lambda feature: feature["signature"],
        lambda signature: (eligible - signature[0], everyone ^ signature[1]),
    )
    return separators.answer(ranked, outcome, window_days, eligible, met, len(features))
