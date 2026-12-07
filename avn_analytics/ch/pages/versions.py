"""Version data (`/v1/games/{id}/versions`, cleanup.versions) from ClickHouse: each app version
the game has events from, with its events, players and first and last time.

Read with FINAL: the events are a count.
"""

from ... import cleanup
from ..filters import Binder
from . import exact, rows, time_text


def versions(clickhouse, storage, game_id):
    storage.get_game(game_id)
    b = Binder()
    found = rows(
        exact(clickhouse),
        f"""SELECT events.app_version AS app_version, count() AS events,
                   uniqExactIf(events.player, events.player != '') AS players,
                   min(events.client_time) AS first_seen, max(events.client_time) AS last_seen
            FROM events
            WHERE events.game_id = {b.game(game_id)} AND events.app_version != ''
            GROUP BY app_version ORDER BY app_version""",
        b.values,
    )
    for row in found:
        row["first_seen"], row["last_seen"] = (
            time_text(row["first_seen"]),
            time_text(row["last_seen"]),
        )
    return cleanup.versions_answer(game_id, found)
