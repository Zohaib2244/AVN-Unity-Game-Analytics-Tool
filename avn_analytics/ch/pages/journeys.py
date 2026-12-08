"""Journeys (`insights/journeys`, journeys.journeys) and its player drill-down
(`insights/journeys/players`, journeys.journey_players) from ClickHouse.

journeys._player_flows replays every identified event of the range in Python, player by player:
from the player's first event matching the start step, the events that follow (in the start
step's session when the span is one session, without the ignored names) until the goal step
(reached), the window running out (stopped: by the first event of any kind past it), or
MAX_PLAYER_EVENTS events (continued). Here that walk is worked out per player in SQL with array
functions over the player's events in (client time, event ID) order: where the walk starts, where
each of the three endings would fall, the first of them, the events kept between and the last
event the walk looked at. Python receives those events' timestamps and session IDs, plus the
typed parameters of the visible events. journeys.flow applies the game's dictionary and composes
the story text.

There is no "too many events" refusal (DIFFERENCES.md, "No size refusal (Journeys)").

Read with FINAL: a duplicate event would be walked twice.
"""

import json
from functools import lru_cache

from ... import journeys, stories
from ..filters import IDENTIFIED, Binder, Scope, step_sql
from . import exact, rows
from .funnel import sqlite_seconds


def _flows_sql(b, scope, origin, goal, window, one_session, ignore):
    """SQL: one row per player who matched the start step: status, last (the event ID of the last
    event the walk looked at) and picked (the IDs of the events kept between the two steps)."""
    seconds = sqlite_seconds("events.client_time") if window else "toFloat64(0)"
    ignored = f"events.name IN {b.texts(sorted(ignore))}" if ignore else "0"
    moves = f"""arraySort(x -> (x.1, x.2), groupArray((events.client_time, events.event_id,
                {seconds}, events.session_id, toUInt8({step_sql(b, origin)}),
                toUInt8({step_sql(b, goal)}), toUInt8({ignored}))))"""
    late = f"(j > i0 AND x.3 - moves[i0].3 > {b.number(window)})" if window else "0"
    same = "x.4 = moves[i0].4" if one_session else "1"
    return f"""
        SELECT player, moves[i0].2 AS origin_id,
               multiIf(ending = 0 OR ending = late, 'stopped', ending = goal, 'reached',
                       'continued') AS status,
               multiIf(ending = 0, length(moves), status = 'continued', ending, ending - 1)
                   AS upper,
               multiIf(ending = 0, length(moves), ending = late, ending - 1, ending) AS looked,
               arrayLastIndex((k, j) -> k AND j <= looked, kept, arrayEnumerate(moves))
                   AS last_index,
               if(last_index > 0, moves[last_index].2, origin_id) AS last,
               arrayFilter((x, a, j) -> a AND j <= upper, moves, added, arrayEnumerate(moves))
                   AS picked_moves,
               arrayMap(x -> x.2, picked_moves) AS picked
        FROM (
            SELECT player, moves, i0, kept, added, late, goal, cap,
                   arrayFilter(v -> v > 0, [late, goal, cap]) AS endings,
                   if(empty(endings), 0, arrayMin(endings)) AS ending
            FROM (
                SELECT player, moves, i0, kept, added,
                       arrayFirstIndex((x, j) -> {late}, moves, arrayEnumerate(moves)) AS late,
                       arrayFirstIndex((x, k) -> k AND x.6, moves, kept) AS goal,
                       arrayFirstIndex((a, n) -> a AND n = {journeys.MAX_PLAYER_EVENTS}, added,
                                       arrayCumSum(added)) AS cap
                FROM (
                    SELECT player, moves, i0, kept,
                           arrayMap((x, k) -> toUInt8(k AND NOT x.6), moves, kept) AS added
                    FROM (
                        SELECT player, moves, i0,
                               arrayMap((x, j) -> toUInt8(j > i0 AND {same} AND NOT x.7), moves,
                                        arrayEnumerate(moves)) AS kept
                        FROM (
                            SELECT events.player AS player, {moves} AS moves,
                                   arrayFirstIndex(x -> x.5 = 1, moves) AS i0
                            FROM {scope.from_sql}
                            WHERE {scope.where} AND {IDENTIFIED}
                            GROUP BY player)
                        WHERE i0 > 0))))"""


def player_flows(clickhouse, storage, game_id, start, end, query):
    """journeys._player_flows from ClickHouse: (flows in player order, origin step, goal step)."""
    origin, goal, window, one_session, ignore = journeys.route(query)
    labeler = stories.Labeler(journeys._definitions(storage, game_id))
    b = Binder()
    scope = Scope(b, game_id, start, end, query.get("filters"))
    flows = _flows_sql(b, scope, origin, goal, window, one_session, ignore)
    hidden = stories.BOUNDARY_EVENTS | {
        name for name in labeler.definitions if labeler.hidden(name)
    }
    visible = f"added AND e.name NOT IN {b.texts(sorted(hidden))}"
    found = rows(
        exact(clickhouse),
        f"""SELECT f.player AS player, f.status AS status, e.event_id = f.last AS is_last,
                   has(f.picked, e.event_id) AS added, e.name AS name,
                   JSONExtractString(e.raw, 'client_ts') AS at,
                   if(added, JSONExtractRaw(e.raw, 'session_id'), '') AS session_id,
                   if({visible}, JSONExtractRaw(e.raw, 'app_version'), '') AS version,
                   if({visible}, JSONExtractRaw(e.raw, 'params'), '') AS params
            FROM (SELECT player, status, last, picked,
                         arrayJoin(arrayDistinct(arrayPushBack(picked, last))) AS wanted
                  FROM ({flows})) AS f
            INNER JOIN (SELECT events.event_id AS event_id, events.raw AS raw,
                               events.client_time AS client_time, events.name AS name
                        FROM {scope.from_sql}
                        WHERE {scope.where} AND {IDENTIFIED}) AS e ON e.event_id = f.wanted
            ORDER BY player, e.client_time, e.event_id""",
        b.values,
    )
    results = []
    current = None
    sent_value = lru_cache(maxsize=4096)(json.loads)

    def finish():
        if current is not None:
            results.append(
                journeys.flow(
                    labeler,
                    current["player"],
                    current["status"],
                    current["last"],
                    current["events"],
                    one_session,
                )
            )

    for row in found:
        if current is None or row["player"] != current["player"]:
            finish()
            current = {
                "player": row["player"],
                "status": row["status"],
                "last": None,
                "events": [],
            }
        if row["is_last"]:
            current["last"] = row["at"]
        if row["added"]:
            current["events"].append(
                {
                    "name": row["name"],
                    "client_ts": row["at"],
                    "session_id": sent_value(row["session_id"]) if row["session_id"] else None,
                    "params": (json.loads(row["params"]) or {}) if row["params"] else {},
                    "app_version": sent_value(row["version"]) if row["version"] else None,
                }
            )
    finish()
    return results, origin, goal


def _cached(clickhouse, storage, game_id, start, end, query):
    # The target picks from the same flows the journeys overview groups.
    flow_query = {key: value for key, value in query.items() if key != "target"}
    return player_flows(clickhouse, storage, game_id, start, end, flow_query)


def journeys_page(clickhouse, storage, game_id, start, end, query):
    storage.get_game(game_id)
    return journeys.journeys_answer(*_cached(clickhouse, storage, game_id, start, end, query))


def journey_players(clickhouse, storage, game_id, start, end, query):
    storage.get_game(game_id)
    flows, _, _ = _cached(clickhouse, storage, game_id, start, end, query)
    return journeys.players_answer(flows, query["target"])
