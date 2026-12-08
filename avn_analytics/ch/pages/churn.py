"""Churn risk (`insights/churn-risk` and its CSV export, churn_risk.at_risk) from ClickHouse.

Every identified player's UTC days with a session start (test environments left out, all
history) are classified in SQL by churn_risk.classify's rules: the median gap between two days
played, the days away as of the last day the game sent data, and from those steady, slipping,
gone or long gone. Python receives the totals per state and only the players listed (at most
churn_risk.MAX_LISTED, or MAX_EXPORT for the CSV), and churn_risk.answer words the page.

The first-day behaviour notes (churn_risk._missing_early) read the listed players' first days
here, and which behaviour matters comes from the Who stays analysis read here too
(ch/pages/separators.py).

Read without FINAL: distinct days and the last day can't be changed by a duplicate event.
"""

from datetime import date, timedelta
from functools import partial

from ... import churn_risk
from ..filters import Binder, Scope, has, param, python_round
from . import rows
from . import separators as ch_separators

_EPOCH = date(1970, 1, 1)
STATE = f"""multiIf(
    played < {churn_risk.MIN_ACTIVE_DAYS}, 'too_new',
    away > {churn_risk.MAX_AWAY}, 'long_gone',
    ratio_raw >= {churn_risk.GONE_RATIO!r} AND away >= {churn_risk.GONE_MIN_AWAY}, 'gone',
    ratio_raw >= {churn_risk.SLIPPING_RATIO!r} AND away >= {churn_risk.SLIPPING_MIN_AWAY},
        'slipping',
    'steady')"""


def _day(column="events.client_time"):
    """A time's UTC day as days since 1970-01-01 (Date32 covers every stored year)."""
    return f"toInt32(toDate32({column}))"


def _players(b, game_id):
    """SQL: one row per identified player with a session start: pid, played (days), usual_gap,
    away, ratio (rounded as the page shows it), last (day number) and state. Players with
    no session starts still contribute to the game's selected and unfiltered last days."""
    scope = Scope(b, game_id, None, None, churn_risk.EXCLUDED)
    gaps = "arraySort(arrayPopFront(arrayDifference(days)))"
    middle = "intDiv(length(gaps), 2)"
    median = (
        f"if(length(gaps) % 2 = 1, toFloat64(gaps[{middle} + 1]),"
        f" (gaps[{middle}] + gaps[{middle} + 1]) / 2)"
    )
    return f"""
        SELECT pid, played, usual_gap, away, ratio_raw,
               {python_round("ratio_raw", 2)} AS ratio, last, as_of, last_any, {STATE} AS state
        FROM (
            SELECT pid, length(days) AS played, {gaps} AS gaps,
                   if(played < {churn_risk.MIN_ACTIVE_DAYS}, 1., greatest(1., {median}))
                       AS usual_gap,
                   days[played] AS last, as_of, last_any,
                   greatest(0, ifNull(as_of, last) - last) AS away,
                   away / usual_gap AS ratio_raw
            FROM (
                SELECT pid, days, max(latest) OVER () AS as_of,
                       max(latest_any) OVER () AS last_any
                FROM (
                    SELECT player AS pid,
                           arraySort(groupUniqArrayIf(day, selected AND player != ''
                               AND name = {b.text(churn_risk.SESSION_EVENT)})) AS days,
                           maxOrNullIf(day, selected) AS latest,
                           max(day) AS latest_any
                    FROM (
                        SELECT events.player AS player, events.name AS name,
                               {_day()} AS day, {scope.where} AS selected
                        FROM {scope.from_sql} WHERE events.game_id = {b.game(game_id)}
                    ) AS events
                    GROUP BY pid
                )
            )
        )"""


def at_risk(clickhouse, storage, game_id, which="any", limit=100, everything=False):
    if which not in churn_risk.CHOICES:
        raise ValueError(f"state is one of: {', '.join(churn_risk.CHOICES)}.")
    storage.get_game(game_id)
    b = Binder()
    wanted = churn_risk.STATES if which == "any" else (which,)
    totals = dict.fromkeys(("players", "too_new", "steady", "slipping", "gone", "long_gone"), 0)
    cap = b.integer(churn_risk.listing_limit(limit, everything))
    wanted_sql = b.texts(wanted)
    last, last_any, counted, state_counts, highest = clickhouse.read(
        f"""SELECT max(as_of), maxOrNull(last_any), countIf(played > 0),
                   sumMapIf([state], [toUInt64(1)], played > 0),
                   groupArraySortedIf({cap})(
                       (state != 'slipping', -toInt64(played), -ratio, pid,
                        state, played, usual_gap, away, ratio, last),
                       played > 0 AND state IN {wanted_sql})
            FROM ({_players(b, game_id)})""",
        b.values,
        spill_sort=True,
    ).result_rows[0]
    as_of = None if last is None else (_EPOCH + timedelta(days=last)).isoformat()
    totals.update(zip(*state_counts, strict=True))
    totals["players"] = counted
    shown = [
        {
            "player": pid,
            "state": state,
            "days_played": played,
            "usual_gap": usual_gap,
            "days_away": away,
            "ratio": ratio,
            "last_day": (_EPOCH + timedelta(days=activity_day)).isoformat(),
        }
        for _, _, _, pid, state, played, usual_gap, away, ratio, activity_day in highest
    ]

    def listing(cap):
        return shown[:cap], sum(totals[state] for state in wanted)

    def early(shown):
        return churn_risk._missing_early(
            storage,
            game_id,
            shown,
            last_day=lambda: (
                (_EPOCH + timedelta(days=last_any)).isoformat() if last_any is not None else None
            ),
            first_day_keys=lambda ids, keys: _first_day_keys(clickhouse, game_id, ids, keys),
            analyse=partial(ch_separators.analyse, clickhouse),
        )

    return churn_risk.answer(as_of, totals, listing, which, limit, everything, early)


def members(clickhouse, storage, game_id, which="any"):
    """churn_risk.members: the ids of the players at risk, in player order."""
    if which not in churn_risk.CHOICES:
        raise ValueError(f"State is one of: {', '.join(churn_risk.CHOICES)}.")
    b = Binder()
    wanted = churn_risk.STATES if which == "any" else (which,)
    return [
        row[0]
        for row in clickhouse.read(
            f"SELECT pid FROM ({_players(b, game_id)}) WHERE state IN {b.texts(wanted)}"
            " ORDER BY pid",
            b.values,
            spill_sort=True,
        ).result_rows
    ]


def _last_day(clickhouse, game_id):
    """The UTC day of the latest client time of any event (churn_risk._last_day)."""
    b = Binder()
    (last,) = clickhouse.read(
        f"SELECT maxOrNull({_day()}) FROM events WHERE events.game_id = {b.game(game_id)}",
        b.values,
    ).result_rows[0]
    return None if last is None else (_EPOCH + timedelta(days=last)).isoformat()


def _first_day_keys(clickhouse, game_id, ids, keys):
    """churn_risk._first_day_keys: {(player, key)} for the keys each listed player sent on the
    UTC day of their first event."""
    b = Binder()
    game, players = b.game(game_id), b.texts(ids)
    state = f"if({has(b, 'STATE')}, {param(b, 'STATE')}, '')"
    key = f"concat(events.name, if({state} = '', '', concat(' ', {state})))"
    return {
        (row["pid"], row["key"])
        for row in rows(
            clickhouse,
            f"""SELECT pid, fact.1 AS key
                FROM (
                    SELECT events.player AS pid, min({_day()}) AS first_day,
                           minMapIf([{key}], [{_day()}], {key} IN {b.texts(keys)}) AS kinds
                    FROM events
                    WHERE events.game_id = {game} AND events.player IN {players}
                    GROUP BY pid
                )
                ARRAY JOIN arrayZip(kinds.1, kinds.2) AS fact
                WHERE fact.2 = first_day""",
            b.values,
        )
    }
