"""Levels (`insights/levels`, `/features`, `/players`; journeys.level_progress, level_features,
level_players) from ClickHouse.

journeys._scan_levels decides, player by player and in time order, what each player did on each
level (started, finished, tried, failed, where they quit, whether they came back, which group of
the player lists they fall in). That walk depends on the order of every event of the player's
history and on the game's dictionary, and is the one piece of the Levels page that must not
drift, so it is not rewritten in SQL: ClickHouse supplies the same rows the facts gave it, in the
same order, and journeys.player_levels / _LevelTotals fold them exactly as on SQLite.

Per player: every identified event up to the range end that passes the history filters
(journeys.HISTORY_FILTERS), ordered by (client time, event ID), each marked `selected` when it is
in the range and passes every filter. Players are read in batches (journeys.LEVEL_BATCH × 10), in
player order. The range and history refusals (`MAX_FUNNEL_EVENTS`) are SQLite's.

Read with FINAL: a duplicate event would be a second attempt.
"""

import json

from fastapi import HTTPException

from ... import journeys, stories
from ...insights import MAX_FUNNEL_EVENTS
from ..filters import IDENTIFIED, SESSION, Binder, Scope
from . import exact, rows

BATCH = journeys.LEVEL_BATCH * 10  # players per read


def _scopes(game_id, start, end, filters):
    b = Binder()
    chosen = Scope(b, game_id, start, end, filters)
    history = Scope(
        b,
        game_id,
        None,
        end,
        journeys._history_filters(filters),
        environment=chosen._environment is not None,
    )
    return b, chosen, history


def _players(clickhouse, game_id, start, end, filters, scope):
    """journeys.scanned_players: the players the scan covers, in player order."""
    b, chosen, history = _scopes(game_id, start, end, filters)
    if scope == "first_session":
        query = f"""SELECT events.player AS player FROM {history.from_sql}
            WHERE {history.where} AND {IDENTIFIED}
            GROUP BY player HAVING min(events.client_time) >= {b.time(start)} ORDER BY player"""
    else:
        query = f"""SELECT DISTINCT events.player AS player FROM {chosen.from_sql}
            WHERE {chosen.where} AND {IDENTIFIED} ORDER BY player"""
    return [row[0] for row in clickhouse.read(query, b.values).result_rows]


def _sqlite_value(value):
    """json_extract's answer for a parameter value already read from JSON."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return value


def player_rows(clickhouse, game_id, players, start, end, filters, reader):
    """journeys.player_rows from ClickHouse: (player, rows) in player order, rows as dicts with
    the same keys and values (times as integer microseconds, parameters as JSON text)."""
    for offset in range(0, len(players), BATCH):
        batch = players[offset : offset + BATCH]
        b, chosen, history = _scopes(game_id, start, end, filters)
        found = rows(
            clickhouse,
            f"""SELECT events.player AS player, {SESSION} AS session_id,
                events.event_id AS event_id, events.name AS name,
                toUnixTimestamp64Micro(events.client_time) AS client_ts,
                toUnixTimestamp64Micro(events.server_time) AS server_ts,
                JSONExtractRaw(events.raw, 'params') AS params,
                nullIf(events.app_version, '') AS app_version, events.country AS country,
                toUInt8({chosen.where} AND {IDENTIFIED}) AS selected
            FROM {history.from_sql}
            WHERE {history.where} AND {IDENTIFIED} AND events.player IN {b.texts(batch)}
            ORDER BY events.player, events.client_time, events.event_id""",
            b.values,
        )
        player, events = None, []
        for row in found:
            row["params"] = row["params"] or None
            row["seq"] = _sqlite_value(reader.params(row["params"]).get("seq"))
            if row["player"] != player:
                if events:
                    yield player, events
                player, events = row["player"], []
            events.append(row)
        if events:
            yield player, events


def _scan(clickhouse, storage, game_id, start, end, filters, scope):
    """journeys._scan_levels from ClickHouse (same answer, same refusals)."""
    clickhouse = exact(clickhouse)
    definitions = journeys._definitions(storage, game_id)
    reader = journeys._Reader(stories.Labeler(definitions), defer_details=True)
    totals = journeys._LevelTotals()
    b, chosen, _ = _scopes(game_id, start, end, filters)
    anonymous_events, total = clickhouse.read(
        f"SELECT countIf(NOT {IDENTIFIED}), countIf({IDENTIFIED}) FROM {chosen.from_sql}"
        f" WHERE {chosen.where}",
        b.values,
    ).result_rows[0]
    too_many = total > MAX_FUNNEL_EVENTS
    if too_many and scope != "first_session":
        raise journeys._TooMuch("range")
    players = _players(clickhouse, game_id, start, end, filters, scope)
    kind = "range" if scope == "first_session" else "history"
    found = player_rows(clickhouse, game_id, players, start, end, filters, reader)
    for player, events, latest in journeys._limited(found, kind, scope, filters):
        totals.add(journeys.player_levels(player, events, latest, scope, start, reader))
    return {
        "levels": totals.levels,
        "transitions": totals.transitions(),
        "features": totals.features,
        "anonymous_events": anonymous_events,
        "too_many": too_many,
    }


def _level_scan(clickhouse, storage, game_id, start, end, filters, scope):
    """The scan shared by the table, the features and every player list (cached as on SQLite)."""
    return storage.scans.get(
        storage,
        game_id,
        ("ch-levels", start, end, filters, scope),
        lambda: _scan(clickhouse, storage, game_id, start, end, filters, scope),
    )


def _checked(clickhouse, storage, game_id, start, end, filters, scope, exclude_returners):
    storage.get_game(game_id)
    journeys._check_scope(scope)
    if exclude_returners:
        filters = {**(filters or {}), "exclude_returners": [True]}
    try:
        scan = _level_scan(clickhouse, storage, game_id, start, end, filters, scope)
    except journeys._TooMuch as error:
        message = journeys.TOO_MUCH["range" if scope == "first_session" else error.kind]
        raise HTTPException(400, message) from None
    if scan["too_many"]:
        raise HTTPException(400, journeys.TOO_MUCH["range"])
    return scan


def level_progress(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    """journeys.level_progress from ClickHouse."""
    scan = _checked(clickhouse, storage, game_id, start, end, filters, scope, exclude_returners)
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    return journeys.render_levels(scan, threshold, scope)


def level_features(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    """journeys.level_features from ClickHouse."""
    scan = _checked(clickhouse, storage, game_id, start, end, filters, scope, exclude_returners)
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    return journeys.render_features(scan, threshold, scope)


def level_players(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters,
    level,
    group="total_drop",
    offset=0,
    limit=50,
    sort="exit_at",
    scope="all",
    last_action=None,
    exclude_returners=False,
    cause=None,
    ending=None,
):
    """journeys.level_players from ClickHouse: one page of one level group's players."""
    storage.get_game(game_id)
    if group not in journeys.LEVEL_GROUPS:
        raise HTTPException(400, "Unknown group")
    if sort not in journeys.LEVEL_PLAYER_SORTS:
        raise HTTPException(400, "Unknown sort")
    journeys._check_scope(scope)
    if exclude_returners:
        filters = {**(filters or {}), "exclude_returners": [True]}
    try:
        scan = _level_scan(clickhouse, storage, game_id, start, end, filters, scope)
    except journeys._TooMuch:
        message = journeys.TOO_MUCH["range" if scope == "first_session" else "history"]
        raise HTTPException(400, message) from None
    groups = (
        scan["transitions"]
        .get(level, {})
        .get("groups", {name: [] for name in journeys.LEVEL_GROUPS})
    )
    return journeys.players_in_group(
        groups,
        level,
        group,
        offset,
        limit,
        sort,
        last_action,
        cause,
        ending,
        reader=journeys._Reader(stories.Labeler(journeys._definitions(storage, game_id))),
    )
