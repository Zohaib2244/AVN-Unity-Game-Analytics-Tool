"""The Games list totals (`GET /v1/overview`, website.overview) in one ClickHouse query.

Per visible game: every event stored, the newest receipt time, events received since the
viewer's midnight, players today and yesterday (test environments left out) and events without
a player today. Every game is one branch of a single UNION ALL, so the page costs one round trip.
Read without FINAL (see ch/pages/__init__.py).
"""

from ...insights import TEST_ENVIRONMENTS
from ..filters import IDENTIFIED, Binder, Scope
from . import rows, time_text

FIELDS = ("events", "last_event", "today", "dau_today", "dau_yesterday", "anonymous_today")


def totals(clickhouse, game_ids, today, yesterday, tomorrow):
    """{game_id: {events, last_event, today, dau_today, dau_yesterday, anonymous_today}} for every
    listed game (zeros for a game without events). Bounds are models.timestamp() text."""
    game_ids = [str(game_id) for game_id in game_ids]
    empty = dict.fromkeys(FIELDS, 0) | {"last_event": None}
    if not game_ids:
        return {}
    b = Binder()
    since = b.time(today)
    branches = [
        f"""SELECT events.game_id AS game, count() AS events,
                   toNullable(max(events.server_time)) AS last_event,
                   countIf(events.server_time >= {since}) AS today,
                   toUInt64(0) AS dau_today, toUInt64(0) AS dau_yesterday,
                   toUInt64(0) AS anonymous_today
            FROM events WHERE events.game_id IN {b(game_ids, "Array(UUID)")} GROUP BY game"""
    ]
    for game_id in game_ids:
        scope = Scope(b, game_id, yesterday, tomorrow, environment=True)
        real = (
            f"{IDENTIFIED} AND {scope.dimension('environment')} NOT IN {b.texts(TEST_ENVIRONMENTS)}"
        )
        branches.append(
            f"""SELECT events.game_id, toUInt64(0),
                       CAST(NULL AS Nullable(DateTime64(6, 'UTC'))), toUInt64(0),
                       uniqExactIf(events.player, {real} AND events.client_time >= {since}),
                       uniqExactIf(events.player, {real} AND events.client_time < {since}),
                       countIf(NOT {IDENTIFIED} AND events.client_time >= {since})
                FROM {scope.from_sql} WHERE {scope.where} GROUP BY events.game_id"""
        )
    found = rows(
        clickhouse,
        f"""SELECT game, sum(events) AS events, max(last_event) AS last_event,
                   sum(today) AS today, sum(dau_today) AS dau_today,
                   sum(dau_yesterday) AS dau_yesterday, sum(anonymous_today) AS anonymous_today
            FROM ({" UNION ALL ".join(branches)}) GROUP BY game""",
        b.values,
    )
    answer = {game_id: dict(empty) for game_id in game_ids}
    for row in found:
        game = str(row.pop("game"))
        answer[game] = {**row, "last_event": time_text(row["last_event"])}
    return answer


def storage_bytes(clickhouse):
    """{game ID: bytes its events take on disk}: the active parts of each game's partitions
    (system.parts, no event is read)."""
    found = clickhouse.read(
        """SELECT extract(partition, '[0-9a-f-]{36}') AS game, sum(bytes_on_disk) AS bytes
           FROM system.parts WHERE database = currentDatabase() AND table = 'events' AND active
           GROUP BY game"""
    ).result_rows
    return dict(found)
