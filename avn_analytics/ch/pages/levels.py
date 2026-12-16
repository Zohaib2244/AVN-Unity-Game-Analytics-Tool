"""Levels table, features and player lists from ClickHouse."""

import contextvars
import hashlib
import json
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
from typing import Literal

from fastapi import HTTPException

from ... import journeys, level_tail, session_state, stories
from .. import levels as event_levels
from ..filters import IDENTIFIED, Binder, Scope, micros
from . import exact, loose, rows
from . import level_progress_sql as sql

BATCH = journeys.LEVEL_BATCH * 10  # players per read
# ClickHouse takes a large bound value as an HTML form field of at most 128 KiB
# (http_max_field_value_size, which the read-only user cannot raise): lists of players and event
# IDs are sent in parts of at most this many bytes.
FIELD_BYTES = 100_000
LevelSort = Literal["level", "drop", "failquit", "completion", "tries", "time"]
LevelView = Literal["table", "summary", "position"]
PAGE_SIZE = 100
MAX_PAGE_SIZE = 200
# The Levels reads sort each player's whole history (every window is per player): on a synthetic
# SDK-shaped game they peak at 450-550 bytes per history event. A game is read in buckets of
# players with at most query_memory / ROW_BYTES events each, so a bucket peaks near half the cap.
ROW_BYTES = 1200
# The row fields journeys.render_levels fills from the label read (the top power-ups and other
# events per level). The website shows none of them, so its requests skip that read.
LABEL_FIELDS = ("powerups", "top_powerups", "other_events", "top_other")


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


def _sized(items, cost):
    """Split items so each chunk's bound values stay under FIELD_BYTES."""
    chunk, used = [], 0
    for item in items:
        size = cost(item)
        if chunk and used + size > FIELD_BYTES:
            yield chunk
            chunk, used = [], 0
        chunk.append(item)
        used += size
    if chunk:
        yield chunk


def _text_bytes(*texts):
    """A bound value's size in the request: its UTF-8 bytes plus quotes and separators."""
    return sum(len((text or "").encode()) + 4 for text in texts)


def _exit_records(clickhouse, game_id, end, filters, scope, members, reader, group):
    players = list(members)
    exits = [(player, members[player][0][0], members[player][1]) for player in players]
    for offset in range(0, len(exits), BATCH):
        for batch in _sized(exits[offset : offset + BATCH], lambda seed: _text_bytes(*seed)):
            yield from _batch_records(
                clickhouse, game_id, end, filters, scope, members, reader, group, batch
            )


def _batch_records(clickhouse, game_id, end, filters, scope, members, reader, group, exits):
    b = Binder()
    found = rows(clickhouse, sql.exit_rows_sql(b, game_id, end, filters, scope, exits), b.values)
    # Seek these IDs separately so the ordered history pass never carries the raw column. Rows
    # come in player order, so each part's players are a range of the sorting key.
    payloads = {}
    for chunk in _sized(found, lambda row: _text_bytes(row["eid"])):
        b = Binder()
        query = f"""SELECT event_id,
                           if(event_id IN {b.texts([r["eid"] for r in chunk if r["needs_params"]])},
                              JSONExtractRaw(raw, 'params'), ''),
                           JSONExtractRaw(raw, 'params', 'seq')
                    FROM events
                    PREWHERE game_id = {b.game(game_id)}
                         AND player BETWEEN {b.text(chunk[0]["player"])}
                                        AND {b.text(chunk[-1]["player"])}
                         AND event_id IN {b.texts([r["eid"] for r in chunk])}
                    WHERE client_time < {b.time(end)}"""
        payloads.update(
            (eid, (params, seq))
            for eid, params, seq in clickhouse.read(query, b.values).result_rows
        )
    for row in found:
        row["params"], row["seq"] = payloads.get(row["eid"], ("", ""))
    for player, events in groupby(found, key=lambda row: row["player"]):
        if record := _exit_record(player, events, members[player], reader, group):
            yield record


def player_ranges(clickhouse, game_id, end):
    """Contiguous ranges of players, (low, high) with None for an open end, each holding about
    query_memory / ROW_BYTES of the game's events before `end` (more only by the events of the
    player who fills it: one player's history is never split): one range for most games.

    Every Levels window is per player, so each range is read on its own and the answers merged;
    memory then depends on the range size, not the game's. Ranges, not hashes, because the
    player is in the events sorting key: each range's read skips the others' granules."""
    clickhouse = loose(clickhouse)  # sizes only: a duplicate event changes nothing that matters
    per = max(1, clickhouse._settings.query_memory // ROW_BYTES)
    b = Binder()
    history = Scope(b, game_id, None, end)
    where = f"{history.where} AND {IDENTIFIED}"
    (events,) = clickhouse.read(f"SELECT count() FROM events WHERE {where}", b.values).result_rows[
        0
    ]
    if events <= per:
        return [(None, None)]
    lows = [
        low
        for (low,) in clickhouse.read(
            f"""SELECT min(player) AS low FROM (
                    SELECT player, sum(events) OVER (ORDER BY player ROWS UNBOUNDED PRECEDING)
                               - events AS before
                    FROM (SELECT events.player AS player, count() AS events FROM events
                          WHERE {where} GROUP BY player)
                ) GROUP BY intDiv(before, {b.integer(per)}) ORDER BY low""",
            b.values,
            spill_sort=True,
        ).result_rows
    ]
    bounds = [None, *lows[1:], None]
    return list(zip(bounds, bounds[1:], strict=False))


def _merge_counts(found):
    """level -> the table counts, from the rows of every bucket (sql.table_sql)."""
    merged = {}
    for row in found:
        level = row["level"]
        if level not in merged:
            merged[level] = {**row, "seconds": [row["seconds"]]}
            continue
        total = merged[level]
        for key, value in row.items():
            if key == "seconds":
                total[key].append(value)
            elif key != "level":
                total[key] += value
    for row in merged.values():
        ordered = sorted(value for part in row.pop("seconds") for value in part)
        n = len(ordered)
        # As SQL worked them out before buckets: the middle value or the mean of the middle two,
        # and the value at floor(0.9 n) + 1 (1-based).
        row["median_seconds"] = (
            None
            if not n
            else ordered[n // 2]
            if n % 2
            else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
        )
        row["p90_seconds"] = ordered[min(n, int(0.9 * n) + 1) - 1] if n else None
    return merged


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


def tail_of(clickhouse, storage, game_id, start, end, filters, definitions, verbs):
    """The level_tail.Tail the website's grouped answers use for this read (None: every level
    keeps its row). One light pass over the selected events: the players who started each level.
    The date range, filters and segments choose the events; the plan needs no ordered history, so
    a player counts for a level they started in the selection. `scope=first_session` and
    `exclude_returners` are not applied here (they need each player's ordered history), so with
    them the plan is made from a superset of the answer's players: the rows stay exact, but a
    game can be grouped although the narrower answer has fewer than level_tail.ROWS_MAX levels,
    and the cut is placed by the wider population.

    The pass reads only the events that can be level moments (their names and versions), and its
    result is kept for `AVN_LEVEL_PLAN_SECONDS` under the pass's own query text and bound values
    (game, dates, filters, segments, dictionary) plus the minimum players: the chart and the
    features tab of a page share one pass, a repeat visit pays for none, and a plan is never
    shared across games or selections. A kept plan can lag behind events that arrived since; the
    numbers in the rows are counted fresh either way (level_tail)."""
    b = Binder()
    chosen, _ = sql.scopes(b, game_id, start, end, filters)
    moment, candidate = event_levels.moment_and_candidate_sql(b, definitions, verbs)
    query = f"""SELECT level, uniqExact(player) FROM (
                SELECT events.player AS player, ({moment}).1 AS verb, ({moment}).2 AS level
                FROM {chosen.from_sql}
                WHERE {chosen.where} AND {IDENTIFIED} AND {candidate})
            WHERE verb IN ('started', 'restarted') AND isNotNull(level) GROUP BY level"""
    minimum = storage.analytics_thresholds(game_id)["levels_min_players"]
    reader = loose(clickhouse)
    key = hashlib.sha256(repr((query, sorted(b.values.items()), minimum)).encode()).digest()

    def compute():
        found = reader.read(query, b.values)
        return level_tail.plan(dict(found.result_rows), minimum)

    return reader.level_plans.get(key, compute)


def _tail_and_ranges(
    clickhouse, storage, game_id, start, end, filters, definitions, verbs, grouped
):
    """(tail_of(...) when `grouped` else None, player_ranges(...)): when both are asked they run
    at the same time, since neither needs the other."""
    if not grouped:
        return None, player_ranges(clickhouse, game_id, end)
    context = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        plan = pool.submit(
            context.run,
            tail_of,
            clickhouse,
            storage,
            game_id,
            start,
            end,
            filters,
            definitions,
            verbs,
        )
        ranges = player_ranges(clickhouse, game_id, end)
        return plan.result(), ranges


def _counts(clickhouse, game_id, start, end, filters, scope, definitions, verbs, ranges, tail=None):
    found = []
    for players in ranges:
        b = Binder()
        moment = event_levels.moment_sql(b, definitions, verbs)
        source = sql.classified(
            b, game_id, start, end, filters, scope, moment, players=players, tail=tail
        )
        found += rows(clickhouse, sql.table_sql(source, tail), b.values, spill_sort=True)
    return _merge_counts(found)


def _drop(row, available, count, total):
    return round(100 * row[count] / row[total], 1) if available and row[total] else None


def _overview(counts, threshold, tail=None):
    """The chart's rows. With a `tail`, a row past its cut is a range: `level` is its first
    level, `to` its last, and it counts as one level (level_tail)."""
    result = {}
    for number, row in sorted(counts.items()):
        started = row["group_started"]
        if not started:
            continue
        last = tail.high(number) if tail else number
        available = bool(counts.get(last + 1, {}).get("observed"))
        median = row["median_seconds"]
        result[number] = {
            "level": number,
            **({"to": last} if tail and number > tail.cut else {}),
            "started": started,
            "completed": row["matched_completed"],
            "completion": round(100 * row["matched_completed"] / started, 1),
            "tries_per_player": round(row["total_attempts"] / started, 2),
            "median_seconds": round(median, 1) if median is not None else None,
            "low_sample": started < threshold,
            "transition": {
                "available": available,
                "total_drop": row["group_total_drop"],
                "drop_percent": _drop(row, available, "group_total_drop", "group_started"),
                "failed_left": row["group_failed_left"],
                "fail_drop_percent": _drop(row, available, "group_failed_left", "group_failed"),
            },
        }
    return result


def _sort_key(row, sort):
    if sort == "level":
        return (False, row["level"])
    if sort == "drop":
        value = row["transition"]["drop_percent"]
    elif sort == "failquit":
        value = row["transition"]["fail_drop_percent"]
    elif sort == "completion":
        value = row["completion"]
    elif sort == "tries":
        value = row["tries_per_player"]
    else:
        value = row["median_seconds"]
    return (value is None, (value or 0) * (1 if sort == "completion" else -1))


def _highlights(overview):
    confident = [row for row in overview.values() if not row["low_sample"]]
    largest_drop = max(
        (row for row in confident if row["transition"]["available"]),
        key=lambda row: row["transition"]["drop_percent"],
        default=None,
    )
    fail_quit = max(
        (row for row in confident if row["transition"]["fail_drop_percent"] is not None),
        key=lambda row: (row["transition"]["fail_drop_percent"], row["transition"]["failed_left"]),
        default=None,
    )
    hardest = min(confident, key=lambda row: row["completion"], default=None)
    slowest = max(
        (row for row in overview.values() if row["median_seconds"] is not None),
        key=lambda row: row["median_seconds"],
        default=None,
    )
    drops = Counter(
        row["transition"]["drop_percent"] for row in confident if row["transition"]["available"]
    )
    return {
        "largestDrop": largest_drop,
        "failQuit": fail_quit,
        "hardest": hardest,
        "slowest": slowest,
    }, sorted(drops.items())


def _table(
    clickhouse,
    game_id,
    start,
    end,
    filters,
    scope,
    definitions,
    verbs,
    counts,
    numbers,
    ranges,
    labels,
):
    transitions, levels = {}, {}
    for number in numbers:
        r = counts[number]
        groups = {key: r[f"group_{key}"] for key in journeys.LEVEL_GROUPS}
        started = groups["started"]
        after = counts.get(number + 1, {})
        available = bool(after.get("observed"))
        transitions[number] = {
            "summary": {
                **groups,
                "next_level": number + 1,
                "available": available,
                "drop_percent": _drop(r, available, "group_total_drop", "group_started"),
                "fail_drop_percent": _drop(r, available, "group_failed_left", "group_failed"),
                "matched_completed": r["matched_completed"],
                "entrants": groups["returning"] + groups["missing_history"],
                "starters_returning": r["starters_returning"],
                "starters_missing_history": r["starters_missing_history"],
                "net_change": after.get("group_started", 0) - started if available else None,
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
    if levels and labels:
        labelled = {}
        for players in ranges:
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
                players,
            )
            for r in rows(clickhouse, query, b.values, spill_sort=True):
                key = (r["number"], r["name"], r["version"], tuple(r["label_params"]))
                if key in labelled:
                    labelled[key]["count"] += r["count"]
                    labelled[key]["first"] = min(labelled[key]["first"], r["first"])
                else:
                    labelled[key] = r
        reader = journeys._Reader(stories.Labeler(definitions))
        for r in sorted(labelled.values(), key=lambda r: r["first"]):
            name = r["name"]
            bucket = "powerups" if journeys._powerup_name(name) else "other"
            params = {key: json.loads(value) for key, value in r["label_params"]}
            label = reader.label_of(name, params, r["version"] or None)
            levels[r["number"]][bucket][label] += r["count"]
    return {"levels": levels, "transitions": transitions}


def _anonymous(clickhouse, game_id, start, end, filters):
    b = Binder()
    chosen, _ = sql.scopes(b, game_id, start, end, filters)
    return clickhouse.read(
        f"SELECT count() FROM {chosen.from_sql} WHERE {chosen.where} AND NOT {IDENTIFIED}",
        b.values,
    ).result_rows[0][0]


def level_progress(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters=None,
    scope="all",
    exclude_returners=False,
    *,
    limit=None,
    offset=0,
    sort: LevelSort = "level",
    level=None,
    view: LevelView = "table",
    labels: bool = True,
    group_tail: bool = False,
):
    """Level measures for a page, or the full answer for the analysis tools.

    labels=False leaves out LABEL_FIELDS and skips the read behind them (the website's table).
    group_tail=True (the summary view only: the website's chart) counts the rarely reached levels
    of a very long game as ranges (level_tail). Every other read, the tools' included, gets one
    row per level."""
    if group_tail and view != "summary":
        raise HTTPException(400, "group_tail applies to the summary view")
    clickhouse, definitions, verbs, filters = _inputs(
        clickhouse, storage, game_id, scope, filters, exclude_returners
    )
    # Each run counts the game's whole history: the counts and the labels share one.
    tail, ranges = _tail_and_ranges(
        clickhouse, storage, game_id, start, end, filters, definitions, verbs, group_tail
    )
    counts = _counts(
        clickhouse, game_id, start, end, filters, scope, definitions, verbs, ranges, tail
    )
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    if view == "summary":
        # Charts and release comparisons only use these measures. Leave the event labels and
        # player-group details in the paged view.
        answer = {"levels": list(_overview(counts, threshold, tail).values())}
        if tail:
            answer["grouped"] = tail.describe()
        return answer

    numbers = sorted(number for number, row in counts.items() if row["group_started"])
    total = len(numbers)
    overview = None
    neighbors = None
    if view == "position":
        if level is None or level not in numbers:
            return {"index": None}
        overview = _overview(counts, threshold)
        numbers.sort(key=lambda number: _sort_key(overview[number], sort))
        return {"index": numbers.index(level)}
    if level is not None:
        at = bisect_left(numbers, level)
        if at < total and numbers[at] == level:
            neighbors = {
                "previous": numbers[at - 1] if at else None,
                "next": numbers[at + 1] if at + 1 < total else None,
            }
            selected = [level]
        else:
            selected = []
    elif limit is not None:
        overview = _overview(counts, threshold)
        numbers = sorted(numbers, key=lambda number: _sort_key(overview[number], sort))
        selected = numbers[offset : offset + limit]
    else:
        selected = numbers
    scan = _table(
        clickhouse,
        game_id,
        start,
        end,
        filters,
        scope,
        definitions,
        verbs,
        counts,
        selected,
        ranges,
        labels,
    )
    scan["anonymous_events"] = (
        _anonymous(clickhouse, game_id, start, end, filters) if not offset else 0
    )
    answer = journeys.render_levels(scan, threshold, scope)
    # The renderer serves the unpaged tools too, and normally emits only level order.
    by_level = {row["level"]: row for row in answer["levels"]}
    answer["levels"] = [by_level[number] for number in selected]
    if not labels:
        for row in answer["levels"]:
            for field in LABEL_FIELDS:
                del row[field]
    if level is not None:
        answer["neighbors"] = neighbors
    elif overview is not None:
        answer.update(total=total, offset=offset)
        if not offset:
            highlights, drops = _highlights(overview)
            answer.update(highlights=highlights, drops=drops)
        answer["context"]["low_sample_levels"] = sum(
            row["group_started"] < threshold
            for number, row in counts.items()
            if row["group_started"]
        )
    return answer


def level_features(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters=None,
    scope="all",
    exclude_returners=False,
    group_tail=False,
):
    """journeys.level_features from ClickHouse. group_tail=True (the website) counts the rarely
    reached levels of a very long game as ranges (level_tail): a range's row has `to`, its last
    level, and `level` is its first."""
    clickhouse, definitions, verbs, filters = _inputs(
        clickhouse, storage, game_id, scope, filters, exclude_returners
    )
    tail, ranges = _tail_and_ranges(
        clickhouse, storage, game_id, start, end, filters, definitions, verbs, group_tail
    )
    merged = {}
    for players in ranges:
        b = Binder()
        moment = event_levels.moment_sql(b, definitions, verbs)
        source = sql.classified(
            b,
            game_id,
            start,
            end,
            filters,
            scope,
            moment,
            features=True,
            players=players,
            tail=tail,
        )
        query = clickhouse.read(sql.features_sql(source), b.values, spill_sort=True)
        for number, key, *counts, first in query.result_rows:
            if (number, key) in merged:
                total = merged[number, key]
                total[0] = [a + c for a, c in zip(total[0], counts, strict=True)]
                total[1] = min(total[1], first)
            else:
                merged[number, key] = [counts, first]
    features, observed = {}, set()
    # SQL's order within a bucket: by level, then by the first player to show the feature.
    for (number, key), (counts, _) in sorted(
        merged.items(), key=lambda item: (item[0][0], item[1][1])
    ):
        if key:
            features.setdefault(number, {})[key] = counts
        else:
            observed.add(number)
    # An observed next start can be outside the selection.
    transitions = {
        n: {"summary": {"available": (tail.high(n) if tail else n) + 1 in observed}}
        for n in features
    }
    threshold = storage.analytics_thresholds(game_id)["levels_min_players"]
    answer = journeys.render_features(
        {"features": features, "transitions": transitions}, threshold, scope
    )
    if tail:
        for row in answer["levels"]:
            if row["level"] > tail.cut:
                row["to"] = tail.high(row["level"])
        answer["context"]["grouped"] = tail.describe()
    return answer


FEATURE_COLUMNS = ("level", "started", "dropped", "left_session", "drop_available", "low_sample")
THING_COLUMNS = ("players", "times", "dropped", "left_session", "right_after")


def features_columns(answer):
    """level_features as the website reads it: the level fields as columns, and each kind and
    value's counts as [level index, *THING_COLUMNS] rows. The same numbers in a fifth of the
    bytes, since a game with thousands of levels repeated every field name per level."""
    rows = answer["levels"]
    things = {}
    for index, row in enumerate(rows):
        for kind, values in row["things"].items():
            for value, counts in values.items():
                things.setdefault(kind, {}).setdefault(value, []).append(
                    [index, *(counts[key] for key in THING_COLUMNS)]
                )
    columns = {key: [row[key] for row in rows] for key in FEATURE_COLUMNS}
    if any("to" in row for row in rows):  # grouped: a range's last level (null on a level's row)
        columns["to"] = [row.get("to") for row in rows]
    return {
        "columns": columns,
        "things": things,
        "kinds": answer["kinds"],
        "context": answer["context"],
    }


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
    counts = dict.fromkeys(journeys.LEVEL_GROUPS, 0)
    details = {}
    # Ranges are in player order, as each bucket's rows are.
    for players in player_ranges(clickhouse, game_id, end):
        b = Binder()
        moment = event_levels.moment_sql(b, definitions, verbs)
        source = sql.classified(
            b,
            game_id,
            start,
            end,
            filters,
            scope,
            moment,
            details=True,
            players=players,
            near=b.integer(level),
        )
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
