"""History and player membership reads for Remote Config audiences."""

from . import filters, players
from .filters import Binder, micros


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


def event_sets(storage, game_id, rules):
    sets = []
    for condition in rules.get("events") or []:
        b = Binder()
        where = f"events.game_id = {b.game(game_id)} AND events.name = {b.text(condition['event'])}"
        if key := condition.get("param"):
            where += (
                f" AND {filters.has(b, key)} "
                f"AND {filters.param(b, key)} IN {b.texts(condition['values'])}"
            )
        rows = storage.records.query(
            f"SELECT DISTINCT events.player AS player FROM events WHERE {where}", b.values
        )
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
