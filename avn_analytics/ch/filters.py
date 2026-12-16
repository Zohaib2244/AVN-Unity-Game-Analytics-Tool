"""The one place a ClickHouse read gets its WHERE clause.

Every page and tool that reads events narrows them the same way: a time range, the dashboard
filters (environment, app version, build, country, platform, each "only these" or "everything
except"), the test-environment exclusion, segments (install source, any event and parameter, the
Players-page chips) and the viewer's time zone for day and hour buckets. Today that lives in
`insights.where` / `insights.Source`, `segments.clause`, `rules.py`, `conditions.py` and
`insights.matches`, written for SQLite; this module is the same vocabulary for the `events` table
of `ch/schema/010_events.sql`, with the same answers (tests/test_ch_filters.py pins them, and
docs/clickhouse/DIFFERENCES.md lists the few places where they differ on purpose).

Values are always bound (`Binder`), never put into the SQL text: event names, parameter keys,
values and players all become `{vN:Type}` placeholders that ClickHouse fills in itself.

Interpretation happens at read time, exactly as today: an event's environment is the one it sent
(lower-cased), else its session's (`session_environments`), else "editor" for the Unity editor
platform, else "unknown", and then the game's environment fixes turn it into another one. Nothing
here ever changes a stored event.
"""

import math
from datetime import UTC, date, datetime

from .. import models

TEST_ENVIRONMENTS = ("editor", "development", "test", "debug")
# Dashboard filter keys (models.Filters, web/src/lib/filters.ts filterBody) -> dimension.
FILTER_FIELDS = {
    "environments": "environment",
    "app_versions": "app_version",
    "builds": "build",
    "countries": "country",
    "platforms": "platform",
}
EXCLUDE_FIELDS = {
    "exclude_app_versions": "app_version",
    "exclude_builds": "build",
    "exclude_countries": "country",
    "exclude_platforms": "platform",
}
# The envelope as the dashboard shows it. Values are stored as sent; an envelope field an old row
# lacks is stored as '' (or NULL) and reads as "unknown", as SQLite's coalesce(..., 'unknown').
DIMENSIONS = {
    "app_version": "if(events.app_version = '', 'unknown', events.app_version)",
    "build": "if(events.build = '', 'unknown', events.build)",
    "country": "ifNull(events.country, 'unknown')",
    "platform": "if(events.platform = '', 'unknown', events.platform)",
}
PLAYER = "events.player"
IDENTIFIED = "events.player != ''"
# NULL for an event that names no session (only rows from before session IDs were required).
SESSION = "nullIf(events.session_id, '')"
NUMERIC_TYPES = "('Int64', 'UInt64', 'Double')"
# RFC 8259 numbers (what SQLite's json_valid accepts after trim(), and what a JSON number
# parameter is stored as by the ingest app).
JSON_NUMBER = r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?$"
MAX_REAL = "1.7976931348623157e308"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Binder:
    """Collects bound values for one query: each call returns the placeholder to put in the SQL.

    Pass `binder.values` as the query's parameters (ClickHouse binds them on the server)."""

    def __init__(self, prefix="v"):
        self.prefix = prefix
        self.values = {}

    def __call__(self, value, kind):
        name = f"{self.prefix}{len(self.values)}"
        self.values[name] = value
        return f"{{{name}:{kind}}}"

    def text(self, value):
        return self(str(value), "String")

    def texts(self, values):
        return self([str(value) for value in values], "Array(String)")

    def number(self, value):
        return self(float(value), "Float64")

    def integer(self, value):
        return self(int(value), "Int64")

    def game(self, game_id):
        return self(str(game_id), "UUID")

    def time(self, value):
        """A time (models.timestamp() text, an ISO day or a datetime) as DateTime64(6, 'UTC')."""
        return f"fromUnixTimestamp64Micro({self.integer(micros(value))}, 'UTC')"


# The microseconds the Date type covers: 1970-01-01 up to (not including) 2149-06-06.
_DATES = (0, 5_662_224_000_000_000)


def micros(value):
    """Microseconds since the epoch of models.timestamp() text, an ISO date or a datetime.

    Text without a zone is UTC, as SQLite compared it (the stored times are all UTC)."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    else:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    delta = moment.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def timestamp_text(us):
    """models.timestamp() text of microseconds since the epoch (for answers that show times)."""
    from datetime import timedelta

    return models.timestamp(_EPOCH + timedelta(microseconds=int(us)))


# --- parameters -------------------------------------------------------------------------------


def param(b, key):
    """The parameter's value as text (as sent; numbers as their JSON text). '' when absent: test
    `has(b, key)` where an absent value must not count."""
    return f"events.params[{b.text(key)}]"


def has(b, key):
    return f"mapContains(events.params, {b.text(key)})"


def typed_number(b, key):
    """True when the parameter was sent as a JSON number (not as text that looks like one). Reads
    the raw envelope, so callers put it behind a cheaper test (ClickHouse short-circuits AND/OR)."""
    return f"JSONType(events.raw, 'params', {b.text(key)}) IN {NUMERIC_TYPES}"


def sqlite_real(text):
    """SQLite's CAST(text AS REAL): the longest leading number, else 0 (spaces before it are fine,
    as in SQLite)."""
    pattern = r"^ *[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    return f"toFloat64OrZero(trimLeft(extract({text}, '{_sql_quote(pattern)}')))"


def real(b, key):
    """SQLite's CAST(json_extract(params, key) AS REAL): NULL when the parameter is absent, the
    number when it was sent as one, else the leading number of its text (0 when none)."""
    value = param(b, key)
    return f"if({has(b, key)}, {sqlite_real(value)}, NULL)"


def _sql_quote(text):
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --- event rules (rules.py: player rules and columns, chips, group behaviours) ----------------


def rule_test_sql(b, key, op, value):
    """rules.test_sql: one parameter test (eq ne gt gte lt lte contains exists)."""
    text, present = param(b, key), has(b, key)
    if op == "exists":
        return present
    number = _float(value)
    if op in ("eq", "ne"):
        same = f"{text} = {b.text(value)}"
        if number is not None and math.isfinite(number):
            # A number sent as a number equals a numeric value; text never equals a number.
            same = (
                f"({same} OR (toFloat64OrNull({text}) = {b.number(number)}"
                f" AND {typed_number(b, key)}))"
            )
        same = f"({present} AND {same})"
        return same if op == "eq" else f"({present} AND NOT {same})"
    if op == "contains":
        return f"({present} AND positionCaseInsensitive({text}, {b.text(value)}) > 0)"
    if op in ("gt", "gte", "lt", "lte"):
        if number is None:
            raise ValueError("Compare with a number")
        symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        return f"ifNull({rule_number(b, key)} {symbol} {b.number(number)}, 0)"
    raise ValueError(f"Unknown operator {op}")


def rule_number(b, key):
    """SQL: the parameter as rules.py reads a number (CAST(... AS REAL) behind rules._is_number):
    a JSON number, or text made only of digits, '.' and '-'; NULL otherwise."""
    text, present = param(b, key), has(b, key)
    digits = f"match({text}, '^[0-9.\\\\-]+$')"
    return (
        f"multiIf(NOT {present}, NULL, {digits}, {sqlite_real(text)},"
        f" isNotNull(toFloat64OrNull({text})) AND {typed_number(b, key)},"
        f" toFloat64OrNull({text}), NULL)"
    )


def rule_sql(b, rule):
    """rules.condition_sql: the event, its optional parameter test and every further `tests`."""
    parts = [f"events.name = {b.text(rule['event'])}"]
    tests = [rule] if rule.get("param") else []
    tests += [test for test in rule.get("tests") or () if test.get("param")]
    for test in tests:
        parts.append(rule_test_sql(b, test["param"], test.get("op") or "eq", test.get("value", "")))
    return "(" + " AND ".join(parts) + ")"


# --- condition trees (conditions.py: highlights and event activity) ---------------------------


def condition_sql(b, node):
    """conditions.condition_sql for a validated condition tree (models.EventConditionGroup)."""
    if "conditions" in node:
        join = " AND " if node["match"] == "all" else " OR "
        return "(" + join.join(condition_sql(b, child) for child in node["conditions"]) + ")"
    op, value = node["op"], node["value"]
    if node["field"] == "event":
        if op == "contains":
            return f"positionCaseInsensitive(events.name, {b.text(value)}) > 0"
        return f"events.name {'=' if op == 'eq' else '!='} {b.text(value)}"
    key = node["param"]
    text, present = param(b, key), has(b, key)
    if op == "exists":
        return present
    if op == "missing":
        return f"NOT {present}"
    if op == "contains":
        test = f"positionCaseInsensitive({text}, {b.text(value)}) > 0"
    elif op in ("eq", "ne"):
        test = f"{text} = {b.text(value)}"
        numeric = _condition_number(value)
        if numeric is not None:
            test = (
                f"({test} OR (toFloat64OrNull({text}) = {b.number(numeric)}"
                f" AND {typed_number(b, key)}))"
            )
        if op == "ne":
            test = f"NOT {test}"
    else:
        symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        # A JSON number, or text that is one after trimming spaces (numbers are stored as their
        # JSON text, so the same test covers both).
        trimmed = f"trimBoth({text})"
        number = f"toFloat64OrNull({trimmed})"
        test = (
            f"match({trimmed}, '{_sql_quote(JSON_NUMBER)}') AND abs({number}) <= {MAX_REAL}"
            f" AND {number} {symbol} {b.number(float(value))}"
        )
    return f"({present} AND {test})"


def _condition_number(value):
    from ..conditions import numeric_value

    return numeric_value(value)


# --- funnel steps (insights.matches) ----------------------------------------------------------

# What Python's float() reads, for the funnel step comparison: a decimal number, inf or nan, with
# spaces around it.
PYTHON_FLOAT = r"^\s*[+-]?(([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?|inf|infinity|nan)\s*$"


def _python_float(text):
    return (
        f"if(match({text}, '(?i){_sql_quote(PYTHON_FLOAT)}'),"
        f" toFloat64OrNull(lower(trimBoth({text}, ' \\t\\n\\r\\x0b\\x0c'))), NULL)"
    )


def step_sql(b, step):
    """insights.matches: the event name, then an optional parameter condition (an empty "equals"
    value means any value)."""
    name = f"events.name = {b.text(step['event'])}"
    key = step.get("param")
    if not key:
        return name
    present = has(b, key)
    op, wanted = step.get("op") or "eq", step.get("value", "")
    if op == "exists" or (op == "eq" and wanted == ""):
        return f"({name} AND {present})"
    text = param(b, key)
    if op in ("eq", "ne"):
        right = _float(wanted)
        if right is None:
            same = f"{text} = {b.text(wanted)}"
        else:
            left = _python_float(text)
            right_sql = b(right, "Float64") if math.isfinite(right) else _special(b, right)
            same = f"if(isNotNull({left}), {left} = {right_sql}, {text} = {b.text(wanted)})"
        test = same if op == "eq" else f"NOT ({same})"
    elif op == "contains":
        test = f"positionCaseInsensitiveUTF8({text}, {b.text(wanted)}) > 0"
    else:
        right = _float(wanted)
        if right is None:
            return "0"
        symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        right_sql = b(right, "Float64") if math.isfinite(right) else _special(b, right)
        test = f"ifNull({_python_float(text)} {symbol} {right_sql}, 0)"
    return f"({name} AND {present} AND {test})"


def _special(b, value):
    text = "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
    return f"toFloat64({b.text(text)})"


# --- dictionary mappings ----------------------------------------------------------------------


def lookup(b, key):
    """stories._lookup: the parameter by exact name, else the first one whose name matches it
    case-insensitively; NULL when none does."""
    lowered = b.text(key.lower())
    return (
        f"if({has(b, key)}, {param(b, key)},"
        f" arrayFirstOrNull(kv -> lowerUTF8(kv.1) = {lowered},"
        f" arrayZip(mapKeys(events.params), mapValues(events.params))).2)"
    )


def canonical_match_sql(b, rule, version="events.app_version", found=lookup):
    """stories._canonical_match: does an event match one canonical mapping rule (the event name
    is the caller's)? The parameter is found by name, case-insensitively when the exact name is
    absent, as stories._lookup does; `found(b, key)` gives its SQL."""
    tests = []
    if rule.get("app_version"):
        tests.append(f"{version} = {b.text(rule['app_version'])}")
    key = rule.get("param") or ""
    if key:
        value = found(b, key)
        present = f"isNotNull({value})"
        op = rule.get("op") or "eq"
        wanted = str(rule.get("value", ""))
        if op == "exists":
            tests.append(present)
        elif op == "contains":
            tests.append(
                f"{present} AND positionUTF8(lowerUTF8(assumeNotNull({value})),"
                f" lowerUTF8({b.text(wanted)})) > 0"
            )
        else:
            symbol = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}.get(op)
            if symbol is None:
                return "0"
            right = _float(wanted)
            left = _python_float(f"assumeNotNull({value})")
            lowered = f"lowerUTF8(assumeNotNull({value}))"
            if right is None:
                compare = f"{lowered} {symbol} {b.text(wanted.lower())}"
            else:
                right_sql = b(right, "Float64") if math.isfinite(right) else _special(b, right)
                compare = (
                    f"if(isNotNull({left}), {left} {symbol} {right_sql},"
                    f" {lowered} {symbol} {b.text(wanted.lower())})"
                )
            tests.append(f"{present} AND {compare}")
    return "(" + " AND ".join(tests) + ")" if tests else "1"


def active_rules(definition):
    """stories.active_mappings, but for every version at once: (rule, versions it applies to).

    A version with rules of its own uses only those; every other version uses the shared rules."""
    from ..stories import active_mappings

    rules = (definition or {}).get("canonical") or []
    own = sorted({rule["app_version"] for rule in rules if rule.get("app_version")})
    shared = active_mappings(definition, None)
    return own, shared


def canonical_sql(b, definitions, actions=None):
    """SQL: the first canonical action an event maps to under the game's dictionary (as
    stories.Labeler.canonical returns them, in rule order), or '' when none. `actions` keeps only
    rules for those actions (others are skipped, as if absent)."""
    branches = []
    for name, definition in sorted((definitions or {}).items()):
        own, shared = active_rules(definition)
        rules = list(enumerate((definition or {}).get("canonical") or []))
        if not rules:
            continue
        name_sql = f"events.name = {b.text(name)}"
        for version in own:
            scoped = [rule for _, rule in rules if rule.get("app_version") == version]
            version_sql = f"events.app_version = {b.text(version)}"
            for rule in scoped:
                if actions is None or rule["action"] in actions:
                    match = canonical_match_sql(b, rule)
                    branches.append((f"{name_sql} AND {version_sql} AND {match}", rule["action"]))
        not_own = f"events.app_version NOT IN {b.texts(own)}" if own else "1"
        for _, rule in shared:
            if actions is None or rule["action"] in actions:
                match = canonical_match_sql(b, rule)
                branches.append((f"{name_sql} AND {not_own} AND {match}", rule["action"]))
    if not branches:
        return "''"
    parts = ", ".join(f"{test}, {b.text(action)}" for test, action in branches)
    return f"multiIf({parts}, '')"


# --- environment ------------------------------------------------------------------------------


def environment_sql(b, game_id):
    """(expression, join): what the dashboard counts an event's environment as, and the JOIN that
    expression needs (the environment each session declared). Put the join after `FROM events`.

    The environment fixes are read inside the query, oldest first; the first that matches the
    reported environment (and its version and build, when the fix names them) wins."""
    game = b.game(game_id)
    join = (
        "LEFT JOIN (SELECT session_id, argMax(environment, row_version) AS declared"
        f" FROM session_environments WHERE game_id = {game} GROUP BY session_id)"
        " AS session_env ON session_env.session_id = events.session_id"
    )
    reported = (
        "coalesce(lower(events.environment), nullIf(session_env.declared, ''),"
        " if(events.platform = 'editor', 'editor', NULL), 'unknown')"
    )
    fixes = (
        "(SELECT arrayMap(f -> tupleElement(f, 2), arraySort(f -> tupleElement(f, 1),"
        " groupArray((id, (from_environment, app_version, build, to_environment)))))"
        f" FROM environment_fixes FINAL WHERE game_id = {game})"
    )
    found = (
        f"arrayFirstIndex(f -> f.1 = reported_environment"
        f" AND (isNull(f.2) OR f.2 = events.app_version)"
        f" AND (isNull(f.3) OR f.3 = events.build), {fixes})"
    )
    expression = (
        f"if(({found} AS fix_index) = 0, ({reported} AS reported_environment),"
        f" {fixes}[fix_index].4)"
    )
    return expression, join


# --- segments (segments.py, player_chips.py) --------------------------------------------------


def _game_events(b, game_id):
    return f"events.game_id = {b.game(game_id)}"


def _in_list(b, expression, values):
    return f"{expression} IN {b.texts(values)}"


def segment_sql(b, game_id, condition):
    """segments.clause: a condition on the player of each event, over everything they ever sent.

    An event condition keeps players who sent the event (with one of the parameter values); an
    aggregate condition keeps players whose per-player measure is between min and max; a player
    list keeps those players. Events without a player never pass a segment."""
    if "players" in condition:
        return f"({IDENTIFIED} AND {PLAYER} IN {b.texts(condition['players'])})"
    if "aggregate" in condition:
        return _aggregate_sql(b, game_id, condition)
    if "cost" in condition or "churn" in condition:
        raise ValueError("Resolve cost and churn conditions to player lists first")
    tests = [_game_events(b, game_id), f"events.name = {b.text(condition['event'])}", IDENTIFIED]
    if condition.get("param"):
        key = condition["param"]
        tests.append(f"{has(b, key)} AND {_in_list(b, param(b, key), condition['values'])}")
    inner = f"SELECT player FROM events WHERE {' AND '.join(tests)}"
    operator = "NOT IN" if condition.get("missing") else "IN"
    return f"({IDENTIFIED} AND {PLAYER} {operator} ({inner}))"


def _aggregate_sql(b, game_id, condition):
    from ..segments import money

    tests = [_game_events(b, game_id), IDENTIFIED]
    if condition.get("events"):
        tests.append(_in_list(b, "events.name", condition["events"]))
    for key, values in condition.get("tests") or []:
        tests.append(f"{has(b, key)} AND {_in_list(b, param(b, key), values)}")
    if condition.get("rule"):
        tests.append(rule_sql(b, condition["rule"]))
    measure = condition["aggregate"]
    params = condition.get("params") or []
    scale = (lambda value: money(value)) if measure == "sum" else (lambda value: value)
    if measure == "count":
        expression = "count()"
    elif measure == "sum":
        total = " + ".join(f"ifNull({real(b, key)}, 0)" for key in params)
        expression = f"round(sum({total}), 6)"
    elif measure == "max":
        expression = f"max({real(b, params[0])})"
    elif measure == "days":
        expression = "uniqExact(toDate(events.client_time))"
    elif measure == "sessions":
        expression = f"uniqExact({SESSION})"
    elif measure == "first_seen":
        expression = "min(events.client_time)"
    elif measure == "last_seen":
        expression = "max(events.client_time)"
    else:
        raise ValueError("Unknown measure.")
    times = measure in ("first_seen", "last_seen")

    def bound(value):
        return b.time(value) if times else b.number(scale(value))

    having = []
    if condition.get("min") is not None:
        having.append(f"{expression} >= {bound(condition['min'])}")
    if condition.get("max") is not None:
        # first and last seen give a day after the range, so the upper end is exclusive
        having.append(f"{expression} {'<' if times else '<='} {bound(condition['max'])}")
    where = " AND ".join(tests)
    if condition.get("zero_when_missing") and not condition.get("min"):
        # "earned at most $X" keeps players who never earned anything too
        over = (
            f"SELECT player FROM events WHERE {where} GROUP BY player"
            f" HAVING {expression} > {bound(condition['max'])}"
        )
        return f"({IDENTIFIED} AND {PLAYER} NOT IN ({over}))"
    inner = f"SELECT player FROM events WHERE {where} GROUP BY player"
    if having:
        inner += f" HAVING {' AND '.join(having)}"
    operator = "NOT IN" if condition.get("missing") else "IN"
    return f"({IDENTIFIED} AND {PLAYER} {operator} ({inner}))"


def player_group(chips):
    """The segment conditions of a Players-page group (player_chips.conditions). Cost and
    paid-back chips need other data: resolve them first (player_chips.resolve_costs)."""
    from ..player_chips import conditions

    return conditions(list(chips))


# --- the whole filter -------------------------------------------------------------------------


class Scope:
    """One read's events: a game, a time range and the dashboard filters, as SQL.

    `from_sql` is what follows FROM (the events table, joined to the session environments when
    the read needs them), `where` the condition. Columns are named `events.<column>`, and
    `dimension(name)` gives a dashboard dimension's value (`environment` included)."""

    def __init__(
        self,
        b,
        game_id,
        start=None,
        end=None,
        filters=None,
        *,
        column="client_time",
        environment=False,
    ):
        self.b = b
        self.game_id = str(game_id)
        filters = dict(filters or {})
        if filters.get("player_group"):
            chips = filters.pop("player_group")
            filters["segments"] = [*filters.get("segments", []), *player_group(chips)]
        self.filters = filters
        needs = environment or bool(
            filters.get("environments") or filters.get("exclude_environments")
        )
        self._environment = environment_sql(b, game_id) if needs else None
        clauses = [_game_events(b, game_id)]
        # event_date only prunes the scan; a bound outside the Date type's years (an all-time
        # read's 1900 / 2299) would wrap, so it is left to the time test.
        if start is not None:
            clauses.append(f"events.{column} >= {b.time(start)}")
            if column == "client_time" and _DATES[0] <= micros(start) < _DATES[1]:
                clauses.append(f"events.event_date >= toDate({b.time(start)})")
        if end is not None:
            clauses.append(f"events.{column} < {b.time(end)}")
            if column == "client_time" and _DATES[0] <= micros(end) < _DATES[1]:
                clauses.append(f"events.event_date <= toDate({b.time(end)})")
        clauses += self.filter_clauses()
        self.where = " AND ".join(clauses)

    @property
    def from_sql(self):
        return "events" + (f" {self._environment[1]}" if self._environment else "")

    def dimension(self, name):
        if name == "environment":
            if not self._environment:
                raise ValueError("Ask Scope for environment=True to read the environment")
            return self._environment[0]
        return DIMENSIONS[name]

    def filter_clauses(self):
        """The filters without the time range (insights.filter_conditions)."""
        b, filters, clauses = self.b, self.filters, []
        for key, dimension in FILTER_FIELDS.items():
            values = filters.get(key) or []
            if values:
                clauses.append(f"{self.dimension(dimension)} IN {b.texts(values)}")
        excluded = filters.get("exclude_environments") or []
        if excluded:
            clauses.append(f"{self.dimension('environment')} NOT IN {b.texts(excluded)}")
        for condition in filters.get("segments") or []:
            clauses.append(segment_sql(b, self.game_id, condition))
        for key, dimension in EXCLUDE_FIELDS.items():
            values = filters.get(key) or []
            if values:
                clauses.append(f"{self.dimension(dimension)} NOT IN {b.texts(values)}")
        return clauses


def local_day(b, offset_minutes=0, column="events.client_time"):
    """The calendar day of a time in the viewer's fixed offset (insights.day_expression)."""
    offset = int(offset_minutes)
    if not -840 <= offset <= 840:
        raise ValueError("Invalid timezone offset")
    return f"toDate(addMinutes({column}, {b.integer(offset)}))"


def local_hour(b, offset_minutes=0, column="events.client_time"):
    """The start of the hour of a time in the viewer's fixed offset."""
    offset = int(offset_minutes)
    if not -840 <= offset <= 840:
        raise ValueError("Invalid timezone offset")
    return f"toStartOfHour(addMinutes({column}, {b.integer(offset)}))"


def python_round(expression, digits=1):
    """SQL: Python's round(x, digits) of a Float64 expression, exactly (round half to even on the
    binary value, so round(0.35, 1) is 0.3 as in Python, not 0.4 as ClickHouse's round gives)."""
    return f"({python_round_scaled(expression, digits)} / {float(10**digits)!r})"


def python_round_scaled(expression, digits=1):
    """SQL: round(x * 10**digits) as Python's round(x, digits) decides it, as a Float64 integer.

    x * 10**digits is computed with its rounding error (Dekker's product, plain IEEE operations),
    and only a product that lands exactly on .5 looks at that error to decide which way the true
    value lies; everything else rounds half to even like Python."""
    scale = float(10**digits)
    decide = (
        "(p_, e_) -> if(p_ - floor(p_) = 0.5 AND e_ != 0,"
        " if(e_ > 0, floor(p_) + 1, floor(p_)), roundBankers(p_))"
    )
    product = f"arrayMap(x_ -> (x_ * {scale!r}, {_dekker(scale)}), [toFloat64({expression})])[1]"
    return f"arrayMap({decide}, [{product}.1], [{product}.2])[1]"


def _dekker(scale):
    """SQL on x_: the exact error e of x_ * scale in floating point (x_ * scale = p + e)."""
    split = 134217729.0  # 2**27 + 1, Veltkamp's splitter
    c = f"({split!r} * x_)"
    ahi = f"({c} - ({c} - x_))"
    alo = f"(x_ - {ahi})"
    sc = f"({split!r} * {scale!r})"
    bhi = f"({sc} - ({sc} - {scale!r}))"
    blo = f"({scale!r} - {bhi})"
    p = f"(x_ * {scale!r})"
    return f"((({ahi} * {bhi} - {p}) + {ahi} * {blo} + {alo} * {bhi}) + {alo} * {blo})"
