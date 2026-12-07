"""One player's profile and raw events. Snapshots are bounded; sums stay in SQL."""

import json

from ... import player_tools
from .. import filters as sql
from ..filters import Binder
from . import exact, rows
from .players_summary import player_summary_page


def _where(b, storage, game_id, player):
    player = str(player or "")
    if not player:
        raise ValueError("Give the player id.")
    storage.get_game(game_id)
    return f"events.game_id = {b.game(game_id)} AND events.player = {b.text(player)}"


def profile(clickhouse, storage, game_id, player, start, end):
    clickhouse = exact(clickhouse)
    b = Binder()
    where = _where(b, storage, game_id, player)
    if not clickhouse.read(f"SELECT 1 FROM events WHERE {where} LIMIT 1", b.values).result_rows:
        return player_tools._absent(
            "No events for this player id. Ids come from find_players or list_journey_players."
        )
    # Match the SQLite profile's kept prefix, including its cap before taking snapshots.
    table = f"""SELECT * FROM events WHERE {where}
        AND events.name IN {b.texts(player_tools.PROFILE_EVENTS)}
        ORDER BY events.client_time, events.event_id LIMIT {player_tools.MAX_PROFILE_ROWS}"""

    def snapshots(name, newest=False):
        direction = "DESC" if newest else "ASC"
        return [
            {
                "client_ts": json.loads(r["raw"])["client_ts"],
                "params": json.dumps(json.loads(r["raw"]).get("params") or {}),
            }
            for r in rows(
                clickhouse,
                f"""SELECT raw FROM ({table}) AS events
                    WHERE name = {b.text(name)} ORDER BY client_time {direction}, event_id
                    LIMIT 200""",
                b.values,
            )
        ]

    installs = snapshots(player_tools.ATTRIBUTION)
    devices = snapshots(player_tools.DEVICE, True)
    sessions = snapshots(player_tools.SESSION_START, True)
    players = snapshots(player_tools.PLAYER, True)
    ranged = f"events.client_time >= {b.time(start)} AND events.client_time < {b.time(end)}"
    state = sql.param(b, "STATE")
    paid = rows(
        clickhouse,
        f"""SELECT coalesce({sql.param(b, "FORMAT")}, 'Unknown') AS format,
            count() AS impressions, sum({sql.real(b, "REVENUE")}) AS revenue
        FROM ({table}) AS events WHERE {ranged} AND name = 'AD_ANALYSIS' AND {state} = 'Revenue'
        GROUP BY format ORDER BY revenue DESC, format""",
        b.values,
    )
    (banner,) = rows(
        clickhouse,
        f"""SELECT sum({sql.real(b, "BANNER_IMPRESSIONS")}) AS impressions,
            sum({sql.real(b, "BANNER_REVENUE")}) AS revenue
        FROM ({table}) AS events WHERE {ranged} AND name = 'LEVEL_ANALYSIS'""",
        b.values,
    )
    killed = clickhouse.read(
        f"""SELECT count() FROM ({table}) AS events
        WHERE {ranged} AND name = 'LEVEL_ANALYSIS' AND {state} = 'Left'
        AND {sql.param(b, "REASON")} = 'Killed'""",
        b.values,
    ).result_rows[0][0]
    launches = rows(
        clickhouse,
        f"""SELECT
            if({sql.has(b, "PREV_EXIT_REASON")}, {sql.param(b, "PREV_EXIT_REASON")},
               'Not reported') AS reason, count() AS launches
        FROM ({table}) AS events WHERE {ranged} AND name = 'APP_ANALYSIS' AND {state} = 'Launch'
        GROUP BY reason ORDER BY launches DESC, reason""",
        b.values,
    )
    return player_tools.profile_answer(
        player,
        start,
        end,
        player_summary_page(clickhouse, storage, game_id, player),
        installs,
        devices,
        sessions,
        players,
        paid,
        banner,
        killed,
        launches,
    )


def raw_events(
    clickhouse,
    storage,
    game_id,
    player,
    start,
    end,
    event=None,
    ad_id=None,
    attempt_id=None,
    offset=0,
    limit=50,
):
    clickhouse = exact(clickhouse)
    b = Binder()
    where = _where(b, storage, game_id, player)
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 50), player_tools.MAX_EVENTS))
    where += f" AND events.client_time >= {b.time(start)} AND events.client_time < {b.time(end)}"
    if event:
        where += f" AND events.name = {b.text(str(event))}"
    for key, value in (("AD_ID", ad_id), ("ATTEMPT_ID", attempt_id)):
        if value:
            where += f" AND {sql.has(b, key)} AND {sql.param(b, key)} = {b.text(str(value))}"
    total = clickhouse.read(f"SELECT count() FROM events WHERE {where}", b.values).result_rows[0][0]
    seq = "JSONExtractRaw(events.raw, 'params', 'seq')"
    found = [
        {
            "client_ts": event["client_ts"],
            "name": event["name"],
            "params": json.dumps(event.get("params") or {}),
        }
        for row in rows(
            clickhouse,
            f"""SELECT raw FROM events WHERE {where}
                 ORDER BY client_time, if(match({seq}, '^-?[0-9]'), toFloat64OrNull({seq}), NULL)
                          NULLS FIRST, event_id
                 LIMIT {limit} OFFSET {offset}""",
            b.values,
        )
        for event in [json.loads(row["raw"])]
    ]
    return player_tools.raw_events_answer(player, total, found, offset)
