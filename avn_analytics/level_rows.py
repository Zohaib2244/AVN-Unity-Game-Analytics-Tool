"""Kept level evidence for the Levels dashboard replay.

The dashboard can map any event to a level moment, and can use any visible event to describe
a session ending. Keep those inputs grouped by player and level start, with continuation
blocks at UTC hour, envelope, and size boundaries. The reader applies the current dictionary
and may join or split those blocks into different attempts.

A late fact rewrites its affected block. Other kept block boundaries stay in place.
The cursor can advance by a smaller ID prefix to bound write work.

Count-only reads may use each block's interpretation (level moments, captions) made with the
game's dictionary when it was kept. Every row carries that dictionary's fingerprint, and a read
uses the interpretations only when all rows match the dictionary it reads with; otherwise it
interprets the original parameters itself. After a dictionary change the worker re-interprets
the kept blocks one player at a time (redecode_step), so the fast path comes back without a
rebuild and no answer ever depends on an older dictionary.

The worker rebuilds an unusable summary, then keeps it up when the backlog passes
CATCH_UP_ROWS. Reads add newer facts live while the cursor is close enough.
"""

import hashlib
import json
import time
import zlib
from collections import Counter
from dataclasses import replace
from heapq import merge
from itertools import groupby

from . import analytics, insights, readbudget, summaries

VERSION = 12
ENVELOPE = ("session_id", "app_version", "build", "country", "platform", "environment")
_MIN_TIME = analytics.bound_us("0001-01-01")
HOUR_US = 3_600_000_000
# Smaller id spans for the Python reducer than for the SQL-only counters.
CHUNK_ROWS = 1500
CLEAR_ROWS = 128
MAX_PART_BLOCKS = 96
MAX_PART_EVENTS = 1024
REDECODE_BLOCKS = 500  # blocks re-interpreted in one write transaction
MAX_BLOCK_EVENTS = 512
MAX_BLOCK_BYTES = 256 * 1024
WRITE_EVENTS = 1_800
WRITE_BYTES = 2 * 1024 * 1024
PLAN_SECONDS = 0.10
CATCH_UP_ROWS = 5_000  # backlog (facts ids) above which the worker takes a turn on new facts
MAX_BEHIND = 50_000  # further behind than this, reads use the original path
# The parts of a definition that change an interpretation (not its descriptions).
INTERPRETED = ("canonical", "labels", "hidden")

DDL = """
CREATE TABLE level_attempts (
    id INTEGER PRIMARY KEY,
    player NOT NULL,
    hour INTEGER NOT NULL,
    start_us INTEGER NOT NULL,
    end_us INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    anchor_order INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    input_bytes INTEGER NOT NULL,
    session_id, app_version, build, country, platform, environment,
    -- Small columns first: a read of compact or observed stops before the large ones.
    decoded_as TEXT NOT NULL,
    observed TEXT NOT NULL,
    compact TEXT NOT NULL,  -- ordered count inputs
    context TEXT NOT NULL,  -- inputs needed when the block's events are unselected
    events BLOB NOT NULL  -- the original events, zlib-compressed JSON (_unzip)
);
CREATE UNIQUE INDEX level_attempts_key ON level_attempts(
    player, start_us, event_id, anchor_order
);
-- Both carry the envelope, so filtering blocks by range and dimensions skips the large rows.
CREATE INDEX level_attempts_time ON level_attempts(
    end_us, start_us, session_id, app_version, build, country, platform, environment, player
);
CREATE INDEX level_attempts_hour ON level_attempts(
    player, hour, session_id, app_version, build, country, platform, environment
);
CREATE INDEX level_attempts_player_end ON level_attempts(
    player, end_us, start_us, event_id, anchor_order
);
CREATE INDEX level_attempts_part_size ON level_attempts(player, event_count, input_bytes);
CREATE INDEX level_attempts_decoding ON level_attempts(decoded_as, player);
CREATE INDEX level_attempts_player_decoding ON level_attempts(player, decoded_as);
CREATE TABLE level_archived_keys (
    event_id TEXT NOT NULL,
    server_us INTEGER NOT NULL,
    player NOT NULL,
    client_us INTEGER NOT NULL,
    source_order INTEGER NOT NULL,
    PRIMARY KEY (event_id, server_us)
) WITHOUT ROWID;
CREATE TABLE level_attempt_starts (
    block_id INTEGER NOT NULL,
    number TEXT NOT NULL,
    PRIMARY KEY (block_id, number)
) WITHOUT ROWID;
CREATE INDEX level_attempt_starts_number ON level_attempt_starts(number);
CREATE TRIGGER level_attempts_insert_starts AFTER INSERT ON level_attempts BEGIN
    INSERT INTO level_attempt_starts SELECT new.id, value FROM json_each(new.observed);
END;
CREATE TRIGGER level_attempts_update_starts AFTER UPDATE OF observed ON level_attempts BEGIN
    DELETE FROM level_attempt_starts WHERE block_id=old.id;
    INSERT INTO level_attempt_starts SELECT new.id, value FROM json_each(new.observed);
END;
CREATE TRIGGER level_attempts_delete_starts AFTER DELETE ON level_attempts BEGIN
    DELETE FROM level_attempt_starts WHERE block_id=old.id;
END;
CREATE TABLE level_player_parts (
    player PRIMARY KEY NOT NULL,
    first_us INTEGER NOT NULL,
    last_us INTEGER NOT NULL,
    part BLOB NOT NULL,  -- zlib-compressed JSON
    decoded_as TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX level_player_parts_time ON level_player_parts(last_us, first_us);
"""


def _blocks(rows, reader):
    """Group a time-ordered stream on raw level starts and changes of envelope.

    Other facts (including runs before a start) supply first/last activity, between-level
    actions and new dictionary mappings. Do not bind them to an interpreted level here.
    """
    from .journeys import _level_inputs

    envelope, anchor, events, decoded, size = None, None, [], [], 0
    for _, row, params, moment, _ in _level_inputs(rows, reader, every_row=True):
        next_envelope = tuple(row[key] for key in ENVELOPE)
        started = moment and moment[0] in ("started", "restarted")
        width = len(row["params"] or "")
        full = len(events) >= MAX_BLOCK_EVENTS or size + width > MAX_BLOCK_BYTES
        if events and (started or full or next_envelope != envelope):
            yield anchor, envelope, events, decoded, size
            events, decoded, size = [], [], 0
        if not events:
            anchor = row
            envelope = next_envelope
        events.append(
            [
                row["client_us"],
                row["server_us"],
                row["event_id"],
                row["name"],
                row["params"],
                row["seq"],
                row["source_order"],
            ]
        )
        size += width
        decoded.append(
            _decoded(row["client_us"], row["name"], row["app_version"], params, moment, reader)
        )
    if events:
        yield anchor, envelope, events, decoded, size


def _decoded(client, name, version, params, moment, reader):
    """One event as count-only reads need it: its level moment, feature or caption counts."""
    from .journeys import FEATURE_NAMES, _feature_input, _other_progress

    feature = (
        _feature_input(name, params, moment)
        if name in FEATURE_NAMES or moment and moment[0] == "failed"
        else None
    )
    other = _other_progress(name, params, version, reader) if moment is None else None
    return [client, name, moment, feature, other]


def _dictionary(connection):
    """The game's dictionary as storage.get_dictionary returns it, in this snapshot."""
    return {
        row[0]: json.loads(row[1])
        for row in connection.execute("SELECT name, definition FROM dictionary ORDER BY name")
    }


def fingerprint(definitions):
    """Which dictionary an interpretation was made with (only what changes interpretations)."""
    interpreted = {
        name: {key: (definition or {}).get(key) for key in INTERPRETED}
        for name, definition in definitions.items()
    }
    text = json.dumps(interpreted, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _stale(connection, table, decoded_as):
    return (
        connection.execute(
            f"SELECT 1 FROM {table} WHERE decoded_as<? OR decoded_as>? LIMIT 1",
            (decoded_as, decoded_as),
        ).fetchone()
        is not None
    )


def _compact(decoded):
    """Keep a whole block's level moments, features and ordered caption counts."""
    from .journeys import FEATURE_NAMES, NOT_AN_ACTION

    packed, observed = [], set()
    counts = Counter()
    reset = None
    for client, name, moment, feature, other in decoded:
        if other is not None:
            counts[other] += 1
        if moment or name in FEATURE_NAMES:
            packed.append([client, name, moment, feature, []])
            if moment and moment[0] in ("started", "restarted"):
                observed.add(moment[1])
        elif name not in NOT_AN_ACTION:
            reset = len(packed), client, name
    # The last ordinary action clears any earlier feature marker regardless of
    # intervening ordinary actions. Keep it in order with the features after it.
    if reset is not None:
        index, client, name = reset
        packed.insert(index, [client, name, None, None, []])
    elif not packed:
        packed.append([*decoded[0][:2], None, None, []])
    packed[0][4] = [[*key, count] for key, count in counts.items()]
    return packed, list(observed)


def _count_payloads(decoded):
    from .journeys import NOT_AN_ACTION

    compact, observed = _compact(decoded)
    # A fully in-range unselected block contributes its level moments and a single
    # session/version marker if it has none. Nothing in it can set the last feature,
    # so a single action marker is sufficient to preserve any reset.
    context = [[client, name, moment, None, []] for client, name, moment, _, _ in compact if moment]
    if not context:
        context = [compact[0][:3] + [None, []]]
    action = next((item[1] for item in compact if item[1] not in NOT_AN_ACTION), None)
    if action is not None:
        context[0][1] = action
    return tuple(
        json.dumps(value, separators=(",", ":"))
        for value in ([str(number) for number in observed], compact, context)
    )


def _block_values(player, hour, blocks, decoded_as):
    for anchor, envelope, events, decoded, size in blocks:
        yield (
            player,
            hour,
            anchor["client_us"],
            events[-1][0],
            anchor["event_id"],
            anchor["source_order"],
            len(events),
            size,
            *envelope,
            decoded_as,
            *_count_payloads(decoded),
            _zip(events),
        )


def _zip(values):
    return zlib.compress(json.dumps(values, separators=(",", ":")).encode(), 4)


def _unzip(value):
    return json.loads(zlib.decompress(value))


BLOCK_COLUMNS = (
    "player, hour, start_us, end_us, event_id, anchor_order, event_count, input_bytes, "
    + ", ".join(ENVELOPE)
    + ", decoded_as, observed, compact, context, events"
)


def _block_inputs(block):
    envelope = {key: block[key] for key in ENVELOPE}
    for client, server, key, name, params, seq, order in _unzip(block["events"]):
        yield {
            **envelope,
            "client_us": client,
            "server_us": server,
            "event_id": key,
            "name": name,
            "params": params,
            "seq": seq,
            "source_order": order,
        }


def _archived_inputs(connection, block):
    """Read kept rows whose receipt identity is absent from the live facts."""
    items = list(_block_inputs(block))
    marks = ",".join("?" * len(items))
    live = {
        tuple(row)
        for row in connection.execute(
            f"SELECT event_id, server_us FROM main.analytics_facts WHERE event_id IN ({marks})",
            [item["event_id"] for item in items],
        )
    }
    return (row for row in items if (row["event_id"], row["server_us"]) not in live)


_UPDATE_ARCHIVE_KEY = """ON CONFLICT(event_id, server_us) DO UPDATE SET
        player=excluded.player, client_us=excluded.client_us,
        source_order=excluded.source_order
    WHERE excluded.source_order < level_archived_keys.source_order"""


def keep_archived_keys(connection, marks, ids):
    """Remember the receipt and position before retention removes its live fact."""
    connection.execute(
        f"""INSERT INTO level_archived_keys
            SELECT event_id, server_us, player, client_us, -id FROM main.analytics_facts
            WHERE event_id IN ({marks}) AND player IS NOT NULL
            {_UPDATE_ARCHIVE_KEY}""",
        ids,
    )


def _position(row):
    return row["client_us"], row["event_id"], row["source_order"]


def _anchor_position(row):
    return row["start_us"], row["event_id"], row["anchor_order"]


def _block_before(connection, player, hour, position=None):
    # A kept block boundary is a storage choice. A new input can split this block
    # but cannot change the next block, even in the same hour.
    at = "" if position is None else "AND (start_us, event_id, anchor_order)<=(?, ?, ?)"
    return connection.execute(
        f"""SELECT id, start_us, event_id, anchor_order, event_count, input_bytes
            FROM level_attempts INDEXED BY level_attempts_key
            WHERE player=? AND start_us>=? AND start_us<? {at}
            ORDER BY start_us DESC, event_id DESC, anchor_order DESC LIMIT 1""",
        (player, hour, hour + HOUR_US, *(position or ())),
    ).fetchone()


def _part_size(connection, player):
    blocks, events, size = connection.execute(
        """SELECT count(*), coalesce(sum(event_count), 0), coalesce(sum(input_bytes), 0)
           FROM (SELECT event_count, input_bytes FROM level_attempts
                 INDEXED BY level_attempts_part_size WHERE player=? LIMIT ?)""",
        (player, MAX_PART_BLOCKS + 1),
    ).fetchone()
    if blocks > MAX_PART_BLOCKS or events > MAX_PART_EVENTS or size > MAX_BLOCK_BYTES:
        return 0, 0
    return events, size


def _changes(connection, low, high, deadline, archived, replay):
    """Plan a prefix, charging once per kept block and per small cached player part."""
    changes, last, parts = {}, {}, {}
    discarded, archive_keys, changed_players = set(), {}, set()
    work, size = 0, 0

    def locate(player, position):
        hour = position[0] // HOUR_US * HOUR_US
        key = (player, hour)
        if key not in last:
            last[key] = _block_before(connection, player, hour)
        block = last[key]
        if block is not None and position < _anchor_position(block):
            block = _block_before(connection, player, hour, position)
        return (*key, block["id"] if block is not None else None), block

    rows = connection.execute(
        f"""SELECT id, -id AS source_order, player, client_us, server_us, event_id,
                   name, params, json_extract(params, '$.seq') AS seq, {", ".join(ENVELOPE)}
            FROM analytics_facts WHERE id>? AND id<=?
              AND player IS NOT NULL AND client_us>=? ORDER BY id""",
        (low, high, _MIN_TIME),
    )
    for row in rows:
        key, block = locate(row["player"], _position(row))
        places = {key: block}
        duplicate = None
        identity = (row["event_id"], row["server_us"])
        if archived:
            duplicate = archive_keys.get(identity)
            if duplicate is None:
                duplicate = connection.execute(
                    """SELECT player, client_us, source_order FROM level_archived_keys
                       WHERE event_id=? AND server_us=?""",
                    identity,
                ).fetchone()
            if duplicate is not None and -duplicate[2] <= low:
                old_key, old_block = locate(duplicate[0], (duplicate[1], identity[0], duplicate[2]))
                places.setdefault(old_key, old_block)

        players = {place[0] for place in places}
        for player in players:
            if player not in parts:
                parts[player] = _part_size(connection, player)
        new_players = players - changed_players
        new_blocks = [
            value for place, value in places.items() if place not in changes and value is not None
        ]
        width = len(row["params"] or "")
        cost = 2 + sum(value["event_count"] for value in new_blocks)
        cost += sum(parts[player][0] for player in new_players)
        byte_cost = 2 * width + sum(value["input_bytes"] for value in new_blocks)
        byte_cost += sum(parts[player][1] for player in new_players)
        if changes and (
            work + cost > WRITE_EVENTS
            or size + byte_cost > WRITE_BYTES
            or time.monotonic() >= deadline
        ):
            high = row["id"] - 1
            break
        work += cost
        size += byte_cost
        changed_players.update(players)
        for place in places:
            changes.setdefault(place, [])
        changes[key].append(row)
        if duplicate is not None:
            discarded.add(duplicate[2])
        if (
            replay
            and not connection.execute(
                "SELECT 1 FROM main.analytics_facts WHERE id=?", (row["id"],)
            ).fetchone()
        ):
            archive_keys[identity] = (row["player"], row["client_us"], row["source_order"])

    connection.executemany(
        f"INSERT INTO level_archived_keys VALUES (?, ?, ?, ?, ?) {_UPDATE_ARCHIVE_KEY}",
        ((*identity, *value) for identity, value in archive_keys.items()),
    )
    return high, changes, discarded, changed_players


def _add(connection, low, high):
    from . import journeys, stories
    from .archive_rebuild import overlay

    # Text/irregular time games fall back. Do not partition their events as integers.
    if insights.facts_source(connection) != insights.FACTS:
        return high
    deadline = time.monotonic() + PLAN_SECONDS
    replay = overlay(connection)
    archived = replay or analytics.archived_fact_id(connection)
    high, changes, discarded, players = _changes(connection, low, high, deadline, archived, replay)
    if not changes:
        return high
    definitions = _dictionary(connection)
    decoded_as = fingerprint(definitions)
    reader = journeys._Reader(stories.Labeler(definitions))
    for (player, hour, block_id), incoming in changes.items():
        if block_id is not None:
            block = connection.execute(
                "SELECT * FROM level_attempts WHERE id=?", (block_id,)
            ).fetchone()
            # IDs remain stable until every planned rewrite has read its original block.
            rows = [*_block_inputs(block), *incoming]
        else:
            rows = incoming
        changes[(player, hour, block_id)] = sorted(
            (row for row in rows if row["source_order"] not in discarded), key=_position
        )
    connection.executemany(
        "DELETE FROM level_attempts WHERE id=?",
        ((block_id,) for _, _, block_id in changes if block_id is not None),
    )
    connection.executemany(
        f"""INSERT INTO level_attempts ({BLOCK_COLUMNS})
            VALUES ({", ".join("?" * len(BLOCK_COLUMNS.split(",")))})""",
        (
            values
            for (player, hour, _), rows in changes.items()
            for values in _block_values(player, hour, _blocks(rows, reader), decoded_as)
        ),
    )
    for player in players:
        _keep_complete_part(connection, player, reader, decoded_as)
    return high


SUMMARY = summaries.Summary(
    "level_attempts",
    VERSION,
    ("level_attempts", "level_player_parts", "level_attempt_starts", "level_archived_keys"),
    DDL,
    _add,
    setting="level_rollup",
    job="Keeping level attempts",
    chunk_rows=CHUNK_ROWS,
    clear_rows=CLEAR_ROWS,
)


def catch_up(connection, max_rows=summaries.WORKER_ROWS, *, stop=None):
    """The worker's turn: a backlog of new facts first, then blocks kept under an older
    dictionary, in the same turn whenever the backlog is small enough for reads to add live."""
    worked = SUMMARY.catch_up(connection, max_rows, threshold=CATCH_UP_ROWS, stop=stop)
    if (stop is not None and stop()) or SUMMARY.behind(connection) > CATCH_UP_ROWS:
        return worked
    if connection.in_transaction:
        connection.commit()
    while True:
        connection.execute("BEGIN IMMEDIATE")
        try:
            step = redecode_step(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        if not step:
            return worked
        worked = True
        if stop is not None and stop():
            return True


def redecode_step(connection, limit=REDECODE_BLOCKS):
    """Re-interpret up to limit blocks of one player kept under another dictionary.

    Runs inside the caller's write transaction. Returns False when nothing is left to do.
    """
    from . import journeys, stories

    if not SUMMARY.current(connection):
        return False
    definitions = _dictionary(connection)
    decoded_as = fingerprint(definitions)
    found = connection.execute(
        "SELECT player FROM level_attempts WHERE decoded_as<? OR decoded_as>? LIMIT 1",
        (decoded_as, decoded_as),
    ).fetchone()
    if found is None:
        if not _stale(connection, "level_player_parts", decoded_as):
            return False
        # Parts outlived their blocks' interpretation (normally redone with the blocks).
        connection.execute(
            """DELETE FROM level_player_parts WHERE player IN (
                   SELECT player FROM level_player_parts WHERE decoded_as<? OR decoded_as>?
                   LIMIT ?
               )""",
            (decoded_as, decoded_as, REDECODE_BLOCKS),
        )
        return True
    player = found[0]
    reader = journeys._Reader(stories.Labeler(definitions))
    blocks = connection.execute(
        """SELECT id, event_count, input_bytes FROM level_attempts
           INDEXED BY level_attempts_player_decoding
           WHERE player=? AND (decoded_as<? OR decoded_as>?) LIMIT ?""",
        (player, decoded_as, decoded_as, limit),
    ).fetchall()
    work, size, done = 0, 0, 0
    for block in blocks:
        work += block["event_count"]
        size += block["input_bytes"]
        if done and (work > WRITE_EVENTS - MAX_PART_EVENTS or size > WRITE_BYTES - MAX_BLOCK_BYTES):
            break
        version, events = connection.execute(
            "SELECT app_version, events FROM level_attempts WHERE id=?", (block["id"],)
        ).fetchone()
        decoded = []
        for client, _, _, name, raw, _, _ in _unzip(events):
            params, moment = reader.level(name, raw, version)
            decoded.append(_decoded(client, name, version, params, moment, reader))
        connection.execute(
            "UPDATE level_attempts SET observed=?, compact=?, context=?, decoded_as=? WHERE id=?",
            (*_count_payloads(decoded), decoded_as, block["id"]),
        )
        done += 1
    _keep_complete_part(connection, player, reader, decoded_as)
    return True


def _source(table, *, time="client_us", environment=None):
    """Reuse the same dimension and session-environment resolution as facts."""
    facts = insights.FACTS
    if environment is None:
        environment = facts.environment.replace("analytics_facts.", f"{table}.")
    return replace(
        facts,
        table=table,
        environment=environment,
        dimensions={**facts.dimensions, "environment": environment},
        time=time,
        segment_source=facts,
    )


def _fixed_environment(connection, table):
    """insights.FACT_ENVIRONMENT for this table, with this snapshot's fixes written out.

    The same value (the reported environment, or the first matching fix by id) without a
    lookup in environment_fixes for every kept row.
    """
    if insights.FACTS.environment != insights.FACT_ENVIRONMENT:
        return insights.FACTS.environment.replace("analytics_facts.", f"{table}.")
    reported = insights.FACT_REPORTED_ENVIRONMENT.replace("analytics_facts.", f"{table}.")
    fixes = connection.execute(
        """SELECT from_environment, app_version, build, to_environment
           FROM environment_fixes ORDER BY id"""
    ).fetchall()
    if not fixes:
        return reported

    def text(value):
        return "'" + str(value).replace("'", "''") + "'"

    groups = {}  # Fixes of different environments never match the same row: keep id order.
    for source, version, build, target in fixes:
        tests = [f"{table}.app_version = {text(version)}"] if version is not None else []
        tests += [f"{table}.build = {text(build)}"] if build is not None else []
        groups.setdefault(source, []).append(
            f"WHEN {' AND '.join(tests) or '1'} THEN {text(target)}"
        )
    whens = " ".join(
        f"WHEN {text(source)} THEN CASE {' '.join(cases)} ELSE {text(source)} END"
        for source, cases in groups.items()
    )
    return f"(CASE {reported} {whens} ELSE {reported} END)"


def _read_cursor(storage, connection):
    # The bounds and block order use layout 2's regular integer times.
    source = insights.read_source(storage, connection)
    through = SUMMARY.current(connection) if source == insights.FACTS else None
    archived = analytics.archived_fact_id(connection)
    if archived and through is None:
        from . import history

        boundary = history.boundaries(connection)
        raise history.Unavailable(
            boundary[0] if boundary else None,
            "Levels are catching up with archived events.",
            state="catching_up",
        )
    if through and not archived and summaries._newest(connection) - through > MAX_BEHIND:
        # Beyond the live-tail budget, use the original facts path.
        through = None
    return source, through


def _expand(blocks, start, end):
    """Expand only this player's kept blocks inside the read snapshot."""
    for block in blocks:
        selected = block["selected"]
        session, version, country = block["session_id"], block["app_version"], block["country"]
        for client, server, event_id, name, params, seq, _ in _unzip(block["events"]):
            if client >= end:
                break
            yield {
                "client_ts": client,
                "server_ts": server,
                "event_id": event_id,
                "name": name,
                "params": params,
                "seq": seq,
                "session_id": session,
                "app_version": version,
                "country": country,
                "selected": selected and client >= start,
            }


def _decode_block(block, start, end, reader):
    """Interpret a raw block crossing a range edge or a newer fact."""
    selected = block["selected"]
    session, version = block["session_id"], block["app_version"]
    for client, _, event_id, name, raw, _, _ in _unzip(block["events"]):
        if client >= end:
            break
        yield _decode_row(
            client, event_id, name, raw, session, version, selected and client >= start, reader
        )


def _decode_row(client, event_id, name, raw, session, version, selected, reader):
    _, _, moment, feature, other = _decoded(
        client, name, version, *reader.level(name, raw, version), reader
    )
    return {
        "client_ts": client,
        "event_id": event_id,
        "name": name,
        "session_id": session,
        "app_version": version,
        "selected": selected,
        "level_input": (feature, moment),
        "other": [(*other, 1)] if other else (),
    }


def _count_events(blocks, lower, upper, reader):
    # Parse the already ordered JSON fragments together, once per player. A raw
    # block (an edge or a late insertion) is still decoded event by event.
    packed = json.loads(
        "["
        + ",".join(
            block["events"] if isinstance(block["events"], str) else "null" for block in blocks
        )
        + "]"
    )
    events = []
    for block, items in zip(blocks, packed, strict=True):
        if items is None:
            events.extend(_decode_block(block, lower, upper, reader))
            continue
        event_id, session = block["event_id"], block["session_id"]
        version, selected = block["app_version"], block["selected"]
        events.extend(
            [
                {
                    "client_ts": client,
                    "event_id": event_id,
                    "name": name,
                    "session_id": session,
                    "app_version": version,
                    "selected": selected,
                    "level_input": (feature, moment),
                    "other": other,
                }
                for client, name, moment, feature, other in items
            ]
        )
    return events


def _keep_complete_part(connection, player, reader, decoded_as):
    """Keep a compact contribution usable when all of a small player's history is selected.

    This reduces the kept blocks, without fetching their older facts. A player with a
    longer history uses the range reducer directly.
    """
    from .journeys import group_summary, player_levels

    if not _part_size(connection, player)[0]:
        connection.execute("DELETE FROM level_player_parts WHERE player=?", (player,))
        return
    blocks = connection.execute(
        """SELECT session_id, app_version, start_us, end_us, compact AS events, 1 AS selected,
                  decoded_as, event_id
           FROM level_attempts WHERE player=? ORDER BY start_us, event_id, anchor_order LIMIT ?""",
        (player, MAX_PART_BLOCKS + 1),
    ).fetchall()
    if (
        not blocks
        or len(blocks) > MAX_PART_BLOCKS
        or any(block["decoded_as"] != decoded_as for block in blocks)
    ):
        connection.execute("DELETE FROM level_player_parts WHERE player=?", (player,))
        return
    first, last = blocks[0]["start_us"], blocks[-1]["end_us"]
    events = _count_events(blocks, first, last + 1, reader)
    part = player_levels(
        player, events, None, "all", "0001-01-01", reader, details=False, decoded=True
    )
    part["observed"] = list(part["observed"])
    part["groups"] = {number: group_summary(records) for number, records in part["groups"].items()}
    connection.execute(
        """INSERT INTO level_player_parts VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (player) DO UPDATE SET
             first_us=excluded.first_us, last_us=excluded.last_us, part=excluded.part,
             decoded_as=excluded.decoded_as""",
        (player, first, last, _zip(part), decoded_as),
    )


def _complete_parts(connection, start, end, chosen, args, decoded_as):
    """Parts whose every event passes the requested range and the current filters."""
    connection.execute("CREATE TEMP TABLE level_complete (player PRIMARY KEY) WITHOUT ROWID")
    connection.execute(
        f"""INSERT INTO level_complete
            SELECT player FROM level_player_parts
            WHERE last_us>=? AND last_us<? AND first_us>=? AND decoded_as=?
              AND player NOT IN (SELECT player FROM level_tail)
              AND NOT EXISTS (
                  SELECT 1 FROM level_attempts INDEXED BY level_attempts_hour
                  WHERE level_attempts.player=level_player_parts.player
                    AND ({chosen}) IS NOT TRUE
              )""",
        (start, end, start, decoded_as, *args),
    )
    records = connection.execute(
        """SELECT player, part FROM level_player_parts
           WHERE player IN (SELECT player FROM level_complete) ORDER BY player"""
    )
    return ((player, None, _unpack_part(raw)) for player, raw in records)


def _unpack_part(raw):
    part = _unzip(raw)
    for key in ("progress", "groups", "features"):
        part[key] = {int(number): value for number, value in part[key].items()}
    return part


def _tail_histories(
    connection, tail, start, end, filters, history, history_args, chosen, chosen_args
):
    from . import journeys

    live = journeys.player_rows(connection, tail, start, end, filters, check=readbudget.check)
    if not tail or not analytics.archived_fact_id(connection):
        yield from live
        return
    lower, upper = analytics.bound_us(start), analytics.bound_us(end)
    blocks = connection.execute(
        f"""SELECT *, ({chosen}) AS selected FROM level_attempts
            WHERE player IN (SELECT player FROM temp.level_tail) AND start_us<? AND ({history})
            ORDER BY player, start_us, event_id, anchor_order""",
        (*chosen_args, upper, *history_args),
    )

    def archived():
        for player, grouped in groupby(
            readbudget.ticked(blocks), key=lambda block: block["player"]
        ):
            yield (
                player,
                [
                    {
                        **row,
                        "player": player,
                        "client_ts": row["client_us"],
                        "server_ts": row["server_us"],
                        "selected": block["selected"] and row["client_us"] >= lower,
                    }
                    for block in grouped
                    for row in _archived_inputs(connection, block)
                    if row["client_us"] < upper
                ],
            )

    histories = merge(live, archived(), key=lambda pair: pair[0])
    for player, groups in groupby(histories, key=lambda pair: pair[0]):
        yield (
            player,
            list(
                merge(
                    *(rows for _, rows in groups),
                    key=lambda row: (row["client_ts"], row["event_id"]),
                )
            ),
        )


def _conditions(filters, source):
    """History filters apply to every row. The remaining filters mark the selected rows."""
    from . import journeys

    history = journeys._history_filters(filters)
    selected = {key: value for key, value in (filters or {}).items() if key not in history}
    return insights.filter_conditions(selected, source), insights.filter_conditions(history, source)


def _count_tail(connection, through, lower, upper, filters, reader):
    """The new rows in the snapshot, filtered as Levels filters its history."""
    source = _source(
        "analytics_facts", environment=_fixed_environment(connection, "analytics_facts")
    )
    (chosen, chosen_args), (history, history_args) = _conditions(filters, source)
    connection.execute(
        f"""CREATE TEMP TABLE level_new AS
            SELECT player, client_us, event_id, name, params, session_id, app_version,
                   (client_us>=? AND ({chosen})) AS selected
            FROM analytics_facts
            WHERE id>? AND +client_us<? AND player IS NOT NULL AND ({history})""",
        (lower, *chosen_args, through, upper, *history_args),
    )
    connection.execute("CREATE INDEX level_new_time ON level_new(player, client_us, event_id)")
    rows = connection.execute(
        """SELECT player, client_us, event_id, name, params, session_id, app_version, selected
           FROM level_new ORDER BY player, client_us, event_id"""
    )
    return (
        (player, [_decode_row(*row[1:], reader) for row in grouped], None)
        for player, grouped in groupby(readbudget.ticked(rows), key=lambda row: row[0])
    )


def _replaced_players(connection, through, upper):
    """Old histories affected by a live receipt with the same archived identity."""
    return {
        row[0]
        for row in connection.execute(
            """SELECT archived.player FROM main.analytics_facts AS live
               CROSS JOIN level_archived_keys AS archived USING (event_id, server_us)
               WHERE live.id>? AND archived.client_us<?""",
            (through, upper),
        )
    }


def _tail_players(connection, through, upper, decoded, replaced):
    connection.execute("CREATE TEMP TABLE level_tail (player PRIMARY KEY) WITHOUT ROWID")
    if decoded:
        connection.execute("INSERT OR IGNORE INTO level_tail SELECT player FROM level_new")
        return ()
    # On ids alone: DISTINCT or ORDER BY here would walk the player index instead.
    tail = sorted(
        replaced
        | {
            row[0]
            for row in connection.execute(
                """SELECT player FROM analytics_facts
                   WHERE id>? AND +client_us<? AND player IS NOT NULL""",
                (through, upper),
            )
        }
    )
    connection.executemany("INSERT INTO level_tail VALUES (?)", ((player,) for player in tail))
    return tail


def _kept_players(
    connection,
    through,
    start,
    end,
    filters,
    scope,
    reader,
    earlier_players,
    *,
    decoded,
    decoded_as,
    starts=None,
    replaced=(),
):
    """(player, events, latest, earlier, part) for the reducer, by player.

    starts: level numbers (with a current interpretation); keep only the kept players who
    started one of them in a block overlapping the range. A level's player groups come only
    from in-range starts of that level and the next one.
    """
    from . import journeys

    source = _source(
        "level_attempts",
        time="start_us",
        environment=_fixed_environment(connection, "level_attempts"),
    )
    (chosen, chosen_args), (history, history_args) = _conditions(filters, source)
    lower, upper = source.bound(start), source.bound(end)
    live = _count_tail(connection, through, lower, upper, filters, reader) if decoded else None
    tail = _tail_players(connection, through, upper, decoded, set(replaced))
    complete = ()
    if decoded and scope == "all" and not (filters or {}).get("exclude_returners"):
        complete = _complete_parts(
            connection,
            lower,
            upper,
            f"({chosen}) AND ({history})",
            (*chosen_args, *history_args),
            decoded_as,
        )
        omit = "AND player NOT IN (SELECT player FROM level_complete)"
    else:
        omit = ""
    if decoded:
        compact = (
            "compact"
            if scope == "first_session"
            else "CASE WHEN selected THEN compact ELSE context END"
        )
        payload = f"""CASE WHEN start_us < ? OR end_us >= ? OR EXISTS (
                               SELECT 1 FROM level_new WHERE level_new.player=level_attempts.player
                                 AND client_us BETWEEN start_us AND end_us
                           ) THEN events
                           ELSE {compact} END AS events"""
        payload_args = (lower, upper)
        range_edge, edge_args = "AND end_us>=?", (lower,)
        # Within a player's history each block ends at or before the next starts.
        # This is the same chronology, and the index can seek to the range edge.
        timeline_index = "INDEXED BY level_attempts_player_end"
        timeline_order = "player, end_us, start_us, event_id, anchor_order"
        tail_omit = ""
        tail_candidates = "UNION SELECT player FROM level_new WHERE selected"
    else:
        payload, payload_args = "events", ()
        range_edge, edge_args = "", ()
        timeline_index = ""
        timeline_order = "player, start_us, event_id, anchor_order"
        tail_omit = "AND player NOT IN (SELECT player FROM level_tail)"
        tail_candidates = ""
    if starts:
        marks = ", ".join("?" * len(starts))
        starters = f"""AND player IN (
            SELECT player FROM level_attempt_starts
            JOIN level_attempts ON level_attempts.id=block_id
            WHERE end_us>=? AND start_us<? AND number IN ({marks}))"""
        starters_args = (lower, upper, *(str(number) for number in starts))
    else:
        starters, starters_args = "", ()
    rows = connection.execute(
        f"""WITH candidates AS MATERIALIZED (
                SELECT DISTINCT player FROM level_attempts
                WHERE end_us>=? AND start_us<? AND ({chosen}) AND ({history})
                  {tail_omit} {omit} {starters}
                {tail_candidates}
            ), history AS NOT MATERIALIZED (
                SELECT *, CASE WHEN end_us>=? THEN ({chosen}) ELSE 0 END AS selected
                FROM level_attempts {timeline_index}
                WHERE player IN (SELECT player FROM candidates) AND start_us<? AND ({history})
                  {range_edge}
            )
            SELECT player, session_id, app_version, country, start_us, end_us, event_id,
                   {payload}, selected
            FROM history AS level_attempts
            ORDER BY {timeline_order}""",
        (
            lower,
            upper,
            *chosen_args,
            *history_args,
            *starters_args,
            lower,
            *chosen_args,
            upper,
            *history_args,
            *edge_args,
            *payload_args,
        ),
    )
    if decoded:
        kept = (
            (player, _count_events(list(blocks), lower, upper, reader), None)
            for player, blocks in groupby(rows, key=lambda row: row["player"])
        )
    else:
        kept = (
            (player, list(_expand(blocks, lower, upper)), None)
            for player, blocks in groupby(rows, key=lambda row: row["player"])
        )
    if live is None:
        live = (
            (player, events, None)
            for player, events in _tail_histories(
                connection, tail, start, end, filters, history, history_args, chosen, chosen_args
            )
        )
    players = merge(kept, live, complete, key=lambda item: item[0])
    older = f"""SELECT 1 FROM level_attempts
                WHERE player=? AND end_us<? AND ({history}) LIMIT 1"""
    for player, inputs in groupby(players, key=lambda item: item[0]):
        readbudget.check()
        first, *newer = inputs
        _, events, part = first
        if newer:
            # Exact key ties are possible if an archived ID is delivered again.
            # Keep the live-first order of the full-history reader for those ties.
            events = list(
                merge(newer[0][1], events, key=lambda row: (row["client_ts"], row["event_id"]))
            )
        if part is not None:
            yield player, None, None, False, part
            continue
        earlier = (
            decoded
            and connection.execute(older, (player, lower, *history_args)).fetchone() is not None
        )
        if scope == "first_session" and earlier:
            continue
        counted = journeys.counted_rows(player, events, scope, filters)
        if counted is not None:
            if earlier:
                earlier_players.append(player)
            yield (*counted, earlier, None)


def _older_starts(connection, players, numbers, start, filters):
    """Look up only next-level availability still unanswered by the in-range histories."""
    from . import journeys

    if not players or not numbers:
        return ()
    source = _source("level_attempts", environment=_fixed_environment(connection, "level_attempts"))
    history, args = insights.filter_conditions(journeys._history_filters(filters), source)
    connection.execute("CREATE TEMP TABLE level_earlier (player PRIMARY KEY) WITHOUT ROWID")
    connection.executemany(
        "INSERT INTO level_earlier VALUES (?)", ((player,) for player in players)
    )
    return (
        int(row[0])
        for row in connection.execute(
            f"""SELECT needed.value FROM json_each(?) AS needed
                WHERE EXISTS (
                    SELECT 1 FROM level_attempt_starts
                    JOIN level_attempts ON level_attempts.id=block_id
                    WHERE number=needed.value AND end_us<?
                      AND player IN (SELECT player FROM level_earlier) AND ({history})
                )""",
            (json.dumps([str(number) for number in numbers]), source.bound(start), *args),
        )
    )


def _totals():
    """journeys._LevelSummary, counting each level's group memberships per distinct set.

    Most players share a few membership sets, so this adds one count per player and level
    instead of testing every group. transitions() expands the counts before answering.
    """
    from .journeys import LEVEL_GROUPS, _LevelSummary, group_summary

    class Totals(_LevelSummary):
        def __init__(self):
            super().__init__()
            self.memberships = {}

        def add_groups(self, groups):
            for number, values in groups.items():
                if isinstance(values, dict):
                    values = group_summary(values)
                target = self.memberships.get(number)
                if target is None:
                    target = self.memberships[number] = [Counter(), 0, 0, 0]
                target[0][values[0]] += 1
                target[1] += values[1]
                target[2] += values[2]
                target[3] += values[3]

        def transitions(self):
            for number, (masks, *rest) in self.memberships.items():
                counts = [0] * len(LEVEL_GROUPS)
                for mask, players in masks.items():
                    for index in range(len(LEVEL_GROUPS)):
                        if mask & (1 << index):
                            counts[index] += players
                self.groups[number] = [counts, *rest]
            return super().transitions()

    return Totals()


def dashboard(storage, game_id, start, end, filters, scope, definitions, *, level):
    """The dashboard reducer, fed by kept evidence and live histories of touched players."""
    from . import history, journeys, stories

    with storage.connect(storage.game_path(game_id)) as connection:
        with summaries.reading(connection, lambda: _read_cursor(storage, connection)) as (
            source,
            through,
        ):
            if not through:
                return None
            archived = analytics.archived_fact_id(connection)
            replaced = ()
            if archived:
                if segments := (filters or {}).get("segments"):
                    history.segment_guard(history.boundaries(connection), segments)
                replaced = _replaced_players(connection, through, source.bound(end))
            condition, args = insights.where(start, end, filters, source=source)
            anonymous = connection.execute(
                f"""SELECT count(*) FROM analytics_facts
                    WHERE player IS NULL AND {condition}""",
                args,
            ).fetchone()[0]
            if archived:
                from . import activity

                anonymous = sum(
                    1
                    for _ in readbudget.ticked(
                        activity.session_facts(
                            connection,
                            f"player IS NULL AND {condition}",
                            args,
                            source.time,
                            bounds=(start, end),
                        )
                    )
                )
            reader = journeys._Reader(stories.Labeler(definitions), defer_details=True)
            # The kept interpretations hold when every row was made with this dictionary.
            # Otherwise (an edit not yet re-interpreted) read the retained raw inputs.
            decoded_as = fingerprint(definitions)
            current = not _stale(connection, "level_attempts", decoded_as)
            # For the rare same-receipt redelivery, apply the exact identity
            # rule of the full-history reader, including a moved client time.
            decoded = level is None and current and not replaced
            totals = None if level is not None else _totals()
            groups = {name: [] for name in journeys.LEVEL_GROUPS}
            earlier_players = []
            for player, events, latest, earlier, kept_part in _kept_players(
                connection,
                through,
                start,
                end,
                filters,
                scope,
                reader,
                earlier_players,
                decoded=decoded,
                decoded_as=decoded_as,
                starts=(level, level + 1) if level is not None and current else None,
                replaced=replaced,
            ):
                if kept_part is not None:
                    totals.add(kept_part)
                    continue
                part = journeys.player_levels(
                    player,
                    events,
                    latest,
                    scope,
                    start,
                    reader,
                    details=level is not None,
                    detail_level=level,
                    decoded=decoded,
                    earlier=earlier,
                )
                if totals is None:
                    for name, record in part["groups"].get(level, {}).items():
                        groups[name].append(record)
                else:
                    totals.add(part)
            if totals is None:
                return {"transitions": {level: {"groups": groups}}}
            totals.observed.update(
                _older_starts(
                    connection,
                    earlier_players,
                    [
                        number + 1
                        for number, values in totals.levels.items()
                        if values["started"] and number + 1 not in totals.observed
                    ],
                    start,
                    filters,
                )
            )
            return {
                "levels": totals.levels,
                "transitions": totals.transitions(),
                "features": totals.features,
                "anonymous_events": anonymous,
                "too_many": False,
            }
