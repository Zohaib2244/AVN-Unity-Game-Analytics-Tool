"""History and player membership reads for Remote Config audiences."""

from . import filters, players
from .filters import Binder, micros

MAX_EVENT_MATCHES = 250_000


def recent_players(storage, game_id, since_us):
    b = Binder()
    game = b.game(game_id)
    since = f"fromUnixTimestamp64Micro({b.integer(since_us)}, 'UTC')"
    scope = f"events.game_id = {game} AND events.player != '' AND events.client_time >= {since}"
    recent = f"SELECT events.player FROM events WHERE {scope} GROUP BY events.player"
    summary = players.summary_sql(b, game_id, cohort=recent, exact=True)
    rows = storage.records.query(
        f"""WITH recent AS (
            SELECT events.player AS player, uniqExact(toDate(events.client_time)) AS days,
                   argMax((events.country, events.platform, events.app_version),
                          (events.client_time, events.event_id)) AS latest
            FROM events WHERE {scope} GROUP BY player
        )
        SELECT summary.*, recent.days, recent.latest
        FROM ({summary}) AS summary INNER JOIN recent ON summary.player = recent.player""",
        b.values,
    )
    return {
        row["player"]: {
            "first_us": micros(row["first_time"]),
            "last_us": micros(row["last_time"]),
            "purchases": row["purchases"],
            "revenue": row["ad_revenue"] + row["banner_revenue"],
            "level": row["completed_level"] or 0,
            "media_source": row["media_source"],
            "campaign": row["campaign"],
            "organic": None if row["status"] is None else row["status"].lower() == "organic",
            "active_days": row["days"],
            "latest": row["latest"],
        }
        for row in rows
    }


def event_sets(storage, game_id, rules, now_us):
    sets = []
    for condition in rules.get("events") or []:
        b = Binder()
        days = int(condition.get("days", 30))
        minimum = b.integer(now_us - days * 86_400_000_000)
        where = (
            f"events.game_id = {b.game(game_id)} AND events.name = {b.text(condition['event'])}"
            f" AND events.client_time >= fromUnixTimestamp64Micro({minimum}, 'UTC')"
        )
        key = condition.get("param")
        if key:
            op = condition.get("op", "eq")
            if op in ("eq", "neq"):
                sql_op = "ne" if op == "neq" else op
                tests = [
                    filters.rule_test_sql(b, key, sql_op, value) for value in condition["values"]
                ]
                predicate = "(" + (" OR " if op == "eq" else " AND ").join(tests) + ")"
            else:
                predicate = filters.rule_test_sql(b, key, op, condition["value"])
            where += f" AND {predicate}"
        minimum_count = b.integer(condition.get("min_count", 1))
        having = f"count() >= {minimum_count}"
        rows = storage.records.query(
            f"""SELECT events.player AS player FROM events FINAL
                WHERE {where} AND events.player != ''
                GROUP BY events.player HAVING {having}
                LIMIT {MAX_EVENT_MATCHES + 1}""",
            b.values,
        )
        if len(rows) > MAX_EVENT_MATCHES:
            raise ValueError("This event rule matches too many players. Narrow the event window.")
        sets.append(({row["player"] for row in rows}, bool(condition.get("missing"))))
    return sets


def memberships(storage, game_id, player, versions):
    b = Binder()
    game = b.game(game_id)
    identity = b.text(player)
    wanted = b(versions, "Array(Tuple(String, UInt64))")
    rows = storage.records.query(
        f"""SELECT audience_id FROM audience_members
            WHERE game_id = {game} AND player = {identity}
              AND (audience_id, generation) IN (
                SELECT audience_id, generation FROM audience_state FINAL
                WHERE game_id = {game} AND (audience_id, rules_version) IN {wanted}
              )""",
        b.values,
    )
    return {row["audience_id"] for row in rows}
