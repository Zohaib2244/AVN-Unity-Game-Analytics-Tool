"""Levels table, features and player lists from ClickHouse."""

import json
from collections import Counter
from itertools import groupby

from fastapi import HTTPException

from ... import journeys, session_state, stories
from .. import levels as event_levels
from ..filters import IDENTIFIED, Binder, micros
from . import exact, rows
from . import level_progress_sql as sql

BATCH = journeys.LEVEL_BATCH * 10  # players per read


def _sqlite_value(value):
    """json_extract's answer for a parameter value already read from JSON."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return value


def _run(reader, events, event_id):
    """Build captions from one exit run and its following launch window."""
    pairs = [
        (row, reader.level(row["name"], row["params"], row["app_version"])[1]) for row in events
    ]
    index = next(index for index, row in enumerate(events) if row["event_id"] == event_id)
    return pairs, index, journeys._session_runs(pairs, reader.labeler)


_ENTRY_HISTORY = {
    "returning": "Earlier activity recorded; outside the previous start cohort",
    "missing_history": "Earlier level history unavailable; install or upgrade is unknown",
}


def _exit_record(player, found, detail, reader, group):
    (event_id, at), first_id, (last, version, country), last_sid, start_version, *counts = detail
    tries, fails, completed, continued, entry = counts
    latest = {"client_ts": micros(last), "session_id": last_sid or None}
    primary, first = [], []
    state = session_state.SessionState()
    before = None
    for r in found:
        name = r["name"]
        row = {
            "name": name,
            "event_id": r["eid"],
            "params": r["params"] or None,
            "client_ts": micros(r["t"]),
            "server_ts": micros(r["received"]),
            "seq": _sqlite_value(json.loads(r["seq"])) if r["seq"] else None,
            "session_id": r["sid"] or None,
            "app_version": r["version"] or None,
        }
        if r["exit_run"] or r["exit_follow"]:
            primary.append(row)
        if r["first_run"] or r["first_follow"]:
            first.append(row)
        if r["before_run"]:
            before = row
        if r["duration"]:
            params = reader.params(row["params"]) if name in session_state.WATCHED else None
            state.add(name, row["client_ts"], row["server_ts"], row["seq"], params)

    if not any(row["event_id"] == event_id for row in primary):
        return None  # The event was deleted after the group was counted.
    events, index, runs = _run(reader, primary, event_id)
    last_event = journeys._last_event(events, index, reader, runs)
    exit_row = events[index][0]
    if before and before["session_id"] == exit_row["session_id"] and last_event["after"] is None:
        _, _, run_event = runs.run(index)
        after = events[max(index, run_event if run_event is not None else index)][0]
        last_event["gap"] = round(max(0.0, journeys._moment(after) - journeys._moment(before)), 1)
        last_event["after"] = reader.detail("text", before)
    record = {
        "player": player,
        "completed": bool(completed),
        "tries": tries,
        "fails": fails,
        "exit_at": journeys._time_text(micros(at)),
        "exit_event": event_id,
        **journeys._ending(events, index, latest, reader, runs),
        "next_action": journeys._next_action(events, index, reader, runs),
        "last_event": last_event,
        "session_seconds": round(state.seconds, 1),
        "last_seen": journeys._time_text(latest["client_ts"]),
        "came_back": latest["client_ts"] > exit_row["client_ts"]
        and latest["session_id"] != exit_row["session_id"],
        "app_version": version or None,
        "start_version": start_version or None,
        "country": country,
        "history": _ENTRY_HISTORY.get(entry, "Observed start"),
    }
    if entry and group not in _ENTRY_HISTORY:
        record["entry_context"] = entry
    if first_id and any(row["event_id"] == first_id for row in first):
        events, index, runs = _run(reader, first, first_id)
        record.update(
            journeys._first_exit(events, runs.end(index), [index], latest, reader, runs),
            passed=bool(completed),
            reached_next=bool(continued),
        )
    return record


def _exit_records(clickhouse, game_id, end, filters, scope, members, reader, group):
    players = list(members)
    for offset in range(0, len(players), BATCH):
        batch = players[offset : offset + BATCH]
        exits = [(player, members[player][0][0], members[player][1]) for player in batch]
        b = Binder()
        found = rows(
            clickhouse, sql.exit_rows_sql(b, game_id, end, filters, scope, exits), b.values
        )
        if not found:
            continue
        # Seek these IDs separately so the ordered history pass never carries the raw column.
        b = Binder()
        query = f"""SELECT event_id,
                           if(event_id IN {b.texts([r["eid"] for r in found if r["needs_params"]])},
                              JSONExtractRaw(raw, 'params'), ''),
                           JSONExtractRaw(raw, 'params', 'seq')
                    FROM events
                    PREWHERE game_id = {b.game(game_id)}
                         AND event_id IN {b.texts([r["eid"] for r in found])}
                    WHERE client_time < {b.time(end)}"""
        payloads = {
            eid: (params, seq) for eid, params, seq in clickhouse.read(query, b.values).result_rows
        }
        for row in found:
            row["params"], row["seq"] = payloads.get(row["eid"], ("", ""))
        for player, events in groupby(found, key=lambda row: row["player"]):
            if record := _exit_record(player, events, members[player], reader, group):
                yield record


def _inputs(clickhouse, storage, game_id, scope, filters, exclude_returners):
    storage.get_game(game_id)
    journeys._check_scope(scope)
    definitions = journeys._definitions(storage, game_id)
    # Retries do not change the distinct event names.
    verbs = event_levels.name_verbs(event_levels.event_names(clickhouse, game_id))
    clickhouse = exact(clickhouse)
    if exclude_returners:
        filters = {**(filters or {}), "exclude_returners": [True]}
    return clickhouse, definitions, verbs, filters


def _table(clickhouse, game_id, start, end, filters, scope, definitions, verbs):
    b = Binder()
    moment = event_levels.moment_sql(b, definitions, verbs)
    source = sql.classified(b, game_id, start, end, filters, scope, moment)
    found = rows(clickhouse, sql.table_sql(source), b.values, spill_sort=True)
    observed = {r["level"] for r in found if r["observed"]}
    counts = {r["level"]: r["group_started"] for r in found}
    transitions, levels = {}, {}
    for r in found:
        number = r["level"]
        groups = {key: r[f"group_{key}"] for key in journeys.LEVEL_GROUPS}
        started, failed = groups["started"], groups["failed"]
        available = bool(started) and number + 1 in observed
        if not started:
            continue
        transitions[number] = {
            "summary": {
                **groups,
                "next_level": number + 1,
                "available": available,
                "drop_percent": round(100 * groups["total_drop"] / started, 1)
                if available
                else None,
                "fail_drop_percent": round(100 * groups["failed_left"] / failed, 1)
                if available and failed
                else None,
                "matched_completed": r["matched_completed"],
                "entrants": groups["returning"] + groups["missing_history"],
                "starters_returning": r["starters_returning"],
                "starters_missing_history": r["starters_missing_history"],
                "net_change": counts.get(number + 1, 0) - started if available else None,
            }
        }
        levels[number] = {
            "started": started,
            "completed": r["observed_completed"],
            "attempts": r["total_attempts"],
            "fails": r["total_fails"],
            "restarts": r["total_restarts"],
            "quit": r["quit"],
            "seconds": [],
            "median_seconds": r["median_seconds"],
            "p90_seconds": r["p90_seconds"],
            "powerups": Counter(),
            "other": Counter(),
        }
    if levels:
        b = Binder()
        query = sql.labels_sql(
            b,
            game_id,
            start,
            end,
            filters,
            scope,
            event_levels.moment_sql(b, definitions, verbs),
            sorted(levels),
            definitions,
        )
        reader = journeys._Reader(stories.Labeler(definitions))
        for r in rows(clickhouse, query, b.values, spill_sort=True):
            name = r["name"]
            bucket = "powerups" if journeys._powerup_name(name) else "other"
            params = {key: json.loads(value) for key, value in r["label_params"]}
            label = reader.label_of(name, params, r["version"] or None)
            levels[r["number"]][bucket][label] += r["count"]
    b = Binder()
    chosen, _ = sql.scopes(b, game_id, start, end, filters)
    anonymous = clickhouse.read(
        f"SELECT count() FROM {chosen.from_sql} WHERE {chosen.where} AND NOT {IDENTIFIED}",
        b.values,
    ).result_rows[0][0]
    return {"levels": levels, "transitions": transitions, "anonymous_events": anonymous}


def level_progress(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    """journeys.level_progress from ClickHouse."""
    clickhouse, definitions, verbs, filters = _inputs(
        clickhouse, storage, game_id, scope, filters, exclude_returners
    )
    scan = _table(clickhouse, game_id, start, end, filters, scope, definitions, verbs)
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    return journeys.render_levels(scan, threshold, scope)


def level_features(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    """journeys.level_features from ClickHouse."""
    clickhouse, definitions, verbs, filters = _inputs(
        clickhouse, storage, game_id, scope, filters, exclude_returners
    )
    b = Binder()
    moment = event_levels.moment_sql(b, definitions, verbs)
    source = sql.classified(b, game_id, start, end, filters, scope, moment, features=True)
    features, observed = {}, set()
    query = clickhouse.read(sql.features_sql(source), b.values, spill_sort=True)
    for number, key, *counts, _ in query.result_rows:
        if key:
            features.setdefault(number, {})[key] = counts
        else:
            observed.add(number)
    # An observed next start can be outside the selection.
    transitions = {n: {"summary": {"available": n + 1 in observed}} for n in features}
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    return journeys.render_features(
        {"features": features, "transitions": transitions}, threshold, scope
    )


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
    if group not in journeys.LEVEL_GROUPS:
        raise HTTPException(400, "Unknown group")
    if sort not in journeys.LEVEL_PLAYER_SORTS:
        raise HTTPException(400, "Unknown sort")
    clickhouse, definitions, verbs, filters = _inputs(
        clickhouse, storage, game_id, scope, filters, exclude_returners
    )
    b = Binder()
    moment = event_levels.moment_sql(b, definitions, verbs)
    source = sql.classified(b, game_id, start, end, filters, scope, moment, details=True)
    counts = dict.fromkeys(journeys.LEVEL_GROUPS, 0)
    details = {}
    for player, memberships, member, detail in clickhouse.read(
        sql.members_sql(b, source, level, group), b.values, spill_sort=True
    ).result_rows:
        for membership in memberships:
            counts[membership] += 1
        if member:
            details[player] = detail
    reader = journeys._Reader(stories.Labeler(definitions), defer_details=True)
    members = list(_exit_records(clickhouse, game_id, end, filters, scope, details, reader, group))
    return journeys.players_in_group(
        {group: members},
        level,
        group,
        offset,
        limit,
        sort,
        last_action,
        cause,
        ending,
        reader=reader,
        counts=counts,
    )
