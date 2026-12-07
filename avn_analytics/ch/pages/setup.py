"""Live SDK inspection and the standard-version badge from ClickHouse receipts."""

import json

from ... import live_tail
from ..filters import Binder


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
    """live_tail.tail from ClickHouse: events received after the `after` cursor (or the newest
    `limit`), oldest first.

    The cursor is the receipt time in microseconds since the epoch (a JSON-safe integer), and each
    event's `cursor` is its own receipt time. Every event of one SDK batch has the same receipt
    time, so a page never ends inside one: a full page also brings the rest of the events sharing
    its last receipt time, and the next page starts after it. Equal receipt times are shown in
    event-ID order (SQLite: the order stored). Reads only the receipt time column of the game's
    events, like the live meter, without FINAL: a duplicate is shown once (`LIMIT 1 BY`).
    """
    storage.get_game(game_id)
    limit = max(1, min(int(limit), live_tail.MAX_EVENTS))
    player = (player or "").strip() or None
    b = Binder()
    received = "toUnixTimestamp64Micro(events.server_time)"
    game = f"events.game_id = {b.game(game_id)}"
    newest = clickhouse.read(
        f"SELECT coalesce(max({received}), 0) FROM events WHERE {game}", b.values
    ).result_rows[0][0]
    clauses = [game]
    scanned_from = None
    if after is not None:
        clauses.append(f"{received} > {b.integer(int(after))}")
    elif player or excluded:
        # The newest SCAN_ROWS events only: everything received after the next older one.
        older = clickhouse.read(
            f"""SELECT {received} FROM events WHERE {game}
                ORDER BY events.server_time DESC LIMIT 1 OFFSET {live_tail.SCAN_ROWS}""",
            b.values,
        ).result_rows
        scanned_from = older[0][0] if older else 0
        clauses.append(f"{received} > {b.integer(scanned_from)}")
    if player:
        clauses.append(
            f"(events.user_id = {b.text(player)} OR events.device_id = {b.text(player)})"
        )
    if excluded:
        # The displayed identity: a user ID when present, otherwise the device ID.
        shown = "coalesce(nullIf(events.user_id, ''), nullIf(events.device_id, ''), '')"
        clauses.append(f"{shown} NOT IN {b.texts(excluded)}")
    where = " AND ".join(clauses)
    direction = "DESC" if after is None else "ASC"
    keys = clickhouse.read(
        f"""SELECT {received} AS received, events.event_id AS event_id FROM events WHERE {where}
            ORDER BY events.server_time {direction}, events.event_id {direction}
            LIMIT 1 BY event_id LIMIT {limit}""",
        b.values,
    ).result_rows
    if after is not None and len(keys) == limit:
        last, last_id = keys[-1]
        keys += clickhouse.read(
            f"""SELECT {received} AS received, events.event_id AS event_id FROM events
                WHERE {where} AND {received} = {b.integer(last)}
                    AND events.event_id > {b.text(last_id)}
                ORDER BY events.event_id LIMIT 1 BY event_id""",
            b.values,
        ).result_rows
    keys = sorted(keys)
    envelopes = {}
    if keys:
        found = clickhouse.read(
            f"""SELECT events.event_id, any(events.raw) FROM events
                WHERE {game} AND events.event_id IN {b.texts([key[1] for key in keys])}
                GROUP BY events.event_id""",
            b.values,
        ).result_rows
        envelopes = dict(found)
    events = []
    for received_us, event_id in keys:
        envelope = json.loads(envelopes[event_id])
        events.append(
            live_tail._event(
                {
                    "payload": envelopes[event_id],
                    "event_id": event_id,
                    "name": envelope["name"],
                    "client_ts": envelope["client_ts"],
                    "server_ts": envelope["server_ts"],
                    "rowid": received_us,
                }
            )
        )
    if after is None:
        cursor = newest  # nothing older is wanted again, whatever the player filter matched
    else:
        cursor = events[-1]["cursor"] if len(events) >= limit else max(int(after), newest)
    return {"events": events, "cursor": cursor, "scanned_from": scanned_from}
