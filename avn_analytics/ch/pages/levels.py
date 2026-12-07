"""Levels: per-player ordered facts folded by ClickHouse, with bounded player details.

The timelines and each selected starter's follow-up are SQL arrays. Python receives completed
per-level aggregates, feature counts, and the requested page of players; captions remain shared
with journeys.py so dictionary edits apply immediately.
"""

from collections import Counter

from ... import journeys
from .. import filters as sql
from ..filters import IDENTIFIED, Binder, Scope
from ..levels import _python_int, event_names, moment_sql, name_verbs
from ..sessions import _median
from . import exact, rows

# A timeline tuple: microsecond, event ID, session, version, country, selected, level moment,
# name, parameter map. No raw JSON is read for the bulk computations.


def _timelines(b, clickhouse, storage, game_id, start, end, filters, scope):
    chosen = Scope(b, game_id, start, end, filters)
    history = Scope(b, game_id, None, end, journeys._history_filters(filters))
    moment = moment_sql(
        b, storage.get_dictionary(game_id), name_verbs(event_names(clickhouse, game_id))
    )
    moves = f"""arraySort(x -> (x.1, x.2), groupArray((toUnixTimestamp64Micro(events.client_time),
        events.event_id, events.session_id, events.app_version, events.country,
        toUInt8(events.event_id IN (SELECT event_id FROM selected)), {moment},
        events.name, events.params)))"""
    kept = "moves"
    eligible = "arrayExists(x -> x.6, moves)"
    if scope == "first_session":
        eligible = "moves[1].6"
        kept = "arrayFilter(x -> x.3 = moves[1].3, moves)"
    if (filters or {}).get("exclude_returners"):
        eligible += " AND NOT arrayExists((x, i) -> i > first_selected AND x.3 != moves[first_selected].3, moves, arrayEnumerate(moves))"
    return f"""WITH selected AS (SELECT events.event_id AS event_id FROM {chosen.from_sql}
                    WHERE {chosen.where} AND {IDENTIFIED})
        SELECT player, {kept} AS timeline, moves[-1] AS latest FROM (
            SELECT events.player AS player, {moves} AS moves,
                arrayFirstIndex(x -> x.6, moves) AS first_selected
            FROM {history.from_sql} WHERE {history.where} AND {IDENTIFIED}
                AND events.player IN (SELECT player FROM {chosen.from_sql}
                    WHERE {chosen.where} AND {IDENTIFIED})
            GROUP BY player)
        WHERE {eligible}"""


def _parts(b, timelines, start, scope):
    """One row per selected starter and level, with every transition decided in SQL."""
    selected = "1" if scope == "first_session" else "x.6"
    start_us = sql.micros(start)
    # starts/ends/fails include history: they explain where a selected starter went next.
    return f"""SELECT *,
        NOT continued AS dropped,
        toUInt8(began > 0) AS started,
        arrayCount(x -> x.7.1 IN ('started', 'restarted') AND {selected} AND x.7.2 = number, timeline)
            AS attempts,
        arrayCount(x -> x.7.1 = 'restarted' AND {selected} AND x.7.2 = number, timeline) AS restarts,
        arrayCount(x -> x.7.1 = 'completed' AND {selected} AND x.7.2 = number, timeline) AS completions,
        arrayCount(x -> x.7.1 = 'failed' AND {selected} AND x.7.2 = number, timeline) AS fails,
        arrayExists(x -> x.7.1 = 'completed' AND {selected} AND x.7.2 = number, timeline)
            AS observed_completed,
        (last_selected.7.1 IN ('started', 'restarted', 'failed') AND last_selected.7.2 = number)
            AS quit,
        arrayMap((x, j) -> (x.1 - timeline[j].1) / 1e6,
            arrayFilter((x, j) -> x.7.1 = 'completed' AND {selected} AND x.7.2 = number
                AND j > 0 AND timeline[j].7.1 IN ('started', 'restarted')
                AND timeline[j].3 = x.3 AND x.1 - timeline[j].1 BETWEEN 0 AND 3600000000,
                timeline, preceding),
            arrayFilter((j, x) -> x.7.1 = 'completed' AND {selected} AND x.7.2 = number
                AND j > 0 AND timeline[j].7.1 IN ('started', 'restarted')
                AND timeline[j].3 = x.3 AND x.1 - timeline[j].1 BETWEEN 0 AND 3600000000,
                preceding, timeline)) AS seconds,
        (last_next_in_session <= last_position) AS left_session,
        if(number <= 0 OR arrayExists((x, i) -> x.7.1 IN ('started', 'restarted')
                AND x.7.2 = number - 1 AND {selected} AND x.1 <= initial.1,
                timeline, arrayEnumerate(timeline)), '',
            if(arrayExists((x, i) -> i < began AND x.7.1 IN ('started', 'restarted')
                    AND x.7.2 = number - 1, timeline, arrayEnumerate(timeline))
                OR (began > 1 AND timeline[1].1 < {start_us})
                OR arrayExists((x, i) -> i < began AND initial.4 != '' AND x.4 != ''
                    AND x.4 != initial.4, timeline, arrayEnumerate(timeline))
                OR arrayExists((x, i) -> i < began AND x.7.1 != '' AND x.7.2 < number,
                    timeline, arrayEnumerate(timeline)), 'returning', 'missing_history')) AS entry
        FROM (SELECT *,
            arrayMap((x, i) -> arrayLastIndex((y, j) -> j < i AND y.7.2 = number
                    AND y.7.1 IN ('started', 'restarted', 'completed') AND {selected},
                    timeline, arrayEnumerate(timeline)), timeline, arrayEnumerate(timeline))
                AS preceding,
            if(continued, first_next.3 != initial.3,
                run_end < length(timeline) OR latest.3 != initial.3) AS returned,
            arrayLastIndex(x -> x.7.1 IN ('started', 'restarted') AND x.7.2 = number + 1
                AND x.3 = timeline[last_position].3, timeline) AS last_next_in_session
        FROM (SELECT *,
            timeline[began] AS initial,
            arrayLast(x -> x.7.1 != '' AND {selected}, timeline) AS last_selected,
            arrayMap(x -> x.7.2, arrayFilter(x -> x.7.1 IN ('started', 'restarted'), timeline))
                AS observed,
            arrayLastIndex(x -> x.7.1 != '' AND x.7.2 = number, timeline) AS last_position,
            arrayFirst(x -> x.7.1 IN ('started', 'restarted') AND x.7.2 = number + 1
                AND x.1 >= timeline[began].1, timeline) AS first_next,
            arrayExists(x -> x.7.1 IN ('started', 'restarted') AND x.7.2 = number + 1
                AND x.1 >= timeline[began].1, timeline) AS continued,
            arrayExists(x -> x.7.1 != '' AND x.7.2 > number AND x.1 >= timeline[began].1, timeline)
                AS higher,
            arrayExists(x -> x.7.1 = 'completed' AND x.7.2 = number
                AND x.1 >= timeline[began].1, timeline) AS completed,
            arrayCount(x -> x.7.1 IN ('started', 'restarted') AND x.7.2 = number
                AND x.1 >= timeline[began].1, timeline) AS tries,
            arrayCount(x -> x.7.1 = 'failed' AND x.7.2 = number
                AND x.1 >= timeline[began].1, timeline) AS fail_count,
            arrayFirstIndex((x, i) -> i > began AND x.3 != timeline[began].3,
                timeline, arrayEnumerate(timeline)) AS after_run,
            if(after_run = 0, length(timeline), after_run - 1) AS run_end
        FROM (SELECT *,
            arrayFirstIndex(x -> x.7.1 IN ('started', 'restarted') AND x.7.2 = number
                AND {selected}, timeline) AS began
        FROM (SELECT *, arrayJoin(arraySort(arrayDistinct(arrayMap(x -> assumeNotNull(x.7.2),
                arrayFilter(x -> x.7.1 != '' AND {selected}, timeline)))))
                AS number
            FROM ({timelines})))))"""


def _groups():
    """Membership predicate, per selected level; entry groups are emitted on number - 1."""
    conditions = {
        "started": "1",
        "kept_going": "continued",
        "straight_on": "continued AND NOT returned",
        "came_back_later": "returned",
        "total_drop": "NOT continued",
        "left": "NOT continued AND NOT higher AND NOT completed",
        "finished_stopped": "NOT continued AND NOT higher AND completed",
        "unknown_progress": "NOT continued AND higher",
        "stuck": f"NOT completed AND NOT higher AND (tries >= {journeys.STUCK_TRIES} OR fail_count >= {journeys.STUCK_TRIES})",
        "failed": "fail_count > 0",
        "failed_left": "fail_count > 0 AND NOT continued AND NOT higher AND NOT completed",
        "failed_kept_playing": "fail_count > 0 AND (continued OR higher OR completed)",
    }

    return {key: f"began > 0 AND ({value})" for key, value in conditions.items()}


def _scan(clickhouse, storage, game_id, start, end, filters, scope):
    storage.get_game(game_id)
    journeys._check_scope(scope)
    clickhouse = exact(clickhouse)
    b = Binder()
    timelines = _timelines(b, clickhouse, storage, game_id, start, end, filters, scope)
    table = _parts(b, timelines, start, scope)
    count_columns = ", ".join(f"countIf({test}) AS {key}" for key, test in _groups().items())
    found = rows(
        clickhouse,
        f"""SELECT number, {count_columns}, sum(attempts) AS attempts,
        sum(restarts) AS restarts, sum(completions) AS completions, sum(fails) AS fails,
        countIf(observed_completed) AS observed_completed, sum(quit) AS quit,
        countIf(completed) AS matched_completed,
        countIf(number > 1 AND entry = 'returning') AS starters_returning,
        countIf(number > 1 AND entry = 'missing_history') AS starters_missing_history,
        {_median("arrayFlatten(groupArray(seconds))")} AS median_seconds,
        if(empty(arrayFlatten(groupArray(seconds))), NULL,
            arraySort(arrayFlatten(groupArray(seconds)))
                [least(length(arrayFlatten(groupArray(seconds))),
                    toUInt64(floor(length(arrayFlatten(groupArray(seconds))) * .9)) + 1)])
            AS p90_seconds,
        arrayDistinct(arrayFlatten(groupArray(observed))) AS observed
        FROM ({table}) GROUP BY number ORDER BY number""",
        b.values,
    )
    levels, transitions, observed = {}, {}, set()
    for r in found:
        number = r["number"]
        observed.update(r["observed"])
        levels[number] = {
            "level": number,
            "started": r["started"],
            "completed": r["observed_completed"],
            "attempts": r["attempts"],
            "completions": r["completions"],
            "fails": r["fails"],
            "restarts": r["restarts"],
            "seconds": [],
            "median_seconds": r["median_seconds"],
            "p90_seconds": r["p90_seconds"],
            "quit": r["quit"],
            "powerups": Counter(),
            "other": Counter(),
        }
        counts = {name: r.get(name, 0) for name in journeys.LEVEL_GROUPS}
        transitions[number] = {
            "summary": {
                **counts,
                "next_level": number + 1,
                "matched_completed": r["matched_completed"],
                "starters_returning": r["starters_returning"],
                "starters_missing_history": r["starters_missing_history"],
            }
        }
    entrants = rows(
        clickhouse,
        f"""SELECT number - 1 AS number,
        countIf(entry = 'returning') AS returning, countIf(entry = 'missing_history') AS missing_history
        FROM ({table}) WHERE began > 0 AND entry != '' GROUP BY number ORDER BY number""",
        b.values,
    )
    for r in entrants:
        summary = transitions.setdefault(
            r["number"],
            {
                "summary": {
                    **dict.fromkeys(journeys.LEVEL_GROUPS, 0),
                    "next_level": r["number"] + 1,
                    "matched_completed": 0,
                    "starters_returning": 0,
                    "starters_missing_history": 0,
                }
            },
        )["summary"]
        summary["returning"] = r["returning"]
        summary["missing_history"] = r["missing_history"]
    for number, transition in transitions.items():
        s = transition["summary"]
        available = number + 1 in observed and s["started"] > 0
        s.update(
            available=available,
            entrants=s["returning"] + s["missing_history"],
            net_change=transitions.get(number + 1, {}).get("summary", {}).get("started", 0)
            - s["started"]
            if available
            else None,
            drop_percent=round(100 * s["total_drop"] / s["started"], 1) if available else None,
            fail_drop_percent=round(100 * s["failed_left"] / s["failed"], 1)
            if available and s["failed"]
            else None,
        )
    chosen = Scope(b, game_id, start, end, filters)
    anonymous = clickhouse.read(
        f"SELECT count() FROM {chosen.from_sql} WHERE {chosen.where} AND NOT {IDENTIFIED}", b.values
    ).result_rows[0][0]
    _other(clickhouse, storage, game_id, timelines, b, scope, levels)
    return (
        {
            "levels": levels,
            "transitions": transitions,
            "features": {},
            "anonymous_events": anonymous,
            "too_many": False,
        },
        table,
        b,
    )


def level_progress(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    if exclude_returners:
        filters = {**(filters or {}), "exclude_returners": [True]}
    scan, _, _ = _scan(clickhouse, storage, game_id, start, end, filters, scope)
    return journeys.render_levels(
        scan, storage.analytics_thresholds(game_id)["levels_min_players"], scope
    )


def _explicit_number(value):
    pairs = f"arrayZip(mapKeys({value}), mapValues({value}))"
    return f"arrayFirstOrNull(v -> isNotNull(v), arrayMap(kv -> if(match(kv.1, '(?i)level'), {_python_int('kv.2')}, NULL), {pairs}))"


def _feature_keys(x="x"):
    params = f"{x}.9"

    # Parameter lookup is case-insensitive, as stories.param_text is.
    def value(key):
        return f"arrayFirst(kv -> lowerUTF8(kv.1) = '{key.lower()}', arrayZip(mapKeys({params}), mapValues({params}))).2"

    state = value("STATE")
    return f"""multiIf({x}.7.1 = 'failed',
        [concat('fails|', if({value("FAIL_REASON")} = '', 'Unspecified', {value("FAIL_REASON")}))],
        {x}.8 = 'AD_ANALYSIS' AND {state} = 'Show',
        arrayFilter(k -> NOT endsWith(k, '|'),
            [concat('ads|', {value("FORMAT")}), concat('ad_placement|', {value("PLACEMENT")})]),
        {x}.8 = 'POWERUP_ANALYSIS' AND {state} = 'Used',
        arrayFilter(k -> NOT endsWith(k, '|'), [concat('powerups|', {value("POWERUP")})]),
        [])"""


def _features(clickhouse, table, b, scope):
    selected = "1" if scope == "first_session" else "x.6"
    explicit = _explicit_number("x.9")
    # Only selected level moments change player_levels' last_level.
    number = f"""coalesce(if(x.7.1 = 'failed', x.7.2, {explicit}),
        arrayLast((y, j) -> j < i AND {selected.replace("x.", "y.")} AND y.7.1 != '',
                  timeline, arrayEnumerate(timeline)).7.2)"""
    keys = _feature_keys()
    found = f"(x.7.1 = 'failed' OR (x.8 = 'AD_ANALYSIS' AND x.9['STATE'] = 'Show') OR (x.8 = 'POWERUP_ANALYSIS' AND x.9['STATE'] = 'Used'))"
    ignore = f"x.8 IN {b.texts(sorted(journeys.NOT_AN_ACTION))}"
    marker = f"""if({selected} AND {found},
        if(isNotNull({number}) AND notEmpty({keys}), ({number}, {keys}, toUInt8(1)),
            (NULL, [], toUInt8(0))),
        (NULL, [], toUInt8(NOT {ignore})))"""
    query = f"""SELECT number, key, count() AS players, sum(times) AS times,
        sum(dropped) AS dropped, sum(left_session) AS left_session, sum(right_after) AS right_after
        FROM (SELECT player, number, dropped, left_session, key,
            if(key = '*', 1, arrayCount(x -> has(x.2, key), my_features)) AS times,
            toUInt8(key != '*' AND dropped AND last_feature.1 = number
                AND has(last_feature.2, key)) AS right_after
            FROM (SELECT *,
                arrayFilter(x -> x.1 = number, features) AS my_features,
                arrayLast(x -> x.3, markers) AS last_feature,
                arrayJoin(arrayPushFront(arrayDistinct(arrayFlatten(arrayMap(x -> x.2,
                    arrayFilter(x -> x.1 = number, features)))), '*')) AS key
                FROM (SELECT *,
                    arrayMap((x, i) -> ({number}, if({selected} AND {found}, {keys}, [])),
                        timeline, arrayEnumerate(timeline)) AS features,
                    arrayMap((x, i) -> {marker}, timeline, arrayEnumerate(timeline)) AS markers
                    FROM ({table}))))
        GROUP BY number, key ORDER BY number, key"""
    answer = {}
    for r in rows(clickhouse, query, b.values):
        answer.setdefault(r["number"], {})[r["key"]] = [
            r["players"],
            r["times"],
            r["dropped"],
            r["left_session"],
            r["right_after"],
        ]
    return answer


def _other(clickhouse, storage, game_id, timelines, b, scope, levels):
    """Label each distinct counted kind once; SQL supplies its level and weight."""
    import json

    selected = "1" if scope == "first_session" else "x.6"
    number = _explicit_number("x.9")
    found = rows(
        clickhouse,
        f"""SELECT other_number, x.8 AS name, x.4 AS version,
        toJSONString(x.9) AS params, count() AS events
        FROM (SELECT arrayJoin(timeline) AS x, {number} AS other_number FROM ({timelines}))
        WHERE {selected} AND x.7.1 = '' AND isNotNull(other_number)
        GROUP BY other_number, name, version, params ORDER BY other_number, name, version, params""",
        b.values,
    )
    labeler = stories.Labeler(storage.get_dictionary(game_id))
    for r in found:
        if r["other_number"] not in levels:
            continue
        kind = "powerups" if journeys._powerup_name(r["name"]) else "other"
        label = labeler.label(r["name"], json.loads(r["params"]), r["version"] or None)
        levels[r["other_number"]][kind][label] += r["events"]


def level_features(
    clickhouse, storage, game_id, start, end, filters=None, scope="all", exclude_returners=False
):
    if exclude_returners:
        filters = {**(filters or {}), "exclude_returners": [True]}
    scan, table, b = _scan(clickhouse, storage, game_id, start, end, filters, scope)
    scan["features"] = _features(exact(clickhouse), table, b, scope)
    return journeys.render_features(
        scan, storage.analytics_thresholds(game_id)["levels_min_players"], scope
    )
