"""Retention (`insights/retention`, insights.retention) from ClickHouse.

Each identified player's qualifying session starts of all time (session_start, or an event the
dictionary maps to it, under the dashboard filters) give their first start and the set of the
viewer's days they started a session on. The players whose first start falls in the range are
counted per first day, with how many of them started again exactly D1/D3/D7/D14/D30 later, in
one grouped query; insights.retention_answer words the page from those few rows.

Read without FINAL: distinct players and days can't be changed by a duplicate event. The
anonymous events of the range are a count, read with FINAL.
"""

from ... import insights
from ..filters import IDENTIFIED, Binder, Scope, canonical_sql, local_day
from . import exact, rows


def retention(clickhouse, storage, game_id, start, end, filters, timezone_offset_minutes=0):
    storage.get_game(game_id)
    definitions = storage.get_dictionary(game_id)
    mapped = insights.retention_names(definitions)
    b = Binder()
    scope = Scope(b, game_id, None, None, filters)
    names = b.texts(sorted({"session_start", *mapped}))
    qualifies = "events.name = 'session_start'"
    if mapped:
        action = canonical_sql(b, {name: definitions[name] for name in mapped}, {"session_start"})
        qualifies = f"({qualifies} OR {action} = 'session_start')"
    day = local_day(b, timezone_offset_minutes)
    returned = ", ".join(
        f"countIf(has(days, addDays(first_day, {int(after)})))" for after in insights.RETENTION_DAYS
    )
    first, last = b.time(start), b.time(end)
    cohorts = {
        row["first_day"]: {
            "players": row["players"],
            "returned": dict(zip(insights.RETENTION_DAYS, row["returned"], strict=True)),
        }
        for row in rows(
            clickhouse,
            f"""SELECT first_day, count() AS players, [{returned}] AS returned
                FROM (SELECT events.player AS pid, min(events.client_time) AS first_at,
                             argMin({day}, events.client_time) AS first_day,
                             groupUniqArray({day}) AS days
                      FROM {scope.from_sql}
                      WHERE {scope.where} AND {IDENTIFIED} AND events.name IN {names}
                            AND {qualifies}
                      GROUP BY pid)
                WHERE first_at >= {first} AND first_at < {last}
                GROUP BY first_day ORDER BY first_day""",
            b.values,
        )
    }
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    (anonymous,) = (
        exact(clickhouse)
        .read(
            f"SELECT count() FROM {scope.from_sql} WHERE {scope.where} AND NOT {IDENTIFIED}",
            b.values,
        )
        .result_rows[0]
    )
    return insights.retention_answer(
        storage, game_id, cohorts, anonymous, mapped, timezone_offset_minutes
    )
