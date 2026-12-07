"""Live SDK inspection and the standard-version badge from ClickHouse receipts."""

import json

from ... import live_tail
from ..filters import Binder
from . import exact, rows


def game_version(clickhouse, storage, game_id, recent=5000):
    storage.get_game(game_id)
    b = Binder()
    found = clickhouse.read(
        f"""SELECT standard_version FROM
        (SELECT standard_version FROM events WHERE game_id = {b.game(game_id)}
         ORDER BY server_time DESC, event_id DESC LIMIT {int(recent)})
        WHERE standard_version IS NOT NULL LIMIT 1""",
        b.values,
    ).result_rows
    return int(found[0][0]) if found else None


def tail(clickhouse, storage, game_id, after=None, player=None, limit=100, *, excluded=None):
    """Page receipt keys before fetching raw envelopes; equal receipt times use event IDs.

    The cursor is the position in receipt order, a JSON-safe integer. A deletion resets the
    stream's positions; a client reconnects after deleting a version (DIFFERENCES.md).
    """
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    limit = max(1, min(int(limit), live_tail.MAX_EVENTS))
    player = (player or "").strip() or None
    b = Binder()
    game = f"game_id = {b.game(game_id)}"
    newest = clickhouse.read(f"SELECT count() FROM events WHERE {game}", b.values).result_rows[0][0]
    scanned_from = (
        max(0, newest - live_tail.SCAN_ROWS) if after is None and (player or excluded) else None
    )
    where = f"cursor > {b.integer(int(after) if after is not None else scanned_from or 0)}"
    if player:
        where += f" AND (user_id = {b.text(player)} OR device_id = {b.text(player)})"
    if excluded:
        where += f" AND coalesce(nullIf(user_id, ''), nullIf(device_id, ''), '') NOT IN {b.texts(excluded)}"
    direction = "DESC" if after is None else "ASC"
    keys = f"""SELECT event_id, user_id, device_id,
        row_number() OVER (ORDER BY server_time, event_id) AS cursor
        FROM events WHERE {game}"""
    found = rows(
        clickhouse,
        f"""SELECT picked.cursor AS cursor, events.raw AS raw
        FROM (SELECT event_id, cursor FROM ({keys}) WHERE {where}
              ORDER BY cursor {direction} LIMIT {limit}) AS picked
        INNER JOIN events ON events.event_id = picked.event_id
        WHERE events.{game} ORDER BY cursor""",
        b.values,
    )
    events = [
        live_tail._event(
            {
                "payload": row["raw"],
                "event_id": envelope["event_id"],
                "name": envelope["name"],
                "client_ts": envelope["client_ts"],
                "server_ts": envelope["server_ts"],
                "rowid": row["cursor"],
            }
        )
        for row in found
        for envelope in [json.loads(row["raw"])]
    ]
    cursor = (
        newest
        if after is None
        else events[-1]["cursor"]
        if len(events) == limit
        else max(int(after), newest)
    )
    return {"events": events, "cursor": cursor, "scanned_from": scanned_from}
