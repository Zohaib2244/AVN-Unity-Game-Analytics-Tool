"""Behaviour sequences, dominant parameters and segment comparisons computed in SQL."""

from datetime import datetime, timedelta

from ... import insights
from ... import nutbot_tools as old
from ...nutbot_analysis import SDK_NOISE
from ...nutbot_base import ToolError
from ..filters import IDENTIFIED, SESSION, Binder, Scope
from . import exact, rows


def behaviour(clickhouse, storage, game_id, start, end, filters, limit=8):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    table = f"{scope.from_sql} WHERE {scope.where}"
    players = rows(
        clickhouse, f"SELECT uniqExactIf(events.player,{IDENTIFIED}) AS n FROM {table}", b.values
    )[0]["n"]
    if not players:
        raise ToolError("No identified players in this range.")
    usage = rows(
        clickhouse,
        f"""SELECT events.name AS name,count() AS times,
                              uniqExact(events.player) AS players FROM {table} AND {IDENTIFIED}
                              GROUP BY name ORDER BY name""",
        b.values,
    )
    sequences = {}
    stream = f"""SELECT events.player AS player,
                        arrayMap(x->x.3,arraySort(groupArray((events.client_time,
                events.event_id,events.name)))) AS names,
                        arrayCompact(names) AS steps
                 FROM {table} AND {IDENTIFIED} AND events.name NOT IN {b.texts(SDK_NOISE)}
                 GROUP BY player"""
    for key, length in [("common_pairs", 2), ("common_triples", 3)]:
        query = f"""SELECT sequence,uniqExact(player) AS players FROM (
                    SELECT player,arrayJoin(arrayMap(i->arrayStringConcat(arraySlice(steps,i,
                {length}),' → '),
                        range(1,toUInt64(greatest(1,length(steps)-{length - 2}))))) AS sequence
                    FROM ({stream})) GROUP BY sequence ORDER BY players DESC,sequence LIMIT
                {limit}"""
        sequences[key] = rows(clickhouse, query, b.values)
    sequences["loops"] = rows(
        clickhouse,
        f"""SELECT run[1] AS event,count() AS runs_of_three_or_more,
                    uniqExact(player) AS players FROM (SELECT player,
                        arrayJoin(arrayFilter(x->length(x)>=3,
                            arraySplit((x,i)->i>1 AND x!=names[i-1],names,
                arrayEnumerate(names)))) AS run
                    FROM ({stream})) GROUP BY event ORDER BY runs_of_three_or_more DESC,event
                LIMIT {limit}""",
        b.values,
    )
    end_time = datetime.fromisoformat(end.replace("Z", "+00:00"))
    recent, earlier = end_time - timedelta(days=7), end_time - timedelta(days=14)
    weekly = rows(
        clickhouse,
        f"""SELECT events.name AS name,countIf(events.client_time>={b.time(recent)}) AS recent,
                    countIf(events.client_time<{b.time(recent)}) AS before
                    FROM {table} AND events.client_time>={b.time(earlier)}
                    GROUP BY name ORDER BY name""",
        b.values,
    )
    dominant = rows(
        clickhouse,
        f"""SELECT name,key,tupleElement(max(tuple(times,value)),2) AS value,
                    round(100*max(times)/sum(times),1) AS share_percent,sum(times) AS of_times
                FROM (SELECT events.name AS name,p.1 AS key,p.2 AS value,count() AS times
                      FROM {scope.from_sql} ARRAY JOIN arrayZip(mapKeys(events.params),
                mapValues(events.params)) AS p
                      WHERE {scope.where} AND events.name NOT IN {b.texts(SDK_NOISE)}
                        AND p.1 NOT IN {b.texts(insights.HIDDEN_PARAMS)}
                      GROUP BY name,key,value)
                GROUP BY name,key HAVING of_times>=20 AND count()>=2 AND max(times)/sum(times)>=0.7
                ORDER BY share_percent DESC,of_times DESC,name,key LIMIT {limit}""",
        b.values,
    )
    dominant = [
        {
            "event": v["name"],
            "param": v["key"],
            "value": v["value"][:60],
            "share_percent": v["share_percent"],
            "of_times": v["of_times"],
        }
        for v in dominant
    ]
    return old.behaviour_answer(usage, players, sequences, weekly, limit, dominant)


def compare_segments(clickhouse, storage, game_id, start, end, filters, dimension, limit, chosen):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    value = scope.dimension(dimension)
    table = f"{scope.from_sql} WHERE {scope.where} AND {IDENTIFIED}"
    totals = rows(
        clickhouse,
        f"""SELECT {value} AS value,uniqExact(events.player) AS players,
                    uniqExact({SESSION}) AS sessions,count() AS events FROM {table}
                    GROUP BY value ORDER BY players DESC,value DESC""",
        b.values,
    )
    picked = [v for v in totals if not chosen or v["value"] in chosen][:limit]
    if not picked:
        raise ToolError("No identified players in this range for those values.")
    reach = rows(
        clickhouse,
        f"""SELECT {value} AS value,events.name AS name,uniqExact(events.player) AS players
                FROM {table} AND {value} IN {b.texts([v["value"] for v in picked])}
                GROUP BY value,name ORDER BY value,name""",
        b.values,
    )
    return {
        "dimension": dimension,
        "segments": [old._segment(v, game_id, storage) for v in picked],
        "not_shown": max(0, len(totals) - len(picked)),
        "events_that_differ_most": old._reach_gaps(picked, reach),
    }
