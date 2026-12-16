"""ClickHouse queries for the Levels page and its features and player groups."""

import re

from ... import journeys, stories
from .. import levels
from ..filters import IDENTIFIED, Scope
from .funnel import sqlite_seconds

STARTED = "verb IN ('started', 'restarted')"
ORDER = "PARTITION BY player ORDER BY t, eid"
PLAYER = "PARTITION BY player"
BEFORE = f"{ORDER} ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING"
AFTER = f"{ORDER} ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING"


def scopes(b, game_id, start, end, filters):
    chosen = Scope(b, game_id, start, end, filters)
    history = Scope(
        b,
        game_id,
        None,
        end,
        journeys._history_filters(filters),
        environment=chosen._environment is not None,
    )
    return chosen, history


def players_in(b, players):
    """SQL: the condition keeping one bucket's players (`players` = (low, high), None for no
    bound). Players are part of the events sorting key, so a range also skips granules."""
    low, high = players or (None, None)
    clauses = [f"events.player >= {b.text(low)}"] if low is not None else []
    if high is not None:
        clauses.append(f"events.player < {b.text(high)}")
    return "".join(f" AND {clause}" for clause in clauses)


def _cohort(
    b, game_id, start, end, filters, first_session, moment, extra, details=False, players=None
):
    """Mark selected events without dropping the history that determines outcomes."""
    chosen, history = scopes(b, game_id, start, end, filters)
    bucket = players_in(b, players)
    # Restrict the expensive ordered read to players with some selected activity. The window
    # also checks which event was selected, since earlier builds still affect the outcomes.
    cohort = f"""SELECT events.player FROM {chosen.from_sql}
                 WHERE {chosen.where} AND {IDENTIFIED}{bucket}"""
    first = "AND first_picked = 1 AND sid = first_session_id" if first_session else ""
    returners = (
        "AND first_picked >= last_change" if (filters or {}).get("exclude_returners") else ""
    )
    latest = (
        ", argMax((t, version, country), pos) OVER (" + PLAYER + ") AS latest" if details else ""
    )
    country = ", events.country AS country" if details else ""
    return f"""
        SELECT * FROM (
            SELECT *, minIf(pos, picked) OVER ({PLAYER}) AS first_picked,
                   first_value(sid) OVER ({ORDER}) AS first_session_id,
                   last_value(sid) OVER ({ORDER} ROWS BETWEEN UNBOUNDED PRECEDING
                                          AND UNBOUNDED FOLLOWING) AS latest_sid,
                   maxIf(pos, boundary) OVER ({PLAYER}) AS last_change {latest}
            FROM (
                SELECT *, row_number() OVER ({ORDER}) AS pos,
                       sid != lagInFrame(sid, 1, '') OVER ({ORDER}) AS boundary
                FROM (
                    SELECT events.player AS player, events.session_id AS sid,
                           events.client_time AS t, events.event_id AS eid,
                           events.app_version AS version, events.name AS name,
                           toUInt8({chosen.where}) AS picked,
                           ({moment}).1 AS verb, ({moment}).2 AS level {extra} {country}
                    FROM {history.from_sql}
                    WHERE {history.where} AND {IDENTIFIED}{bucket}
                          AND events.player IN ({cohort})
                )
            )
        ) WHERE first_picked > 0 {first} {returners}
    """


def _feature_inputs(b):
    kinds = (
        ("ads", "FORMAT"),
        ("ad_placement", "PLACEMENT"),
        ("powerups", "POWERUP"),
    )

    def value(key):
        value = levels.filters.lookup(b, key)
        return f"ifNull({value}, '')"

    def key(kind, param):
        return f"if({value(param)} = '', '', concat('{kind}|', {value(param)}))"

    state = value("STATE")
    format_key, placement, powerup = [key(*pair) for pair in kinds]
    reason = value("FAIL_REASON")
    return f""",
        if(name IN {tuple(sorted(journeys.FEATURE_NAMES))}, {_explicit_level()}, NULL)
            AS mentioned,
        multiIf(verb = 'failed',
                  [concat('fails|', if({reason} = '', 'Unspecified', {reason}))],
                name = 'AD_ANALYSIS' AND {state} = 'Show', [{format_key}, {placement}],
                name = 'POWERUP_ANALYSIS' AND {state} = 'Used', [{powerup}], []) AS keys
    """


def _explicit_level():
    return (
        "arrayFirstOrNull(x -> isNotNull(x), arrayMap(kv -> "
        f"if(positionCaseInsensitiveUTF8(kv.1, 'level') > 0, {levels._python_int('kv.2')}, NULL),"
        f" {levels.PAIRS}))"
    )


def _ordered(cohort, first_session, features):
    """Locate suffixes, earlier history and the contiguous run of each selected start."""
    selected = "toUInt8(1)" if first_session else "picked"
    boundary = "0" if first_session else "boundary"
    feature_number = "if(verb = 'failed', level, coalesce(mentioned, previous_level))"
    ancillary = (
        f""", last_value(if(picked_level, level, NULL)) IGNORE NULLS OVER ({BEFORE})
                   AS previous_level,
              if({selected} AND notEmpty(feature_keys), {feature_number}, NULL) AS feature_level,
              arrayFilter(x -> x != '', keys) AS feature_keys"""
        if features
        else ""
    )
    reset = (
        f""", maxIf(pos, ({selected} AND isNotNull(feature_level) AND notEmpty(feature_keys))
                       OR ((NOT {selected} OR empty(keys)) AND name NOT IN
                           {tuple(sorted(journeys.NOT_AN_ACTION))}))
                         OVER ({PLAYER}) AS last_feature"""
        if features
        else ""
    )
    contributes = "isNotNull(level)"
    if features:
        contributes += " OR isNotNull(feature_level)"
    # Session changes and resets can be any event. Once those are located the level windows
    # need only level moments and features. This keeps unrelated history out of the wide sorts.
    return f"""
        SELECT *,
               min(level) OVER ({BEFORE}) AS earlier_level,
               max(level) OVER ({PLAYER} ORDER BY t
                                   RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)
                   AS higher_level,
               argMaxIf(level, pos, picked_level) OVER ({PLAYER}) AS latest_level,
               argMaxIf(verb, pos, picked_level) OVER ({PLAYER}) AS latest_verb
        FROM (
            SELECT * {reset}
            FROM (
                SELECT *, {selected} AS selected, {selected} AND isNotNull(level) AS picked_level,
                       minIf(version, version != '') OVER ({BEFORE}) AS earlier_min_version,
                       max(version) OVER ({BEFORE}) AS earlier_max_version,
                       min(t) OVER ({PLAYER}) AS first_time,
                       minIf(pos, {boundary}) OVER ({AFTER}) AS next_run
                       {ancillary}
                FROM ({cohort})
            )
        )
        WHERE {contributes}
    """


def _low(tail, expr):
    """SQL: the level number a row of `expr` counts under (a range's first level when the
    answer groups the tail: level_tail.Tail)."""
    return tail.low_sql(expr) if tail else expr


def _high(tail, expr):
    """SQL: the last level of the range that starts at `expr` (the level itself when ungrouped)."""
    return tail.high_sql(expr) if tail else expr


def _by_level(ordered, features, details, tail=None, near=None):
    # The arrays contain only one player's events on one level. Keep position (for session runs)
    # and time (for the inclusive timestamp suffix) as separate comparisons.
    selected_start = (
        "(t, pos, sid, next_run, ifNull(earlier_level, level), "
        "earlier_min_version, earlier_max_version, version)"
    )
    feature_array = (
        f""", groupArrayIf((pos, feature_keys), selected AND number = {_low(tail, "feature_level")}
                                         AND notEmpty(feature_keys)) AS feature_events,
            any(last_feature) AS last_feature"""
        if features
        else ""
    )
    detail_columns = (
        """, groupArrayIf((pos, eid, t), on_level) AS level_events,
            any(latest) AS latest,
            argMaxIf((eid, t), pos, on_level) AS exit_event
        """
        if details
        else ""
    )
    numbers = (
        "arrayJoin(arrayDistinct(arrayFilter(x -> isNotNull(x), "
        f"[{_low(tail, 'level')}, {_low(tail, 'feature_level')}])))"
        if features
        else _low(tail, "level")
    )
    near = "" if near is None else f" AND number BETWEEN {near} - 1 AND {near} + 2"
    # A grouped answer pairs a start with the completion of the same level only: the timings of
    # a range hold several levels.
    timing = "(pos, elapsed_at, sid, verb = 'completed'" + (", level)" if tail else ")")
    return f"""
        SELECT player, assumeNotNull(number) AS number,
               minIf({selected_start}, selected AND on_level AND {STARTED}) AS began,
               countIf(selected AND on_level AND {STARTED}) AS attempts,
               countIf(selected AND on_level AND verb = 'completed') AS completions,
               countIf(selected AND on_level AND verb = 'failed') AS failures,
               countIf(selected AND on_level AND verb = 'restarted') AS restarts,
               groupArrayIf((t, pos, sid), on_level AND {STARTED}) AS starts,
               maxIf(t, on_level AND verb = 'completed') AS last_completion,
               countIf(on_level AND verb = 'completed') AS observed_completions,
               groupArrayIf(t, on_level AND verb = 'failed') AS fails,
               argMaxIf((sid, pos), pos, on_level) AS last_level,
               argMinIf(higher_level, pos, selected AND on_level AND {STARTED}) AS higher,
               groupArrayIf({timing}, picked_level AND on_level AND verb != 'failed') AS timings,
               any(first_time) AS first_time,
               any(latest_sid) AS latest_sid, any(latest_level) AS latest_level,
               any(latest_verb) AS latest_verb
               {feature_array} {detail_columns}
        FROM (
            SELECT *, {numbers} AS number, number = {_low(tail, "level")} AS on_level,
                   {sqlite_seconds("t")} AS elapsed_at FROM ({ordered})
        )
        WHERE isNotNull(number){near}
        GROUP BY player, number
    """


def _classified(b, grouped, start, tail=None):
    """One row per player and level, with the group memberships for that level."""
    return f"""
        SELECT *,
               attempts > 0 AND reached_next.2 > 0 AS continued,
               attempts > 0 AND observed_completions > 0 AND last_completion >= began.1
                   AS completed,
               ifNull(higher > {_high(tail, "number")}, 0) AS went_higher,
               if(reached_next.2 > 0, reached_next.3 != began.3,
                  began.4 > 0 OR latest_sid != began.3) AS returned,
               arrayCount(x -> x.1 >= began.1, starts) AS tries,
               arrayCount(x -> x >= began.1, fails) AS fail_count,
               attempts > 0 AND number > 0 AND
                   ({_high(tail, "previous.1")} != number - 1 OR previous.2 = 0
                    OR previous.3 > began.1)
                   AS entered,
               ({_high(tail, "previous.1")} = number - 1 AND previous.4 > 0
                    AND previous.4 < began.2)
                   OR (began.2 > 1 AND first_time < {b.time(start)})
                   OR (began.8 != '' AND earlier_version)
                   OR began.5 < number AS earlier,
               NOT arrayExists(x -> x.3 = last_level.1 AND x.2 > last_level.2, next_starts)
                   AS left_session
        FROM (
            SELECT *, arrayFirst(x -> x.1 >= began.1, arraySort(next_starts)) AS reached_next,
                   (began.6 != '' AND began.6 != began.8)
                       OR (began.7 != '' AND began.7 != began.8) AS earlier_version
            FROM (
                SELECT *,
                    lagInFrame((number, attempts, began.1,
                                arrayMin(arrayMap(x -> x.2, starts))), 1) OVER by_level
                        AS previous,
                    leadInFrame(number, 1, number) OVER by_level AS next_number,
                    if(next_number = {_high(tail, "number")} + 1,
                       leadInFrame(starts, 1) OVER by_level, []) AS next_starts
                FROM ({grouped})
                WINDOW by_level AS (PARTITION BY player ORDER BY number
                                     ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
            )
        )
    """


GROUPS = {
    "started": "1",
    "total_drop": "NOT continued",
    "left": "NOT continued AND NOT went_higher AND NOT completed",
    "finished_stopped": "NOT continued AND NOT went_higher AND completed",
    "kept_going": "continued",
    "straight_on": "continued AND NOT returned",
    "came_back_later": "returned",
    "unknown_progress": "NOT continued AND went_higher",
    "stuck": (
        "NOT completed AND NOT went_higher"
        f" AND greatest(tries, fail_count) >= {journeys.STUCK_TRIES}"
    ),
    "failed": "fail_count > 0",
    "failed_left": "fail_count > 0 AND NOT continued AND NOT went_higher AND NOT completed",
    "failed_kept_playing": "fail_count > 0 AND (continued OR went_higher OR completed)",
}


def classified(
    b,
    game_id,
    start,
    end,
    filters,
    scope,
    moment,
    *,
    features=False,
    details=False,
    players=None,
    tail=None,
    near=None,
):
    """One row per player and level. `players` limits the read to one bucket of players: every
    window is per player, so the buckets' rows together are the whole read's rows.

    `tail` (level_tail.Tail) makes a row per player and *range* for the levels past its cut: a
    range is one level spanning `number`..`tail.high(number)`, and every comparison with the next
    or an earlier level uses the range's ends.

    `near` (SQL of a level number) answers only for that level and the one after it, as
    members_sql asks: each is compared with the level before and after itself, so levels further
    away are dropped before their rows are gathered. The answer's other levels are incomplete."""
    first = scope == "first_session"
    cohort = _cohort(
        b,
        game_id,
        start,
        end,
        filters,
        first,
        moment,
        _feature_inputs(b) if features else "",
        details,
        players,
    )
    grouped = _by_level(_ordered(cohort, first, features), features, details, tail, near)
    return _classified(b, grouped, start, tail)


def _durations(tail=None):
    # Adjacent selected starts/completions on the same level pair up. A completion consumes the
    # open start even when a new session makes it ineligible for the duration distribution.
    same = "a.3 = z.3 AND a.5 = z.5" if tail else "a.3 = z.3"
    return f"""
        arrayMap(x -> x.2 - x.1, arrayFilter(
            x -> NOT x.3 AND x.4 AND x.5 AND x.2 - x.1 BETWEEN 0 AND 3600,
            arrayMap((a, z) -> (a.2, z.2, a.4, z.4, {same}),
                     arrayPopBack(sorted_times), arrayPopFront(sorted_times))))
    """


def table_sql(source, tail=None):
    counts = ",\n               ".join(
        f"countIf(ordinary AND attempts > 0 AND ({test})) AS group_{key}"
        for key, test in GROUPS.items()
    )
    # A player who enters a level also counts as an entrant of the level before it (the table's
    # "entrants"). A grouped answer has no table and no previous level to credit.
    result = "[number]" if tail else "if(entered, [number, number - 1], [number])"
    # Medians need every duration: buckets of players are merged in Python (levels._merge_counts).
    return f"""
        SELECT result_level AS level, countIf(ordinary AND notEmpty(starts)) AS observed,
               {counts},
               countIf(NOT ordinary AND earlier) AS group_returning,
               countIf(NOT ordinary AND NOT earlier) AS group_missing_history,
               countIf(ordinary AND attempts > 0 AND entered AND earlier AND number > 1)
                   AS starters_returning,
               countIf(ordinary AND attempts > 0 AND entered AND NOT earlier AND number > 1)
                   AS starters_missing_history,
               countIf(ordinary AND completed) AS matched_completed,
               countIf(ordinary AND completions > 0) AS observed_completed,
               sumIf(attempts, ordinary) AS total_attempts,
               sumIf(failures, ordinary) AS total_fails,
               sumIf(restarts, ordinary) AS total_restarts,
               countIf(ordinary AND number = {_low(tail, "latest_level")}
                         AND latest_verb IN ('started', 'restarted', 'failed')) AS quit,
               arraySort(arrayFlatten(groupArrayIf(durations, ordinary))) AS seconds
        FROM (
            SELECT *, arrayJoin({result}) AS result_level,
                   result_level = number AS ordinary, arraySort(timings) AS sorted_times,
                   {_durations(tail)} AS durations
            FROM ({source})
        )
        GROUP BY result_level
    """


def features_sql(source):
    return f"""
        SELECT number, key, count() AS players, sum(times) AS times,
               countIf(NOT continued) AS dropped, countIf(left_session) AS left,
               countIf(NOT continued AND right_after) AS right,
               min((player, first_pos, key_order)) AS first
        FROM (
            SELECT player, number, row.2 AS key, count() AS times, any(continued) AS continued,
                   any(left_session) AS left_session, max(row.1 = last_feature) AS right_after,
                   min(row.1) AS first_pos, argMin(row.3, row.1) AS key_order
            FROM (
                SELECT *, arrayJoin(arrayConcat(
                    if(notEmpty(starts), [(toUInt64(0), '', toUInt64(0))], []),
                    if(attempts = 0, [], arrayConcat([(toUInt64(0), '*', toUInt64(0))],
                        arrayFlatten(arrayMap(x -> arrayMap((key, i) -> (x.1, key, i),
                                                           x.2, arrayEnumerate(x.2)),
                                              feature_events)))))) AS row
                FROM ({source})
            )
            GROUP BY player, number, key
        )
        GROUP BY number, key ORDER BY number, first
    """


def _label_tokens(b, definitions):
    """Keep the fields Labeler.label can use, including explicit dictionary inputs."""
    cases = []
    for name, definition in sorted(definitions.items()):
        used = {
            str(rule[field]).lower()
            for rule in definition.get("canonical") or ()
            for field in ("param", "number_param")
            if rule.get(field)
        }
        for when, template in stories.parse_rules(definition.get("labels", "")):
            used.add(when.lower())
            used.update(field.strip().lower() for field in re.findall(r"\{([^{}]+)\}", template))
        if used:
            cases.append(
                f"(events.name = {b.text(name)} AND lowerUTF8(kv.1) IN {b.texts(sorted(used))})"
            )
    noise = b.text("(?i)" + stories.NOISE_KEY.pattern)
    levelish = "positionCaseInsensitiveUTF8(kv.1, 'level') > 0"
    shown = f"(NOT match(kv.1, {noise}) OR {levelish})"
    needed = " OR ".join(cases) or "0"
    # A generic label (stories.Labeler.label) shows at most three parameters, in the event's
    # order. Parameters after the third one that is surely shown (a level, a number, or text of
    # at most 32 characters: its JSON token is at most 34 bytes) cannot change the label, and
    # their one-off values (revenue, balances) would make every event a group of its own. The
    # dictionary's inputs always stay. Dropping parameters never creates a level moment.
    surely = (
        f"{levelish} OR match(kv.2, '^-?[0-9]') OR (startsWith(kv.2, '\"') AND length(kv.2) <= 34)"
    )
    # Per parameter, once: (key and token, kept, needed, surely shown).
    marked = (
        f"arrayFilter(m -> m.2, arrayMap(kv -> (kv, kv.1 != 'seq' AND ({shown} OR {needed}),"
        f" {needed}, toUInt32({shown} AND ({surely}))),"
        " JSONExtractKeysAndValuesRaw(events.raw, 'params')))"
    )
    return (
        f"arrayMap(m -> m.1, arrayFilter((m, before) -> before < 3 OR m.3, {marked},"
        f" arrayMap((m, shown_through) -> shown_through - m.4, {marked},"
        f" arrayCumSum(arrayMap(m -> m.4, {marked})))))"
    )


def labels_sql(b, game_id, start, end, filters, scope, moment, numbers, definitions, players=None):
    # Labels can interpolate arbitrary typed parameters in user templates. Only these events
    # need typed tokens, and SQL groups repeated text inputs before handing them to the labeler.
    tokens = _label_tokens(b, definitions)
    selected_levels = b(numbers, "Array(Int64)")
    first = scope == "first_session"
    extra = (
        f", {_explicit_level()} AS mentioned, "
        f"if(verb = '' AND mentioned IN {selected_levels}, {tokens}, []) AS label_params"
    )
    if first or (filters or {}).get("exclude_returners"):
        source = _cohort(b, game_id, start, end, filters, first, moment, extra, players=players)
        selected = "1" if first else "picked"
    else:
        chosen = Scope(b, game_id, start, end, filters)
        source = f"""
            SELECT events.player AS player, events.client_time AS t, events.event_id AS eid,
                   events.name AS name, events.app_version AS version, ({moment}).1 AS verb {extra}
            FROM {chosen.from_sql}
            PREWHERE verb = '' AND mentioned IN {selected_levels}
            WHERE {chosen.where} AND {IDENTIFIED}{players_in(b, players)}
        """
        selected = "1"
    return f"""
        SELECT mentioned AS number, name, version, label_params, count() AS count,
               min((player, t, eid)) AS first
        FROM ({source})
        WHERE {selected} AND verb = '' AND mentioned IN {selected_levels}
        GROUP BY number, name, version, label_params ORDER BY first
    """


def members_sql(b, source, level, group):
    number = b.integer(level)
    flags = ", ".join(f"if({test}, '{key}', '')" for key, test in GROUPS.items())
    group_sql = b.text(group)
    return f"""
        SELECT player, memberships, has(memberships, {group_sql}) AS member,
               (exit_event, first_exit, latest, latest_sid, began.8, tries, fail_count, completed,
                continued, if(entered AND (number > 1 OR number != {number}),
                              if(earlier, 'returning', 'missing_history'), '')) AS detail
        FROM (
            SELECT *, if(number = {number}, arrayFilter(x -> x != '', [{flags}]),
                     [if(earlier, 'returning', 'missing_history')]) AS memberships,
                   if({group_sql} = 'came_back_later',
                      arrayMax(arrayFilter(x -> began.4 = 0 OR x.1 < began.4, level_events)).2,
                      '') AS first_exit
            FROM ({source})
            WHERE attempts > 0 AND (number = {number} OR (number = {number} + 1 AND entered))
        ) ORDER BY player
    """


def exit_rows_sql(b, game_id, end, filters, scope, exits):
    """Only events needed to describe the listed exits. Each anchor names a contiguous run.

    Duration reads all occurrences of the last exit's session. Each run needs the next six
    events for the next launch and the last non-end event before the run for the gap caption.
    The players' range lets the events sorting key skip other players' granules.
    """
    history = Scope(b, game_id, None, end, journeys._history_filters(filters))
    seeds = b(exits, "Array(Tuple(String, String, String))")
    # A bound list, not arrayMap over the seeds: that form was three times slower.
    players = sorted({player for player, *_ in exits})
    first = f"QUALIFY sid = first_value(sid) OVER ({ORDER})" if scope == "first_session" else ""
    count = journeys.LAUNCH_WITHIN
    return f"""
        SELECT player, sid, eid, t, received, name, version,
               pos BETWEEN exit_first AND exit_end AS exit_run,
               pos BETWEEN first_first AND first_end AS first_run,
               pos > exit_end AND pos <= exit_end + {count} AS exit_follow,
               first_first > 0 AND pos > first_end AND pos <= first_end + {count} AS first_follow,
               pos = before_exit AS before_run,
               sid = exit_sid AS duration,
               exit_run OR first_run OR exit_follow OR first_follow OR before_run
                    OR name IN {tuple(sorted(journeys.WATCHED))} AS needs_params
        FROM (
            SELECT *, maxIf(pos, pos < exit_first AND name != 'session_end')
                       OVER ({PLAYER}) AS before_exit
            FROM (
            SELECT *,
                   maxIf(run_first, eid = exit_id) OVER ({PLAYER}) AS exit_first,
                   maxIf(run_end, eid = exit_id) OVER ({PLAYER}) AS exit_end,
                   maxIf(run_first, eid = first_id) OVER ({PLAYER}) AS first_first,
                   maxIf(run_end, eid = first_id) OVER ({PLAYER}) AS first_end,
                   argMaxIf(sid, pos, eid = exit_id) OVER ({PLAYER}) AS exit_sid
            FROM (
                SELECT *,
                       maxIf(pos, boundary OR pos = 1) OVER (
                           {ORDER} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS run_first,
                       if(next_boundary = 0, max(pos) OVER ({PLAYER}), toUInt64(next_boundary - 1))
                           AS run_end,
                       minIf(pos, boundary) OVER ({AFTER}) AS next_boundary
                FROM (
                    SELECT *, row_number() OVER ({ORDER}) AS pos,
                           sid != lagInFrame(sid, 1, '') OVER ({ORDER}) AS boundary
                    FROM (
                        SELECT events.player AS player, events.session_id AS sid,
                               events.client_time AS t, events.server_time AS received,
                               events.event_id AS eid, events.name AS name,
                               events.app_version AS version, exit_id, first_id
                        FROM {history.from_sql}
                        INNER JOIN (
                            SELECT x.1 AS pid, x.2 AS exit_id, x.3 AS first_id
                            FROM (SELECT arrayJoin({seeds}) AS x)
                        ) AS anchors ON anchors.pid = events.player
                        WHERE {history.where}
                          AND events.player IN {b.texts(players)}
                          AND events.player BETWEEN {b.text(players[0])} AND {b.text(players[-1])}
                        {first}
                    )
                )
            )
            )
        ) WHERE exit_run OR first_run OR exit_follow OR first_follow OR before_run OR duration
        ORDER BY player, pos
    """
