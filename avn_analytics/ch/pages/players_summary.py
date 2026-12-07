"""One player's numbers at a glance (`insights/player-summary`, player_summary.player_summary)
from ClickHouse.

One player's events are a bounded read: their sessions' first and last times, and their newest
player_summary.MAX_ROWS events of the standard's kinds (READ_EVENTS), with the parameters as sent
(read from the raw envelope, so numbers keep their JSON form). player_summary.answer works out
the page from those, as it does for SQLite. ClickHouse keeps every event, so there is no archive
to stage first.
"""

import json

from ... import player_summary
from ..filters import Binder
from . import exact, rows, time_text


def _client_text(row):
    return row["client_ts_raw"] if row["client_ts_raw"] is not None else time_text(row["time"])


def player_summary_page(clickhouse, storage, game_id, player):
    """player_summary.player_summary."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    where = f"events.game_id = {b.game(game_id)} AND events.player = {b.text(player)}"
    spans = [
        (time_text(row["first"]), time_text(row["last"]))
        for row in rows(
            clickhouse,
            f"""SELECT min(events.client_time) AS first, max(events.client_time) AS last
                FROM events WHERE {where}
                GROUP BY nullIf(events.session_id, '') ORDER BY first""",
            b.values,
        )
    ]
    found = rows(
        clickhouse,
        f"""SELECT events.name AS name, events.client_time AS time,
                   events.client_ts_raw AS client_ts_raw, events.raw AS raw
            FROM events
            WHERE {where} AND events.name IN {b.texts(player_summary.READ_EVENTS)}
            ORDER BY events.client_time DESC, events.event_id DESC
            LIMIT {player_summary.MAX_ROWS + 1}""",
        b.values,
    )
    events = [
        {
            "name": row["name"],
            "ts": _client_text(row),
            "params": json.loads(row["raw"]).get("params") or {},
        }
        for row in reversed(found[: player_summary.MAX_ROWS])  # newest kept, oldest first
    ]

    def first_day():
        c = Binder()
        (first,) = rows(
            clickhouse,
            f"""SELECT minOrNull(client_time) AS time FROM events
                WHERE game_id = {c.game(game_id)} AND event_date = (
                    SELECT min(event_date) FROM events WHERE game_id = {c.game(game_id)})""",
            c.values,
        )
        return time_text(first["time"])[:10] if first["time"] is not None else None

    return player_summary.answer(
        storage,
        game_id,
        player,
        events,
        spans,
        len(found) > player_summary.MAX_ROWS,
        first_day,
    )
