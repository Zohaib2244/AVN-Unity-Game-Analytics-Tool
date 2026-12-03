"""Turns raw events into readable stories: "Played levels 1–10, completed all".

An event gets a human label (from the game's dictionary, or a sensible automatic one), runs of
level events are folded into one line, noise is dropped, and sessions become chapters. Journeys
(many players at once) group players by the shape of their story.
"""

import json
import math
import re
from collections import Counter
from datetime import datetime
from functools import lru_cache
from statistics import median

from . import readbudget, session_state
from .session_state import SessionState

LEVEL_VERBS = {
    "started": "started",
    "start": "started",
    "begin": "started",
    "completed": "completed",
    "complete": "completed",
    "finished": "completed",
    "won": "completed",
    "win": "completed",
    "passed": "completed",
    "failed": "failed",
    "fail": "failed",
    "lost": "failed",
    "lose": "failed",
    "restarted": "restarted",
    "restart": "restarted",
    "retried": "restarted",
    "retry": "restarted",
}
VERB_TEXT = {
    "started": "Started",
    "completed": "Completed",
    "failed": "Failed",
    "restarted": "Restarted",
}
LEVEL_KEY = re.compile(r"^(level(_?(number|num|id|index))?|number)$", re.I)
LEVELISH_KEY = re.compile(r"level", re.I)
NOISE_KEY = re.compile(r"(time|duration|second|score|timestamp|_ts$|^ts$|id$)", re.I)
HIDDEN_PARAMS = {"seq"}
BOUNDARY_EVENTS = {"session_start", "session_end"}
CHAPTER_STATE = ("seconds", "away_seconds", "status", "end_reason", "trips")
MEMO_LIMIT = 4096
# isinstance(value, int | float) builds the union on every call; this tuple is the same test.
NUMBER_TYPES = (int, float)


class _Memo(dict):
    """A scan must not retain a decoded payload/caption for every unique SDK event."""

    def __init__(self, limit=None):
        super().__init__()
        self.limit = MEMO_LIMIT if limit is None else limit

    def __setitem__(self, key, value):
        if len(self) >= self.limit:
            self.clear()
        super().__setitem__(key, value)


def _parameter_key(params, fields):
    # Event parameters are scalars. Preserve types (1, 1.0 and "1" can render differently),
    # with the old JSON representation available for historical/non-SDK structured values.
    values = tuple(map(params.__getitem__, fields))
    try:
        hash(values)
    except TypeError:
        return json.dumps(values)
    return tuple(map(type, values)), values


FRIENDLY_SDK = {
    "first_open": "First open",
    "session_start": "Session started",
    "session_end": "Session ended",
}
# The shared moments the dashboards understand. A game's own events are mapped onto these in the
# dictionary ("counts as"); the Mappings page is built from this list.
CONCEPTS = [
    {
        "key": "session_start",
        "label": "Session start",
        "summary": "The player opens or returns to the game.",
        "used_by": ["Retention"],
        "needs": "",
    },
    {
        "key": "level_started",
        "label": "Level started",
        "summary": "The player begins a level.",
        "used_by": ["Levels", "Player stories", "Journeys"],
        "needs": "level number",
    },
    {
        "key": "level_completed",
        "label": "Level completed",
        "summary": "The player finishes a level.",
        "used_by": ["Levels", "Player stories", "Journeys"],
        "needs": "level number",
    },
    {
        "key": "level_failed",
        "label": "Level failed",
        "summary": "The player loses or fails a level.",
        "used_by": ["Levels", "Player stories", "Journeys"],
        "needs": "level number",
    },
    {
        "key": "level_restarted",
        "label": "Level restarted",
        "summary": "The player retries a level without leaving it.",
        "used_by": ["Levels", "Player stories", "Journeys"],
        "needs": "level number",
    },
]
CONCEPT_KEYS = [concept["key"] for concept in CONCEPTS]
DUPLICATE_SECONDS = 3
BIG_GAP_SECONDS = 1800
MAX_SEGMENT_EVENTS = 400


@lru_cache(maxsize=256)
def humanize(name):
    """MM_ANALYSIS -> "MM", POWERUP_CONSUMED -> "Powerup consumed", levelStart -> "Level start"."""
    if name in FRIENDLY_SDK:
        return FRIENDLY_SDK[name]
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)
    words = [word for word in text.split("_") if word]
    if len(words) > 1 and words[-1].upper() == "ANALYSIS":
        words = words[:-1]
    if not words:
        return name
    rendered = [word if (word.isupper() and len(word) <= 3) else word.lower() for word in words]
    first = rendered[0]
    rendered[0] = first if first.isupper() and len(first) <= 3 else first.capitalize()
    return " ".join(rendered)


def _int(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # "Infinity", "NaN" and the like are not level numbers (int() would raise on them).
    if not math.isfinite(number):
        return None
    return int(number) if number == int(number) else None


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _lookup(params, key):
    if key in params:
        return params[key]
    lowered = key.lower()
    for name, value in params.items():
        if name.lower() == lowered:
            return value
    return None


def parse_rules(text):
    """Dictionary label lines, e.g. 'Started => Started level {Started}', '* => Opened menu'."""
    rules = []
    for line in (text or "").splitlines():
        if "=>" not in line:
            continue
        when, _, body = line.partition("=>")
        when, body = when.strip(), body.strip()
        if when and body:
            rules.append((when, body))
    return rules


def _canonical_match(rule, params, app_version=None):
    if rule.get("app_version") and rule["app_version"] != app_version:
        return False
    param = rule.get("param") or ""
    if not param:
        return True
    actual = _lookup(params, param)
    op = rule.get("op") or "eq"
    if op == "exists":
        return actual is not None
    if actual is None:
        return False
    wanted = rule.get("value", "")
    if op == "contains":
        return str(wanted).lower() in str(actual).lower()
    left, right = _number(actual), _number(wanted)
    if left is None or right is None:
        left, right = str(actual).lower(), str(wanted).lower()
    return {
        "eq": left == right,
        "ne": left != right,
        "gt": left > right,
        "gte": left >= right,
        "lt": left < right,
        "lte": left <= right,
    }.get(op, False)


def active_mappings(definition, app_version=None):
    """A version's rules replace the shared rules for this event; other events still inherit."""
    rules = list(enumerate((definition or {}).get("canonical", [])))
    scoped = [
        (index, rule)
        for index, rule in rules
        if app_version and rule.get("app_version") == app_version
    ]
    return scoped or [(index, rule) for index, rule in rules if not rule.get("app_version")]


class Labeler:
    """Names events for people. definitions is the game's event dictionary."""

    def __init__(self, definitions=None):
        self.definitions = definitions or {}
        self._level_fields = _Memo()
        self._level_meanings = _Memo(8 * MEMO_LIMIT)
        self._level_names = _Memo()
        self._display_fields = _Memo()
        self._hidden = {}  # name -> hidden (one entry per event name)

    def display_key(self, name, params, app_version=None, *, label=False):
        """Caption inputs, excluding metadata the caption ignores.

        Explicit label placeholders/conditions and canonical mapping inputs always count,
        even when they name otherwise ignored metadata. Keep order for case-insensitive
        lookups and the first three displayed parameters.
        """
        shape = (name, app_version, tuple(params), label)
        found = self._display_fields.get(shape)
        if found is None:
            definition = self.definitions.get(name) or {}
            needed = {
                str(rule[field]).lower()
                for _, rule in active_mappings(definition, app_version)
                for field in ("param", "number_param")
                if rule.get(field)
            }
            for when, body in parse_rules(definition.get("labels", "")):
                needed.add(when.lower())
                needed.update(field.strip().lower() for field in re.findall(r"\{([^{}]+)\}", body))
            fields = tuple(
                field
                for field in params
                if field not in HIDDEN_PARAMS
                and (
                    field.lower() in needed
                    or not NOISE_KEY.search(field)
                    or LEVELISH_KEY.search(field)
                )
            )
            required = tuple(
                field
                for field in fields
                if field.lower() in needed
                or LEVEL_KEY.match(field)
                or field.lower() in LEVEL_VERBS
                or (LEVELISH_KEY.search(name) and field.lower() in ("action", "status", "state"))
            )
            # Whether each field's name mentions a level depends on the name only: once per shape.
            levelish = tuple(bool(LEVELISH_KEY.search(field)) for field in fields)
            # The fields of a label's key for each choice of shown fields (a handful per shape).
            found = self._display_fields[shape] = (fields, required, levelish, {})
        fields, required, levelish, merged = found
        order = ()
        if label:
            # Generic labels stop after three displayed parts. Later snapshot values cannot
            # change that caption, but explicit templates/mappings still keep all their inputs.
            shown = []
            for field, named_level in zip(fields, levelish, strict=True):
                value = params[field]
                if (
                    named_level
                    or isinstance(value, NUMBER_TYPES)
                    or isinstance(value, str)
                    and (len(value) <= 32 or _number(value) is not None)
                ):
                    shown.append(field)
                    if len(shown) == 3:
                        break
            order = tuple(shown)
            fields = merged.get(order)
            if fields is None:
                fields = merged[order] = tuple(dict.fromkeys((*required, *shown)))
        return name, app_version, order, fields, _parameter_key(params, fields)

    def hidden(self, name):
        found = self._hidden.get(name)
        if found is None:
            found = self._hidden[name] = bool((self.definitions.get(name) or {}).get("hidden"))
        return found

    def canonical_rules(self, name, params, app_version=None):
        """The mapping rules of this event's definition that its parameters satisfy."""
        return [
            rule
            for _, rule in active_mappings(self.definitions.get(name), app_version)
            if _canonical_match(rule, params, app_version)
        ]

    def canonical(self, name, params, app_version=None):
        """Shared analytics concepts matched by this raw event and its parameters."""
        return [rule["action"] for rule in self.canonical_rules(name, params, app_version)]

    def may_be_level(self, name, app_version=None):
        """Whether events of this name (and version) can be level events at all; when not,
        level_info is None whatever their parameters."""
        kind = (name, app_version)
        possible = self._level_names.get(kind)
        if possible is None:
            possible = self._level_names[kind] = bool(LEVELISH_KEY.search(name)) or any(
                rule["action"]
                in {"level_started", "level_completed", "level_failed", "level_restarted"}
                for _, rule in active_mappings(self.definitions.get(name), app_version)
            )
        return possible

    def level_info(self, name, params, app_version=None):
        """(verb, level number) when the event is a level start/complete/fail/restart."""
        if not self.may_be_level(name, app_version):
            return None
        # SDK sequence numbers, ad IDs and other changing metadata do not usually change
        # a level's meaning. Share this work with labels and actions as well as the scan.
        shape = (name, app_version, tuple(params))
        fields = self._level_fields.get(shape)
        if fields is None:
            mapped = {
                str(rule[field]).lower()
                for _, rule in active_mappings(self.definitions.get(name), app_version)
                for field in ("param", "number_param")
                if rule.get(field)
            }
            level_name = bool(LEVELISH_KEY.search(name))
            fields = self._level_fields[shape] = tuple(
                field
                for field in params
                if field.lower() in mapped
                or field.lower() in LEVEL_VERBS
                or LEVEL_KEY.match(field)
                or (level_name and field.lower() in ("action", "status", "state"))
            )
        # Preserve parameter order and all explicit mapping inputs (even seq) exactly.
        key = (name, app_version, fields, _parameter_key(params, fields))
        if key not in self._level_meanings:
            self._level_meanings[key] = self._level_info(name, params, app_version)
        return self._level_meanings[key]

    def _level_info(self, name, params, app_version):
        canonical_verbs = {
            "level_started": "started",
            "level_completed": "completed",
            "level_failed": "failed",
            "level_restarted": "restarted",
        }
        for rule in self.canonical_rules(name, params, app_version):
            mapped = canonical_verbs.get(rule["action"])
            if not mapped:
                continue
            if rule.get("number_param"):
                number = _int(_lookup(params, rule["number_param"]))
            else:
                number = next(
                    (
                        _int(value)
                        for key, value in params.items()
                        if LEVEL_KEY.match(key) and _int(value) is not None
                    ),
                    None,
                )
            if number is not None:
                return mapped, number
            break
        for key, value in params.items():
            verb = LEVEL_VERBS.get(key.lower())
            number = _int(value)
            if (
                verb
                and number is not None
                and (LEVELISH_KEY.search(name) or "level" in key.lower())
            ):
                return verb, number
        if LEVELISH_KEY.search(name):
            tokens = [
                token.lower() for token in re.split(r"[_\W]+|(?<=[a-z])(?=[A-Z])", name) if token
            ]
            verb = next((LEVEL_VERBS[token] for token in tokens if token in LEVEL_VERBS), None)
            if verb is None:
                # One standard event can carry its lifecycle action as a value.
                verb = next(
                    (
                        LEVEL_VERBS.get(str(value).lower())
                        for key, value in params.items()
                        if key.lower() in ("action", "status", "state")
                        and str(value).lower() in LEVEL_VERBS
                    ),
                    None,
                )
            number = next(
                (
                    _int(value)
                    for key, value in params.items()
                    if LEVEL_KEY.match(key) and _int(value) is not None
                ),
                None,
            )
            if verb and number is not None:
                return verb, number
        return None

    def label(self, name, params, app_version=None):
        """Short human text for one event."""
        params = {key: value for key, value in params.items() if key not in HIDDEN_PARAMS}
        for when, body in parse_rules((self.definitions.get(name) or {}).get("labels", "")):
            if when == "*" or _lookup(params, when) is not None:
                return re.sub(
                    r"\{([^{}]+)\}", lambda m: str(_lookup(params, m.group(1).strip()) or ""), body
                ).strip()
        info = self.level_info(name, params, app_version)
        if info:
            return f"{VERB_TEXT[info[0]]} level {info[1]}"
        if name in FRIENDLY_SDK:
            return FRIENDLY_SDK[name]
        parts = []
        for key, value in params.items():
            if NOISE_KEY.search(key) and not LEVELISH_KEY.search(key):
                continue
            if LEVELISH_KEY.search(key):
                parts.append(f"on level {value}" if _int(value) is not None else f"level {value}")
            elif isinstance(value, str) and len(value) <= 32 and _number(value) is None:
                parts.append(value)
            elif _number(value) is not None:
                parts.append(f"{key} {value}")
            if len(parts) >= 3:
                break
        text = humanize(name)
        return f"{text} · {' '.join(parts)}" if parts else text


ENUM_VALUE = re.compile(r"^[A-Za-z_]{1,14}$")


def shape_label(self, name, params, app_version=None):
    """A steadier name for grouping players: drops one-off values like device models."""
    params = {key: value for key, value in params.items() if key not in HIDDEN_PARAMS}
    definition = self.definitions.get(name) or {}
    if parse_rules(definition.get("labels", "")) or self.level_info(name, params, app_version):
        return self.label(name, params, app_version)
    if name in FRIENDLY_SDK:
        return FRIENDLY_SDK[name]
    parts = []
    for key, value in params.items():
        if NOISE_KEY.search(key) and not LEVELISH_KEY.search(key):
            continue
        if isinstance(value, str) and ENUM_VALUE.match(value) and _number(value) is None:
            parts.append(value)
        elif LEVELISH_KEY.search(key) and _int(value) is not None:
            parts.append(f"on level {value}")
        if len(parts) >= 3:
            break
    text = humanize(name)
    return f"{text} · {' '.join(parts)}" if parts else text


Labeler.shape = shape_label


def param_text(params, key):
    value = _lookup(params, key)
    return None if value is None else str(value)


def _words(value):
    """settings_menu -> settings menu, DoubleReward -> double reward."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value).replace("_", " ").lower()


def standard_text(name, params):
    """Plain words for a screen, ad or level event of the AVN events standard, else None."""
    state = param_text(params, "STATE")
    screen, action = param_text(params, "SCREEN"), param_text(params, "ACTION")
    ad, reason = param_text(params, "FORMAT"), param_text(params, "REASON")
    if name == "SCREEN_ANALYSIS" and screen:
        if state == "Opened":
            return f"Opened {_words(screen)}"
        if state == "Closed":
            return f"Closed {_words(screen)}"
        if state == "Interaction":
            return f"Tapped {_words(action)} on {_words(screen)}" if action else "Tapped a button"
    if name == "AD_ANALYSIS" and ad:
        return f"{_words(ad).capitalize()} ad{' failed' if state == 'Failed' else ''}"
    if name == "LEVEL_ANALYSIS":
        if state == "Left":
            return f"Left the level ({_words(reason)})" if reason else "Left the level"
        if state == "Choice" and action:
            return f"Chose {_words(action)}"
    return None


def event_text(name, params):
    """An event as the game sent it, in few words: NAME · State (screen/format/action/cause)."""
    state = param_text(params, "STATE")
    detail = "/".join(
        value
        for key in ("SCREEN", "FORMAT", "ACTION", "REASON", "CAUSE")
        if (value := param_text(params, key))
    )
    text = f"{name} · {state}" if state else name
    return f"{text} ({detail})" if detail else text


def action_text(labeler, name, params, app_version=None):
    """What a player did, in a few steady words that add up across players ("Failed level 5")."""
    params = {key: value for key, value in params.items() if key not in HIDDEN_PARAMS}
    info = labeler.level_info(name, params, app_version)
    if info:
        return f"{VERB_TEXT[info[0]]} level {info[1]}"
    if not parse_rules((labeler.definitions.get(name) or {}).get("labels", "")):
        text = standard_text(name, params)
        if text:
            return text
    return labeler.shape(name, params, app_version)


def default_label_rules(observed):
    """Suggested dictionary label rules for an event, from the params it has been seen with."""
    lines = []
    for key in sorted(observed):
        verb = LEVEL_VERBS.get(key.lower())
        if verb:
            lines.append(f"{key} => {VERB_TEXT[verb]} level {{{key}}}")
    return "\n".join(lines)


def _seconds(left, right):
    return (datetime.fromisoformat(right) - datetime.fromisoformat(left)).total_seconds()


def clean_events(events, labeler, include_hidden=False):
    """Add labels, drop hidden events and fold same-label repeats within a few seconds."""
    cleaned = []
    for event in readbudget.ticked(events[: MAX_SEGMENT_EVENTS * 50]):
        name, params = event["name"], event.get("params") or {}
        if not include_hidden and (labeler.hidden(name) or name in BOUNDARY_EVENTS):
            continue
        version = event.get("app_version")
        text = labeler.label(name, params, version)
        previous = cleaned[-1] if cleaned else None
        if (
            previous
            and previous["text"] == text
            and previous["session_id"] == event.get("session_id")
            and _seconds(previous["last_ts"], event["client_ts"]) <= DUPLICATE_SECONDS
        ):
            previous["count"] += 1
            previous["last_ts"] = event["client_ts"]
            continue
        cleaned.append(
            {
                "name": name,
                "text": text,
                "t": event["client_ts"],
                "last_ts": event["client_ts"],
                "session_id": event.get("session_id"),
                "params": params,
                "level": labeler.level_info(name, params, version),
                "shape": labeler.shape(name, params, version),
                "count": 1,
            }
        )
    return cleaned


def _level_run(items):
    """One folded run of level events -> a single readable segment."""
    levels = {}
    order = []
    extras = Counter()
    for item in items:
        if item["level"] is None:
            extras[item["text"]] += item["count"]
            continue
        verb, number = item["level"]
        if number not in levels:
            levels[number] = {
                "level": number,
                "started": 0,
                "completed": 0,
                "failed": 0,
                "restarted": 0,
                "seconds": None,
                "_start": None,
            }
            order.append(number)
        entry = levels[number]
        entry[verb] += item["count"]
        if verb in ("started", "restarted"):
            entry["_start"] = item["t"]
        elif verb == "completed" and entry["_start"]:
            entry["seconds"] = round(_seconds(entry["_start"], item["t"]), 1)
    rows = sorted(levels.values(), key=lambda row: row["level"])
    for row in rows:
        row.pop("_start")
    first, last = rows[0]["level"], rows[-1]["level"]
    completed = [row for row in rows if row["completed"]]
    failures = sum(row["failed"] for row in rows)
    restarts = sum(row["restarted"] for row in rows)
    left_on = next((row["level"] for row in reversed(rows) if not row["completed"]), None)
    last_event = next((item for item in reversed(items) if item["level"]), None)
    parts = [f"Played level {first}" if first == last else f"Played levels {first}–{last}"]
    if len(rows) == 1 and completed:
        parts.append("completed")
    elif len(completed) == len(rows) and len(rows) > 1:
        parts.append("completed all")
    elif completed:
        parts.append(f"completed {len(completed)} of {len(rows)}")
    elif rows:
        parts.append("didn't complete")
    if failures:
        parts.append(f"failed {failures}×")
    if restarts:
        parts.append(f"restarted {restarts}×")
    text = ", ".join(parts)
    if (
        left_on is not None
        and last_event
        and last_event["level"][0] in ("started", "restarted", "failed")
    ):
        text += f", left on level {left_on}"
    times = [row["seconds"] for row in rows if row["seconds"] is not None]
    slow = None
    if times:
        typical = median(times)
        worst = max(rows, key=lambda row: row["seconds"] or 0)
        if worst["seconds"] >= 90 and (len(times) == 1 or worst["seconds"] >= 3 * max(typical, 1)):
            slow = {"level": worst["level"], "seconds": worst["seconds"]}
    verb, number = last_event["level"] if last_event else (None, last)
    exit_text = {
        "started": f"Left during level {number}",
        "restarted": f"Left during level {number}",
        "failed": f"Left after failing level {number}",
        "completed": f"Left after completing level {number}",
    }.get(verb, f"Left after level {number}")
    return {
        "type": "levels",
        "exit": exit_text,
        "text": text,
        "t": items[0]["t"],
        "end": items[-1]["last_ts"],
        "first_level": first,
        "last_level": last,
        "levels": rows,
        "slowest": slow,
        "extras": [{"text": key, "count": count} for key, count in extras.most_common(8)],
        "shape": (f"Levels {first}–{last}" if first != last else f"Level {first}")
        + (" (all completed)" if len(completed) == len(rows) and not failures else ""),
    }


def compress(items):
    """Fold level runs (with the power-ups and the like used inside them) into single segments."""
    segments, run = [], []
    run_levels = set()

    def flush():
        nonlocal run, run_levels
        if run:
            segments.append(_level_run(run))
        run, run_levels = [], set()

    def attached(item):
        for key, value in item["params"].items():
            if LEVELISH_KEY.search(key) and _int(value) in run_levels:
                return True
        return False

    for item in readbudget.ticked(items):
        if item["level"] is not None:
            run.append(item)
            run_levels.add(item["level"][1])
        elif run and attached(item):
            run.append(item)
        else:
            flush()
            segments.append(
                {
                    "type": "event",
                    "text": item["text"] + (f" ×{item['count']}" if item["count"] > 1 else ""),
                    "name": item["name"],
                    "t": item["t"],
                    "end": item["last_ts"],
                    "params": item["params"],
                    "exit": f"Left after: {item['text']}",
                    "shape": item["shape"],
                }
            )
    flush()
    return segments


def story(events, labeler, include_hidden=False):
    """Sessions as chapters: [{number, start, end, seconds, gap, segments}]."""
    sessions, order = {}, []
    for event in readbudget.ticked(events):
        key = event.get("session_id")
        if key not in sessions:
            sessions[key] = []
            order.append(key)
        sessions[key].append(event)
    chapters, previous_end = [], None
    now = session_state.clock()
    ordered = sorted(order, key=lambda k: sessions[k][0]["client_ts"])
    for index, key in enumerate(readbudget.ticked(ordered), start=1):
        raw = sessions[key]
        start, end = raw[0]["client_ts"], raw[-1]["client_ts"]
        state = SessionState()
        for e in readbudget.ticked(raw):
            received = e.get("server_ts") or e["client_ts"]
            state.add(e["name"], e["client_ts"], received, e["params"].get("seq"), e["params"])
        items = clean_events(raw, labeler, include_hidden)
        chapters.append(
            {
                "number": index,
                "session_id": key,
                "start": start,
                "end": end,
                **{
                    field: value
                    for field, value in state.summary(now).items()
                    if field in CHAPTER_STATE
                },
                "gap": round(_seconds(previous_end, start), 1) if previous_end else None,
                "events": len(raw),
                "segments": compress(items),
            }
        )
        previous_end = end
    return chapters


def story_signature(chapters, first_session_only):
    """The player's shape as a tuple of short texts (levels folded to their range)."""
    tokens = []
    for chapter in readbudget.ticked(chapters[:1] if first_session_only else chapters):
        if tokens:
            gap = chapter["gap"] or 0
            tokens.append("came back later" if gap >= BIG_GAP_SECONDS else "continued")
        tokens.extend(segment["shape"] for segment in chapter["segments"])
    return tuple(tokens)
