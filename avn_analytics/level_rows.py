"""Kept level evidence for the Levels dashboard replay.

The dashboard can map any event to a level moment, and can use any visible event to describe
a session ending. Keep those inputs grouped by player and level start, with continuation
blocks at UTC hour and envelope boundaries and every MAX_BLOCK_EVENTS events. Grouping is a
storage decision: the reader applies the current dictionary and may join or split those
blocks into different attempts.

A late fact rebuilds its player's touched hour from the facts available at the new cursor.
No other hour needs rewriting: attempt matching and session endings are resolved when read.

Count-only reads may use each block's interpretation (level moments, captions) made with the
game's dictionary when it was kept. Every row carries that dictionary's fingerprint, and a read
uses the interpretations only when all rows match the dictionary it reads with; otherwise it
interprets the original parameters itself. After a dictionary change the worker re-interprets
the kept blocks one player at a time (redecode_step), so the fast path comes back without a
rebuild and no answer ever depends on an older dictionary.

The worker keeps up only when the backlog passes CATCH_UP_ROWS (reads add the newer facts
live); a read falls back to the original path when the cursor is more than MAX_BEHIND facts
behind, so a stalled summary never makes a read replay an unbounded tail.
"""

import hashlib
import json
import zlib
from collections import Counter, defaultdict
from dataclasses import replace
from heapq import merge
from itertools import groupby

from . import analytics, insights, readbudget, summaries

VERSION = 10
ENVELOPE = ("session_id", "app_version", "build", "country", "platform", "environment")
_MIN_TIME = analytics.bound_us("0001-01-01")
HOUR_US = 3_600_000_000
# Smaller id spans for the Python reducer than for the SQL-only counters.
CHUNK_ROWS = 1500
MAX_PART_BLOCKS = 96
REDECODE_BLOCKS = 500  # blocks re-interpreted in one write transaction
# A late fact rewrites its hour from the block before it: bounding a block bounds that work.
MAX_BLOCK_EVENTS = 512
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
    session_id, app_version, build, country, platform, environment,
    level_number, level_name, state, attempt_id, attempt,
    -- Small columns first: a read of compact or observed stops before the large ones.
    decoded_as TEXT NOT NULL,
    observed TEXT NOT NULL,
    compact BLOB NOT NULL,  -- zlib-compressed JSON (_unzip)
    events BLOB NOT NULL  -- the original events, zlib-compressed JSON (_unzip)
);
CREATE UNIQUE INDEX level_attempts_key ON level_attempts(player, start_us, event_id);
-- Both carry the envelope, so filtering blocks by range and dimensions skips the large rows.
CREATE INDEX level_attempts_time ON level_attempts(
    end_us, start_us, session_id, app_version, build, country, platform, environment
);
CREATE INDEX level_attempts_hour ON level_attempts(
    player, hour, session_id, app_version, build, country, platform, environment
);
CREATE INDEX level_attempts_decoding ON level_attempts(decoded_as, player);
CREATE TABLE level_player_parts (
    player PRIMARY KEY NOT NULL,
    first_us INTEGER NOT NULL,
    last_us INTEGER NOT NULL,
    part BLOB NOT NULL,  -- zlib-compressed JSON
    decoded_as TEXT NOT NULL
) WITHOUT ROWID;
"""


def _blocks(rows, reader):
    """Group a time-ordered stream on raw level starts and changes of envelope.

    Other facts (including runs before a start) supply first/last activity, between-level
    actions and new dictionary mappings. Do not bind them to an interpreted level here.
    """
    from .journeys import _level_inputs

    envelope, anchor, events, decoded = None, None, [], []
    for _, row, params, moment, _ in _level_inputs(rows, reader, every_row=True):
        next_envelope = tuple(row[key] for key in ENVELOPE)
        started = moment and moment[0] in ("started", "restarted")
        full = len(events) >= MAX_BLOCK_EVENTS
        if events and (started or full or next_envelope != envelope):
            yield anchor, envelope, events, decoded
            events, decoded = [], []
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
            ]
        )
        decoded.append(
            _decoded(row["client_us"], row["name"], row["app_version"], params, moment, reader)
        )
    if events:
        yield anchor, envelope, events, decoded


def _decoded(client, name, version, params, moment, reader):
    """One event as count-only reads need it: its level moment, feature or caption counts."""
    from .journeys import FEATURE_NAMES, _other_progress

    feature = params if name in FEATURE_NAMES or moment and moment[0] == "failed" else None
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
    """Collapse runs which have neither a level moment nor a level feature.

    For whole blocks, those runs affect count-only reads through their first timestamp,
    one last-action reset, and their ordered caption counts. The previous or next session
    is still visible (a block has one envelope). Edge blocks keep the individual times.
    """
    from .journeys import FEATURE_NAMES, NOT_AN_ACTION

    def ordinary(item):
        return item[2] is None and item[1] not in FEATURE_NAMES

    def caption_run(items):
        client, name, _, _, other = next(items)
        counts = Counter([other]) if other else Counter()
        for _, event, _, _, other in items:
            if event not in NOT_AN_ACTION:
                name = event
            if other is not None:
                counts[other] += 1
        return [client, name, None, None, [[*key, count] for key, count in counts.items()]]

    packed, observed = [], set()
    for generic, items in groupby(decoded, key=ordinary):
        if not generic:
            for client, name, moment, params, other in items:
                packed.append([client, name, moment, params, [[*other, 1]] if other else []])
                if moment and moment[0] in ("started", "restarted"):
                    observed.add(moment[1])
            continue
        packed.append(caption_run(items))
    return packed, list(observed)


def _block_values(player, hour, blocks, decoded_as):
    def pack(values):
        return json.dumps(values, separators=(",", ":"))

    for anchor, envelope, events, decoded in blocks:
        compact, observed = _compact(decoded)
        yield (
            player,
            hour,
            anchor["client_us"],
            events[-1][0],
            anchor["event_id"],
            *envelope,
            anchor["level_number"],
            anchor["level_name"],
            anchor["state"],
            anchor["attempt_id"],
            anchor["attempt"],
            decoded_as,
            pack(observed),
            _zip(compact),
            _zip(events),
        )


def _zip(values):
    return zlib.compress(json.dumps(values, separators=(",", ":")).encode(), 4)


def _unzip(value):
    return json.loads(zlib.decompress(value))


BLOCK_COLUMNS = (
    "player, hour, start_us, end_us, event_id, "
    + ", ".join(ENVELOPE)
    + ", level_number, level_name, state, attempt_id, attempt"
    + ", decoded_as, observed, compact, events"
)


def _archived_inputs(connection, block):
    """The archive marker chooses only absent facts from a kept block."""
    items = _unzip(block["events"])
    marks = ",".join("?" * len(items))
    live = {
        tuple(row)
        for row in connection.execute(
            f"SELECT event_id, server_us FROM main.analytics_facts WHERE event_id IN ({marks})",
            [item[2] for item in items],
        )
    }
    envelope = {key: block[key] for key in ENVELOPE}
    for client, server, key, name, params, seq in items:
        if (key, server) not in live:
            yield {
                **envelope,
                "client_us": client,
                "server_us": server,
                "event_id": key,
                "name": name,
                "params": params,
                "seq": seq,
            }


def _archived_suffix(connection, player, hour, first):
    from .archive_rebuild import overlay

    if not analytics.archived_fact_id(connection) or overlay(connection):
        return []
    rows = []
    for block in connection.execute(
        """SELECT * FROM level_attempts
           WHERE player=? AND hour=? AND (start_us, event_id)>=(?, ?)
           ORDER BY start_us, event_id""",
        (player, hour, *first),
    ):
        for row in _archived_inputs(connection, block):
            params = json.loads(row["params"] or "{}")
            row.update(
                {
                    column: params.get(key)
                    for column, key in (
                        ("level_number", "LEVEL_NUMBER"),
                        ("level_name", "LEVEL_NAME"),
                        ("state", "STATE"),
                        ("attempt_id", "ATTEMPT_ID"),
                        ("attempt", "ATTEMPT"),
                    )
                }
            )
            rows.append(row)
    return rows


def _add(connection, low, high):
    from . import journeys, stories

    # Text/irregular time games fall back. Do not try to partition their events as integers.
    if insights.facts_source(connection) != insights.FACTS:
        return
    changed = defaultdict(dict)
    for player, client_us, event_id in connection.execute(
        """SELECT player, client_us, event_id FROM analytics_facts WHERE id>? AND id<=?
           AND player IS NOT NULL AND client_us>=?""",
        (low, high, _MIN_TIME),
    ):
        hour = client_us // HOUR_US * HOUR_US
        key = (client_us, event_id)
        hours = changed[player]
        hours[hour] = min(key, hours.get(hour, key))
    definitions = _dictionary(connection)
    decoded_as = fingerprint(definitions)
    reader = journeys._Reader(stories.Labeler(definitions))
    for player, hours in changed.items():
        for hour, earliest in hours.items():
            # A new start may split the block containing it. Start at the nearest prior
            # anchor so its retained prefix stays attached to the old attempt. The forced
            # hour boundary makes later hours independent of this rewrite.
            anchor = connection.execute(
                """SELECT start_us, event_id FROM level_attempts
                   WHERE player=? AND hour=? AND (start_us, event_id)<(?, ?)
                   ORDER BY start_us DESC, event_id DESC LIMIT 1""",
                (player, hour, *earliest),
            ).fetchone()
            first = tuple(anchor) if anchor else (max(hour, _MIN_TIME), "")
            archived = _archived_suffix(connection, player, hour, first)
            connection.execute(
                """DELETE FROM level_attempts
                   WHERE player=? AND hour=? AND (start_us, event_id)>=(?, ?)""",
                (player, hour, *first),
            )
            rows = connection.execute(
                f"""SELECT client_us, server_us, event_id, name, params, {", ".join(ENVELOPE)},
                           json_extract(params, '$.seq') AS seq,
                           json_extract(params, '$.LEVEL_NUMBER') AS level_number,
                           json_extract(params, '$.LEVEL_NAME') AS level_name,
                           json_extract(params, '$.STATE') AS state,
                           json_extract(params, '$.ATTEMPT_ID') AS attempt_id,
                           json_extract(params, '$.ATTEMPT') AS attempt
                    FROM analytics_facts WHERE player=? AND (client_us, event_id)>=(?, ?)
                      AND client_us<?
                      AND id<=? ORDER BY client_us, event_id""",
                (player, *first, hour + HOUR_US, high),
            )
            if archived:
                rows = merge(archived, rows, key=lambda row: (row["client_us"], row["event_id"]))
            connection.executemany(
                f"""INSERT INTO level_attempts ({BLOCK_COLUMNS})
                    VALUES ({", ".join("?" * len(BLOCK_COLUMNS.split(",")))})""",
                _block_values(player, hour, _blocks(rows, reader), decoded_as),
            )
        _keep_complete_part(connection, player, reader, decoded_as)


SUMMARY = summaries.Summary(
    "level_attempts",
    VERSION,
    ("level_attempts", "level_player_parts"),
    DDL,
    _add,
    setting="level_rollup",
    job="Keeping level attempts",
    chunk_rows=CHUNK_ROWS,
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
            "DELETE FROM level_player_parts WHERE decoded_as<? OR decoded_as>?",
            (decoded_as, decoded_as),
        )
        return True
    player = found[0]
    reader = journeys._Reader(stories.Labeler(definitions))
    blocks = connection.execute(
        """SELECT start_us, event_id, app_version, events FROM level_attempts
           WHERE player=? AND (decoded_as<? OR decoded_as>?) LIMIT ?""",
        (player, decoded_as, decoded_as, limit),
    ).fetchall()
    for block in blocks:
        version = block["app_version"]
        decoded = []
        for client, _, _, name, raw, _ in _unzip(block["events"]):
            params, moment = reader.level(name, raw, version)
            decoded.append(_decoded(client, name, version, params, moment, reader))
        compact, observed = _compact(decoded)
        connection.execute(
            """UPDATE level_attempts SET compact=?, observed=?, decoded_as=?
               WHERE player=? AND start_us=? AND event_id=?""",
            (
                _zip(compact),
                json.dumps(observed, separators=(",", ":")),
                decoded_as,
                player,
                block["start_us"],
                block["event_id"],
            ),
        )
    if len(blocks) < limit:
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
        # Every player with a newer fact is replayed whole: past this, read the original way.
        through = None
    return source, through


def _expand(blocks, start, end):
    """Expand only this player's kept blocks inside the read snapshot."""
    for block in blocks:
        selected = block["selected"]
        session, version, country = block["session_id"], block["app_version"], block["country"]
        for client, server, event_id, name, params, seq in _unzip(block["events"]):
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


def _expand_decoded(block, start, end, reader):
    """The kept interpretation of a block inside the range, for count-only reads.

    A block crossing a range edge holds its original events (payload "events"); interpret
    them here with the same dictionary, event by event, so the edge can split them.
    """
    selected = block["selected"]
    session, version = block["session_id"], block["app_version"]
    whole = start <= block["start_us"] and block["end_us"] < end
    if whole:
        items = _unzip(block["events"])
    else:
        items = [
            _decoded(client, name, version, *reader.level(name, raw, version), reader)
            for client, _, _, name, raw, _ in _unzip(block["events"])
        ]
    for client, name, moment, params, other in items:
        if client >= end:
            break
        yield {
            "client_ts": client,
            "name": name,
            "session_id": session,
            "app_version": version,
            "selected": selected and client >= start,
            "level_input": (params, moment),
            "other": other if whole else ([(*other, 1)] if other else []),
        }


def _keep_complete_part(connection, player, reader, decoded_as):
    """Keep a compact contribution usable when all of a small player's history is selected.

    This reduces the kept blocks, without fetching their older facts. A player with a
    longer history uses the range reducer directly.
    """
    from .journeys import group_summary, player_levels

    blocks = connection.execute(
        """SELECT session_id, app_version, start_us, end_us, compact AS events, 1 AS selected,
                  decoded_as
           FROM level_attempts WHERE player=? ORDER BY start_us, event_id LIMIT ?""",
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
    events = [row for block in blocks for row in _expand_decoded(block, first, last + 1, reader)]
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
    connection.execute(
        f"""CREATE TEMP TABLE level_complete AS
            SELECT player FROM level_attempts
            WHERE player IN (SELECT player FROM level_player_parts
                             WHERE first_us>=? AND last_us<? AND decoded_as=?)
              AND player NOT IN (SELECT player FROM level_tail)
            GROUP BY player HAVING count(*)=count(*) FILTER (WHERE {chosen})""",
        (start, end, decoded_as, *args),
    )
    records = connection.execute(
        """SELECT player, part FROM level_player_parts
           WHERE player IN (SELECT player FROM level_complete) ORDER BY player"""
    )
    return ((player, None, False, (), False, _unpack_part(raw)) for player, raw in records)


def _unpack_part(raw):
    part = _unzip(raw)
    for key in ("progress", "groups", "features"):
        part[key] = {int(number): value for number, value in part[key].items()}
    return part


def _kept_group(blocks, lower, upper, scope, decoded, reader):
    if not decoded:
        return list(_expand(blocks, lower, upper)), False, ()
    events, earlier, observed = [], False, set()
    for block in blocks:
        if scope == "first_session" and block["start_us"] < lower:
            return [], False, ()
        if block["end_us"] < lower:
            # Counts need only the earlier starts and evidence of earlier activity.
            # The suffix of a selected start begins at or after the range boundary.
            earlier = True
            observed.update(json.loads(block["observed"]))
        else:
            events.extend(_expand_decoded(block, lower, upper, reader))
    return events, earlier, observed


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
            ORDER BY player, start_us, event_id""",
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


def _kept_players(
    connection, through, start, end, filters, scope, reader, *, decoded, decoded_as, starts=None
):
    """(player, events, latest, earlier, observed, decoded, part) for the reducer, by player.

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
    chosen, chosen_args = insights.filter_conditions(filters, source)
    history, history_args = insights.filter_conditions(journeys._history_filters(filters), source)
    lower, upper = source.bound(start), source.bound(end)
    # On ids alone: DISTINCT or ORDER BY here would walk the player index instead.
    tail = sorted(
        {
            row[0]
            for row in connection.execute(
                """SELECT player FROM analytics_facts
                   WHERE id>? AND +client_us<? AND player IS NOT NULL""",
                (through, upper),
            )
        }
    )
    connection.execute("CREATE TEMP TABLE level_tail (player PRIMARY KEY) WITHOUT ROWID")
    connection.executemany("INSERT INTO level_tail VALUES (?)", ((player,) for player in tail))
    complete = ()
    if decoded and scope == "all" and not (filters or {}).get("exclude_returners"):
        complete = _complete_parts(connection, lower, upper, chosen, chosen_args, decoded_as)
        omit = "AND player NOT IN (SELECT player FROM level_complete)"
    else:
        omit = ""
    if decoded:
        payload = """CASE WHEN end_us < ? THEN NULL
                          WHEN start_us >= ? AND end_us < ? THEN compact
                          ELSE events END AS events, observed"""
        payload_args = (lower, lower, upper)
    else:
        payload, payload_args = "events", ()
    if starts:
        marks = ", ".join("?" * len(starts))
        starters = f"""AND player IN (
            SELECT player FROM level_attempts WHERE end_us>=? AND start_us<?
              AND EXISTS (SELECT 1 FROM json_each(observed) WHERE value IN ({marks})))"""
        starters_args = (lower, upper, *starts)
    else:
        starters, starters_args = "", ()
    rows = connection.execute(
        f"""WITH candidates AS MATERIALIZED (
                SELECT DISTINCT player FROM level_attempts
                WHERE end_us>=? AND start_us<? AND ({chosen}) AND ({history})
                  AND player NOT IN (SELECT player FROM level_tail)
                  {omit} {starters}
            )
            SELECT player, session_id, app_version, country, start_us, end_us, {payload},
                   CASE WHEN end_us>=? THEN ({chosen}) ELSE 0 END AS selected
            FROM level_attempts
            WHERE player IN (SELECT player FROM candidates) AND start_us<? AND ({history})
            ORDER BY player, start_us, event_id""",
        (
            lower,
            upper,
            *chosen_args,
            *history_args,
            *starters_args,
            *payload_args,
            lower,
            *chosen_args,
            upper,
            *history_args,
        ),
    )
    kept = (
        (player, *_kept_group(blocks, lower, upper, scope, decoded, reader), decoded, None)
        for player, blocks in groupby(rows, key=lambda row: row["player"])
    )
    live = (
        (player, events, False, (), False, None)
        for player, events in _tail_histories(
            connection, tail, start, end, filters, history, history_args, chosen, chosen_args
        )
    )
    for player, events, earlier, observed, player_decoded, part in merge(
        kept, live, complete, key=lambda item: item[0]
    ):
        readbudget.check()
        if part is not None:
            yield player, None, None, earlier, observed, player_decoded, part
            continue
        counted = journeys.counted_rows(player, events, scope, filters)
        if counted is not None:
            yield (*counted, earlier, observed, player_decoded, None)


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
    from . import journeys, stories

    with storage.connect(storage.game_path(game_id)) as connection:
        with summaries.reading(connection, lambda: _read_cursor(storage, connection)) as (
            source,
            through,
        ):
            if not through:
                return None
            condition, args = insights.where(start, end, filters, source=source)
            anonymous = connection.execute(
                f"""SELECT count(*) FROM analytics_facts
                    WHERE player IS NULL AND {condition}""",
                args,
            ).fetchone()[0]
            if analytics.archived_fact_id(connection):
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
            decoded = level is None and current
            totals = None if level is not None else _totals()
            groups = {name: [] for name in journeys.LEVEL_GROUPS}
            for (
                player,
                events,
                latest,
                earlier,
                observed,
                player_decoded,
                kept_part,
            ) in _kept_players(
                connection,
                through,
                start,
                end,
                filters,
                scope,
                reader,
                decoded=decoded,
                decoded_as=decoded_as,
                starts=(level, level + 1) if level is not None and current else None,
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
                    decoded=player_decoded,
                    earlier=earlier,
                    earlier_starts=observed,
                )
                if totals is None:
                    for name, record in part["groups"].get(level, {}).items():
                        groups[name].append(record)
                else:
                    totals.add(part)
            if totals is None:
                return {"transitions": {level: {"groups": groups}}}
            return {
                "levels": totals.levels,
                "transitions": totals.transitions(),
                "features": totals.features,
                "anonymous_events": anonymous,
                "too_many": False,
            }
