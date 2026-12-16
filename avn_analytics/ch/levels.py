"""Level attempts in ClickHouse.

Three pieces, each the SQL form of what the Levels code works out in Python today:

- `moment_sql`: an event's level moment (started / completed / failed / restarted and the level
  number), as stories.Labeler.level_info decides it: the game's dictionary mappings first (the
  first matching level rule of the version's active rules), then a parameter named after a verb,
  then a level-ish event name with its verb in the name or in an action/status/state value. The
  dictionary is read when the query is built, so an edit applies to the next read; the only
  per-name work done in Python is splitting event names into words (`name_verbs`).
- `blocks_sql`: each player's events in replay order (client time, then event ID) cut into attempt
  blocks at every level start or restart, at each UTC hour and wherever the envelope (session,
  version, build, country, platform, environment) changes: level_rows._blocks without the size
  limits, which only existed to keep SQLite rows small.
- `attempts` / `designs`: the tries at a level joined by ATTEMPT_ID and the level designs behind
  them (level_attempts.attempts / designs), same answers.
"""

import json
import re

from .. import stories
from ..level_attempts import (
    AD_EVENT,
    DESIGN_SORTS,
    LEVEL_EVENT,
    LEVEL_IDS_SHOWN,
    LEVEL_NUMBERS_SHOWN,
    MAX_DESIGNS,
    MAX_ROWS,
    RESULTS,
    _absent,
    _ratio,
    _seconds,
)
from . import filters
from .filters import Binder, Scope

LEVEL_ACTIONS = {
    "level_started": "started",
    "level_completed": "completed",
    "level_failed": "failed",
    "level_restarted": "restarted",
}
HOUR_US = 3_600_000_000
ENVELOPE = ("session_id", "app_version", "build", "country", "platform", "environment")


# --- level moments ----------------------------------------------------------------------------


def name_verbs(names):
    """{event name: the level verb its words name ('' when none)}, for level-ish names only
    (stories.Labeler._level_info splits the name into words; RE2 can't, so Python does it once
    per distinct name)."""
    found = {}
    for name in names:
        if not stories.LEVELISH_KEY.search(name):
            continue
        tokens = [token.lower() for token in re.split(r"[_\W]+|(?<=[a-z])(?=[A-Z])", name) if token]
        found[name] = next(
            (stories.LEVEL_VERBS[token] for token in tokens if token in stories.LEVEL_VERBS), ""
        )
    return found


def event_names(clickhouse, game_id):
    """The distinct event names of a game (a short list)."""
    b = Binder()
    return [
        row[0]
        for row in clickhouse.read(
            f"SELECT DISTINCT name FROM events WHERE game_id = {b.game(game_id)}", b.values
        ).result_rows
    ]


def _python_int(text):
    """SQL: stories._int of a value: a finite whole number as Int64, else NULL (also when it does
    not fit 64 bits, where toInt64 would wrap)."""
    number = filters._python_float(text)
    return (
        "arrayMap(n -> if(isFinite(ifNull(n, nan)) AND n = floor(n)"
        f" AND abs(n) < 9.2e18, toInt64(n), NULL), [{number}])[1]"
    )


def _verb_of(b, text):
    """SQL: the level verb a word names (stories.LEVEL_VERBS), '' when none."""
    words = sorted(stories.LEVEL_VERBS)
    return (
        f"transform(lowerUTF8({text}), {b.texts(words)},"
        f" {b.texts([stories.LEVEL_VERBS[word] for word in words])}, '')"
    )


PAIRS = "arrayZip(mapKeys(events.params), mapValues(events.params))"
LEVEL_KEY = "(?i)" + stories.LEVEL_KEY.pattern


def _level_key_number():
    """SQL: the first whole number among parameters named like a level number (LEVEL_KEY)."""
    return (
        f"arrayFirstOrNull(x -> isNotNull(x), arrayMap(kv -> if(match(kv.1,"
        f" '{filters._sql_quote(LEVEL_KEY)}'), {_python_int('kv.2')}, NULL), {PAIRS}))"
    )


def moment_sql(b, definitions, verbs_by_name):
    """SQL: (verb, number) of an event's level moment, verb '' and number NULL when it is none.

    `verbs_by_name` is name_verbs() of the game's event names."""
    return moment_and_candidate_sql(b, definitions, verbs_by_name)[0]


def moment_and_candidate_sql(b, definitions, verbs_by_name):
    """(moment_sql, candidate_sql): `candidate_sql` is the cheap test (event name and version
    only) that is false for every event whose moment is '' / NULL. A read that wants only level
    moments can put it in WHERE and skip reading the other events' parameters."""
    level_names = sorted(verbs_by_name)
    levelish = f"has({b.texts(level_names)}, events.name)" if level_names else "0"
    name_verb = (
        f"transform(events.name, {b.texts(level_names)},"
        f" {b.texts([verbs_by_name[name] for name in level_names])}, '')"
        if level_names
        else "''"
    )
    key_number = _level_key_number()
    # 1. the dictionary: the first matching rule mapping to a level moment, per version
    mapped, may_map = _mapped_sql(b, definitions, key_number)
    # 2. a parameter named after a verb, holding a whole number
    by_key = (
        f"arrayFirst(x -> x.1 != '' AND isNotNull(x.2), arrayMap(kv -> "
        f"({_verb_of(b, 'kv.1')}, if({levelish} OR positionCaseInsensitiveUTF8(kv.1, 'level') > 0,"
        f" {_python_int('kv.2')}, NULL)), {PAIRS}))"
    )
    # 3. a level-ish name: the verb from its words, else an action/status/state value
    value_verb = (
        f"arrayFirst(v -> v != '', arrayMap(kv -> if(lowerUTF8(kv.1) IN"
        f" ('action', 'status', 'state'), {_verb_of(b, 'kv.2')}, ''), {PAIRS}))"
    )
    by_name = (
        f"if({levelish}, (if({name_verb} != '', {name_verb}, {value_verb}),"
        f" {key_number}), ('', NULL))"
    )
    candidate = f"({levelish} OR {may_map})"
    return (
        f"""if({candidate},
        arrayFirst(x -> x.1 != '' AND isNotNull(x.2), [{mapped}, {by_key}, {by_name}]),
        ('', NULL))""",
        candidate,
    )


def _mapped_sql(b, definitions, key_number):
    """(the first matching level mapping's (verb, number), whether any level mapping is active
    for this event and version) as SQL."""
    branches, active, values = [], [], {}

    def found(b, key):
        """The parameter, read once as a lambda argument: rules share a parameter or two, and
        its SQL repeated in every comparison made these queries slow to plan."""
        return values.setdefault(key, (f"p{len(values)}", filters.lookup(b, key)))[0]

    for name, definition in sorted((definitions or {}).items()):
        own, shared = filters.active_rules(definition)
        rules = (definition or {}).get("canonical") or []
        if not rules:
            continue
        name_sql = f"events.name = {b.text(name)}"
        groups = [
            (
                f"events.app_version = {b.text(version)}",
                [rule for rule in rules if rule.get("app_version") == version],
            )
            for version in own
        ]
        groups.append(
            (f"events.app_version NOT IN {b.texts(own)}" if own else "1", [r for _, r in shared])
        )
        for version_sql, scoped in groups:
            levels = [rule for rule in scoped if rule["action"] in LEVEL_ACTIONS]
            if not levels:
                continue
            active.append(f"({name_sql} AND {version_sql})")
            # Only the first matching level rule counts; without a number it falls through.
            for rule in levels:
                match = filters.canonical_match_sql(b, rule, found=found)
                if rule.get("number_param"):
                    value = found(b, rule["number_param"])
                    number = f"if(isNull({value}), NULL, {_python_int(f'assumeNotNull({value})')})"
                else:
                    number = key_number
                verb = b.text(LEVEL_ACTIONS[rule["action"]])
                branches.append(f"{name_sql} AND {version_sql} AND {match}, ({verb}, {number})")
    mapped = f"multiIf({', '.join(branches)}, ('', NULL))" if branches else "('', NULL)"
    if values:
        names = ", ".join(name for name, _ in values.values())
        arrays = ", ".join(f"[{value}]" for _, value in values.values())
        mapped = f"arrayMap(({names}) -> {mapped}, {arrays})[1]"
    return mapped, ("(" + " OR ".join(active) + ")" if active else "0")


def moments(clickhouse, game_id, definitions, event_ids=None):
    """{event_id: (verb, number) or None} for a game's events (a bounded list when event_ids is
    given; the whole game otherwise, for tests)."""
    b = Binder()
    verbs = name_verbs(event_names(clickhouse, game_id))
    where = f"game_id = {b.game(game_id)}"
    if event_ids is not None:
        where += f" AND event_id IN {b.texts(event_ids)}"
    rows = clickhouse.read(
        f"SELECT event_id, {moment_sql(b, definitions, verbs)} FROM events WHERE {where}",
        b.values,
    ).result_rows
    return {event_id: (moment if moment[0] else None) for event_id, moment in rows}


# --- attempt blocks ---------------------------------------------------------------------------


def blocks_sql(b, game_id, definitions, verbs_by_name, start=None, end=None, chosen=None):
    """SQL: one row per attempt block of the players' events (identified players only): player,
    hour, start and end time, the anchor event and its moment, the envelope, the number of
    events and the level numbers started in the block."""
    scope = Scope(b, game_id, start, end, chosen)
    envelope = {
        "session_id": "nullIf(events.session_id, '')",
        "app_version": "nullIf(events.app_version, '')",
        "build": "nullIf(events.build, '')",
        "country": "events.country",
        "platform": "nullIf(events.platform, '')",
        "environment": "lower(events.environment)",
    }
    # Tuples holding NULL compare as NULL in ClickHouse: compare NULL-free pairs instead.
    same = ", ".join(
        f"(isNull({envelope[name]}), ifNull({envelope[name]}, ''))" for name in ENVELOPE
    )
    moment = moment_sql(b, definitions, verbs_by_name)
    ordered = "PARTITION BY player ORDER BY ct, eid"
    return f"""
        SELECT player, hour, block, min(ct) AS start_time, max(ct) AS end_time,
               argMin(eid, (ct, eid)) AS anchor, argMin(moment, (ct, eid)) AS anchor_moment,
               argMin(envelope, (ct, eid)) AS envelope, count() AS events,
               arraySort(groupUniqArrayIf(moment.2, moment.1 IN ('started', 'restarted')))
                   AS started_levels
        FROM (
            SELECT *, sum(boundary) OVER ({ordered} ROWS UNBOUNDED PRECEDING) AS block
            FROM (
                SELECT *,
                       row_number() OVER ({ordered} ROWS UNBOUNDED PRECEDING) = 1
                       OR moment.1 IN ('started', 'restarted')
                       OR hour != lagInFrame(hour) OVER w
                       OR same != lagInFrame(same) OVER w AS boundary
                FROM (
                    SELECT events.player AS player, events.client_time AS ct,
                           events.event_id AS eid,
                           toStartOfHour(events.client_time) AS hour,
                           ({", ".join(envelope[name] for name in ENVELOPE)}) AS envelope,
                           ({same}) AS same,
                           {moment} AS moment
                    FROM {scope.from_sql}
                    WHERE {scope.where} AND {filters.IDENTIFIED}
                )
                WINDOW w AS ({ordered} ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
            )
        )
        GROUP BY player, hour, block"""


# --- tries at a level, joined by ATTEMPT_ID ---------------------------------------------------


def _value(b, key):
    return f"if({filters.has(b, key)}, {filters.param(b, key)}, NULL)"


def _integer(b, key):
    from .players import sqlite_integer

    return f"if({filters.has(b, key)}, {sqlite_integer(filters.param(b, key))}, NULL)"


def _flag(b, key):
    return f"if({filters.has(b, key)}, lower({filters.param(b, key)}) IN ('1', 'true'), NULL)"


def _token(b, key):
    """The parameter's JSON token in the raw envelope (typed: '"x"' for text, '3' for 3)."""
    return f"JSONExtractRaw(events.raw, 'params', {b.text(key)})"


def _sqlite_order(column):
    """SQL: a sort key ordering values as SQLite's max() orders json_extract values: numbers
    (by value) before text (by bytes). `column` has a `<column>_token` beside it."""
    token = f"{column}_token"
    return (
        f"(startsWith({token}, '\"'), if(startsWith({token}, '\"'), 0,"
        f" toFloat64OrZero({token})), {column})"
    )


def _typed(token):
    """A JSON token as SQLite's json_extract returns the value (NULL when absent)."""
    return None if token in (None, "") else json.loads(token)


def _began(b, scope, level=None):
    """SQL: the event starts an attempt the read selects (`is_level` and `state` are columns)."""
    began = (
        f"is_level AND {filters.has(b, 'STATE')} AND state = 'Started' AND {scope.where}"
        f" AND {filters.has(b, 'ATTEMPT_ID')}"
    )
    if level is not None:
        began += f" AND {_integer(b, 'LEVEL_NUMBER')} = {b.integer(level)}"
    return began


def attempt_results_sql(b, game_id, start, end, chosen):
    """SQL: the player, level number and result of every started attempt, as attempts_sql gives
    them, but only those columns (the difficulty finder's). Leaving out the measures keeps ad
    events and every parameter but the level number out of the read: attempts_sql works them out
    for each level end and ad shown, which made this read about twice as slow when shared."""
    scope = Scope(b, game_id, start, end, chosen)
    state, attempt = filters.param(b, "STATE"), filters.param(b, "ATTEMPT_ID")
    return f"""
        SELECT argMinIf(start_row, at, began).1 AS player,
               argMinIf(start_row, at, began).2 AS level_number,
               multiIf(countIf(state = 'Completed') > 0, 'Completed',
                       countIf(state = 'Failed') > 0, 'Failed', '') AS result
        FROM (
            SELECT 1 AS is_level, {state} AS state, {attempt} AS attempt_id,
                   events.client_time AS at, {_began(b, scope)} AS began,
                   ({filters.PLAYER}, {_integer(b, "LEVEL_NUMBER")}) AS start_row
            FROM {scope.from_sql}
            WHERE events.game_id = {b.game(game_id)} AND events.client_time >= {b.time(start)}
                  AND events.name = {b.text(LEVEL_EVENT)}
                  AND (began OR state IN ('Completed', 'Failed'))
        )
        GROUP BY attempt_id HAVING countIf(began) > 0"""


def attempts_sql(b, game_id, start, end, chosen, level=None):
    """SQL: one row per started attempt (level_attempts._build's `attempts` table)."""
    scope = Scope(b, game_id, start, end, chosen)
    level_name, ad_name = b.text(LEVEL_EVENT), b.text(AD_EVENT)
    state, attempt = filters.param(b, "STATE"), filters.param(b, "ATTEMPT_ID")
    began = _began(b, scope, level)
    picked = (
        f"({filters.PLAYER}, {_integer(b, 'LEVEL_NUMBER')}, {_token(b, 'LEVEL_ID')},"
        f" {_integer(b, 'ATTEMPT')}, {_token(b, 'SOURCE')}, {_integer(b, 'MOVES_START')},"
        f" {_flag(b, 'IS_BOSS_LEVEL')}, {_flag(b, 'IS_HARD_LEVEL')})"
    )

    def best(column):
        return f"coalesce(maxOrNullIf({column}, completed), maxOrNullIf({column}, failed))"

    # The date and dashboard filters select starts. Later ends or ads belong to that same
    # attempt even if they arrive outside the selection or have different envelope fields.
    return f"""
        SELECT * EXCEPT (row) FROM (
        SELECT attempt_id, row.1 AS player, row.2 AS level_number,
               nullIf(row.3, '') AS level_id, row.4 AS attempt, nullIf(row.5, '') AS entry,
               row.6 AS moves_start, row.7 AS boss, row.8 AS hard,
               multiIf(countIf(completed) > 0, 'Completed', countIf(failed) > 0, 'Failed',
                       countIf(gone) > 0, 'Left', 'Open') AS result,
               {best("raw_seconds")} AS seconds, {best("raw_moves_left")} AS moves_left,
               {best("raw_revives")} AS revives, {best("raw_powerups")} AS powerups,
               {best("raw_ads_reported")} AS ads_reported,
               {best("raw_banner_impressions")} AS banner_impressions,
               {best("raw_banner_revenue")} AS banner_revenue,
               nullIf(argMaxIf(reason_token, {_sqlite_order("reason")},
                               gone AND isNotNull(reason)), '') AS left_reason,
               nullIf(argMaxIf(raw_recovered_token, {_sqlite_order("raw_recovered")},
                               gone AND isNotNull(raw_recovered)), '') AS recovered,
               if(countIf(choice) > 0,
                  argMaxIf(ifNull(action_value, ''), (at, ifNull(action_value, '')), choice),
                  NULL) AS action,
               countIf(shown) AS ads,
               minIf(at, began) AS started_at, argMinIf(start_row, at, began) AS row
        FROM (
            SELECT events.name = {level_name} AS is_level, {state} AS state,
                   {attempt} AS attempt_id, events.client_time AS at, {began} AS began,
                   {picked} AS start_row,
                   is_level AND state = 'Completed' AS completed,
                   is_level AND state = 'Failed' AS failed, is_level AND state = 'Left' AS gone,
                   is_level AND state = 'Choice' AS choice,
                   NOT is_level AND state = 'Show' AS shown,
                   {filters.real(b, "SECONDS")} AS raw_seconds,
                   {_integer(b, "MOVES_LEFT")} AS raw_moves_left,
                   {_integer(b, "REVIVES")} AS raw_revives,
                   {_integer(b, "POWERUPS_USED")} AS raw_powerups,
                   {_integer(b, "ADS_SHOWN")} AS raw_ads_reported,
                   {_integer(b, "BANNER_IMPRESSIONS")} AS raw_banner_impressions,
                   {filters.real(b, "BANNER_REVENUE")} AS raw_banner_revenue,
                   {_value(b, "ACTION")} AS action_value, {_value(b, "REASON")} AS reason,
                   {_token(b, "REASON")} AS reason_token,
                   {_value(b, "RECOVERED")} AS raw_recovered,
                   {_token(b, "RECOVERED")} AS raw_recovered_token
            FROM {scope.from_sql}
            WHERE events.game_id = {b.game(game_id)} AND events.client_time >= {b.time(start)}
                  AND events.name IN ({level_name}, {ad_name})
                  AND (began OR completed OR failed OR gone OR choice OR shown)
        )
        GROUP BY attempt_id HAVING countIf(began) > 0)"""


def _missing(clickhouse, game_id, start, end, chosen, level):
    """The sentence level_attempts gives when there is nothing to show, else None."""
    b = Binder()
    scope = Scope(b, game_id, start, end, chosen)
    started = (
        f"events.name = {b.text(LEVEL_EVENT)} AND {filters.has(b, 'STATE')}"
        f" AND {filters.param(b, 'STATE')} = 'Started'"
    )
    total, with_id, first, last = clickhouse.read(
        f"""SELECT count(), countIf({filters.has(b, "ATTEMPT_ID")}),
                   min({_integer(b, "LEVEL_NUMBER")}), max({_integer(b, "LEVEL_NUMBER")})
            FROM {scope.from_sql} WHERE {scope.where} AND {started}""",
        b.values,
    ).result_rows[0]
    if not total:
        return _absent(
            "No level starts in this range. The game may not send LEVEL_ANALYSIS, or nothing "
            "was recorded for these dates and filters."
        )
    if not with_id:
        return _absent(
            "The level starts in this range carry no ATTEMPT_ID, so results can't be matched "
            "to the attempt that produced them."
        )
    return first, last


def _has_attempt_ads(clickhouse, game_id, start):
    b = Binder()
    return bool(
        clickhouse.read(
            f"""SELECT 1 FROM events WHERE game_id = {b.game(game_id)}
                AND name = {b.text(AD_EVENT)} AND client_time >= {b.time(start)}
                AND {filters.has(b, "ATTEMPT_ID")} LIMIT 1""",
            b.values,
        ).result_rows
    )


def _median_sql(values):
    from .sessions import _median

    return _median(values)


def _quantile_sql(values, share):
    """Nearest-rank quantile (level_attempts._quantile) of an array."""
    return (
        f"if(empty({values}), NULL, arraySort({values})"
        f"[greatest(1, toUInt64(ceil({share!r} * length({values}))))])"
    )


def attempts(clickhouse, game_id, start, end, chosen, level, limit=20, result=None):
    """level_attempts.attempts: the tries at one level number, a summary and the latest tries."""
    level = int(level)
    limit = max(1, min(int(limit or 20), MAX_ROWS))
    if result is not None:
        wanted = str(result).capitalize()
        if wanted not in RESULTS:
            raise ValueError(f"result is one of: {', '.join(RESULTS)}.")
        result = wanted
    found = _missing(clickhouse, game_id, start, end, chosen, level)
    if isinstance(found, dict):
        return found
    b = Binder()
    table = attempts_sql(b, game_id, start, end, chosen, level)
    finished = "result IN ('Completed', 'Failed')"
    completed_seconds = "groupArrayIf(seconds, result = 'Completed' AND isNotNull(seconds))"
    completed_moves = "groupArrayIf(moves_left, result = 'Completed' AND isNotNull(moves_left))"
    summary = clickhouse.read(
        f"""SELECT count(), uniqExact(player), countIf(result = 'Completed'),
                   countIf(result = 'Failed'), countIf(result = 'Left'),
                   countIf(result = 'Open'), countIf({finished} AND revives > 0),
                   countIf({finished} AND powerups > 0), avg(ads), sumOrNull(banner_revenue),
                   {_median_sql(completed_seconds)}, {_quantile_sql(completed_seconds, 0.9)},
                   {_median_sql(completed_moves)}, length({completed_moves}),
                   arraySort(x -> (-x.2, x.1), arrayMap(a -> (a, countEqual(
                       groupArrayIf(action, isNotNull(action) AND action != ''), a)),
                       groupUniqArrayIf(action, isNotNull(action) AND action != ''))),
                   countIf({"1" if result is None else f"result = {b.text(result)}"})
            FROM ({table})""",
        b.values,
    ).result_rows[0]
    if not summary[0]:
        first, last = found
        return _absent(
            f"Nobody started level {level} in this range with these filters. Levels started "
            f"here run from {first} to {last}."
        )
    (
        total,
        players,
        completed,
        failed,
        gone,
        idle,
        with_revives,
        with_powerups,
        ads,
        banner_revenue,
        median_seconds,
        p90_seconds,
        median_moves,
        moves_count,
        choices,
        matching,
    ) = summary
    b = Binder()
    table = attempts_sql(b, game_id, start, end, chosen, level)
    designs = clickhouse.read(
        f"""SELECT level_id, count() AS n FROM ({table}) WHERE isNotNull(level_id)
            GROUP BY level_id ORDER BY n DESC, level_id LIMIT {b.integer(LEVEL_IDS_SHOWN)}""",
        b.values,
    ).result_rows
    b = Binder()
    table = attempts_sql(b, game_id, start, end, chosen, level)
    where = "" if result is None else f"WHERE result = {b.text(result)}"
    rows = clickhouse.read(
        f"""SELECT * FROM ({table}) {where}
            ORDER BY started_at DESC, attempt_id LIMIT {b.integer(limit)}""",
        b.values,
    )
    names = rows.column_names
    rows = [dict(zip(names, row, strict=True)) for row in rows.result_rows]
    has_ads = _has_attempt_ads(clickhouse, game_id, start)
    done = completed + failed
    return {
        "available": True,
        "level": level,
        "level_ids": [
            {"level_id": _typed(level_id), "attempts": count} for level_id, count in designs
        ],
        "means": (
            "An attempt is one try at the level (one ATTEMPT_ID). Completed = it was cleared, "
            "Failed = it was lost and not cleared, Left = the player left without a result, "
            "Open = nothing came after the start. completion_rate = Completed / (Completed + "
            "Failed). Seconds and moves_left are for Completed attempts. Revive and power-up "
            "shares are of attempts that ended Completed or Failed. next_action is what the "
            "player chose after the result."
        ),
        "summary": {
            "attempts": total,
            "players": players,
            "results": {
                name: {"attempts": count, "share": _ratio(count, total)}
                for name, count in (
                    ("Completed", completed),
                    ("Failed", failed),
                    ("Left", gone),
                    ("Open", idle),
                )
            },
            "completion_rate": _ratio(completed, done),
            "median_seconds_completed": _seconds(median_seconds),
            "p90_seconds_completed": _seconds(p90_seconds),
            "median_moves_left_completed": _whole(median_moves, moves_count),
            "share_with_revives": _ratio(with_revives, done),
            "share_with_powerups": _ratio(with_powerups, done),
            "average_ads_per_attempt": round(ads, 3) if has_ads else None,
            "banner_revenue": round(banner_revenue, 6) if banner_revenue is not None else None,
            "next_action": dict(choices),
        },
        "ads_note": None
        if has_ads
        else "No ad in this game carries an ATTEMPT_ID, so ads per attempt can't be told.",
        "rows_filter": result,
        "rows_matching": matching,
        "attempts": [_row(row) for row in rows],
    }


def _whole(value, count):
    """statistics.median of whole numbers: the middle one (an int) for an odd count, the mean
    of the middle two (a float) for an even count."""
    if value is None:
        return None
    return int(value) if count % 2 else float(value)


def _row(row):
    shown = {
        "attempt_id": row["attempt_id"],
        "player": row["player"],
        "started_at": filters.timestamp_text(filters.micros(row["started_at"])),
        "try": row["attempt"],
        "result": row["result"],
        "seconds": _seconds(row["seconds"]),
        "moves_start": row["moves_start"],
        "moves_left": row["moves_left"],
        "revives": row["revives"],
        "powerups": row["powerups"],
        "ads": row["ads"],
        "action": row["action"],
        "left_reason": _typed(row["left_reason"]),
        "recovered": _typed(row["recovered"]),
        "came_from": _typed(row["entry"]),
    }
    return {key: value for key, value in shown.items() if value is not None}


def designs(clickhouse, game_id, start, end, chosen, sort=None, min_attempts=30, limit=20):
    """level_attempts.designs: per level design (LEVEL_ID), how hard it plays wherever used."""
    sort = sort or DESIGN_SORTS[0]
    if sort not in DESIGN_SORTS:
        raise ValueError(f"sort is one of: {', '.join(DESIGN_SORTS)}.")
    min_attempts = max(1, int(30 if min_attempts is None else min_attempts))
    limit = max(1, min(int(limit or 20), MAX_DESIGNS))
    found = _missing(clickhouse, game_id, start, end, chosen, None)
    if isinstance(found, dict):
        return found
    b = Binder()
    table = attempts_sql(b, game_id, start, end, chosen)
    seconds = "groupArrayIf(seconds, result = 'Completed' AND isNotNull(seconds))"
    rows = clickhouse.read(
        f"""SELECT level_id, count(), uniqExact(player), countIf(result = 'Completed'),
                   countIf(result = 'Failed'), countIf(result = 'Left'),
                   uniqExact(level_number), countIf(hard), countIf(boss),
                   {_median_sql(seconds)},
                   arraySort(groupUniqArrayIf(assumeNotNull(level_number),
                                              isNotNull(level_number)))
            FROM ({table}) GROUP BY level_id""",
        b.values,
    ).result_rows
    named = [row for row in rows if row[0] is not None]
    if not named:
        return _absent(
            "The level starts in this range carry no LEVEL_ID, so designs can't be told."
        )
    unnamed = sum(row[1] for row in rows if row[0] is None)
    found = []
    for (
        level_id,
        count,
        players,
        completed,
        failed,
        gone,
        numbers,
        hard,
        boss,
        median,
        levels,
    ) in named:
        done = completed + failed
        found.append(
            {
                "level_id": _typed(level_id),
                "attempts": count,
                "players": players,
                "completed": completed,
                "failed": failed,
                "gone": gone,
                "numbers": numbers,
                "hard": hard,
                "boss": boss,
                "median_seconds": median,
                "rate": completed / done if done else None,
                "levels": levels,
            }
        )
    kept = [design for design in found if design["attempts"] >= min_attempts]

    def order(design):
        if sort == "attempts_desc":
            return (-design["attempts"], design["level_id"])
        if sort == "seconds_desc":
            missing = design["median_seconds"] is None
            return (missing, -(design["median_seconds"] or 0), design["level_id"])
        missing = design["rate"] is None
        return (missing, design["rate"] or 0, -design["attempts"], design["level_id"])

    shown = sorted(kept, key=order)[:limit]
    return {
        "available": True,
        "means": (
            "One row per level design (LEVEL_ID). The game reuses a design at many level numbers, "
            "so this pools every try at it wherever it appears, unlike the per-level table, which "
            "splits the same design across level numbers and mixes different designs at one "
            "number over time. completion_rate = Completed / (Completed + Failed); left_share = "
            "Left / attempts; seconds are for Completed attempts."
        ),
        "sort": sort,
        "min_attempts": min_attempts,
        "designs_seen": len(found),
        "designs_with_enough_attempts": len(kept),
        "attempts_without_level_id": unnamed,
        "designs": [
            {
                "level_id": design["level_id"],
                "attempts": design["attempts"],
                "players": design["players"],
                "completion_rate": _ratio(
                    design["completed"], design["completed"] + design["failed"]
                ),
                "left_share": _ratio(design["gone"], design["attempts"]),
                "median_seconds_completed": _seconds(design["median_seconds"]),
                "level_numbers_using_it": design["numbers"],
                "level_numbers": design["levels"][:LEVEL_NUMBERS_SHOWN],
                "hard_share": _ratio(design["hard"], design["attempts"]),
                "boss_share": _ratio(design["boss"], design["attempts"]),
            }
            for design in shown
        ],
    }
