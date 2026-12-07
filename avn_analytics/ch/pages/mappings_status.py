"""The mappings verdict (`/v1/games/{id}/mappings/status`, events.mapping_status) from ClickHouse.

The SQLite verdict reads the game's most recent events (events.MAPPING_SCAN, newest first) one by
one until every required level moment has an event and every mapping rule has matched one. Here
one query over those same events answers both questions: for each required moment, whether any
event stands for it (a mapping rule for it matched, or the event is understood as that level
moment on its own: ch/levels.moment_sql), and for each mapping rule of a shared moment, whether it
matched any event its version applies it to.
"""

import json

from ... import events as event_pages
from ... import stories
from ...events import REQUIRED_CONCEPTS
from .. import filters
from ..filters import Binder
from ..levels import event_names, moment_sql, name_verbs
from . import rows

CONCEPT_KEYS = {concept["key"] for concept in stories.CONCEPTS}


def _rule_tests(b, definitions):
    """[(event name, index, rule, SQL: this rule is active for the event's version and matches
    it)] for every mapping rule of a shared moment, in the order the verdict lists them."""
    tests = []
    for name, definition in sorted(definitions.items()):
        rules = (definition or {}).get("canonical") or []
        own = sorted({rule["app_version"] for rule in rules if rule.get("app_version")})
        name_sql = f"events.name = {b.text(name)}"
        for index, rule in enumerate(rules):
            if rule["action"] not in CONCEPT_KEYS:
                continue
            if rule.get("app_version"):
                version = f"events.app_version = {b.text(rule['app_version'])}"
            else:
                version = f"events.app_version NOT IN {b.texts(own)}" if own else "1"
            match = filters.canonical_match_sql(b, rule)
            tests.append((name, index, rule, f"({name_sql} AND {version} AND {match})"))
    return tests


def _recent(clickhouse, game_id, b):
    """SQL: the event is one of the game's events.MAPPING_SCAN newest (by client time, then event
    ID), the events the SQLite verdict reads. The cut is found first, reading only sort keys."""
    c = Binder("c")
    cut = clickhouse.read(
        f"""SELECT client_time, event_id FROM events WHERE game_id = {c.game(game_id)}
            ORDER BY client_time DESC, event_id LIMIT 1 OFFSET {event_pages.MAPPING_SCAN - 1}""",
        c.values,
    ).result_rows
    if not cut:
        return "1"
    moment, event_id = cut[0]
    at = b.time(moment)
    return (
        f"events.event_date >= toDate({at}) AND (events.client_time > {at}"
        f" OR (events.client_time = {at} AND events.event_id <= {b.text(event_id)}))"
    )


def mapping_status(clickhouse, storage, game_id):
    """events.mapping_status: {ok, has_events, issues}."""
    storage.get_game(game_id)
    definitions = storage.get_dictionary(game_id)
    verbs = name_verbs(event_names(clickhouse, game_id))
    b = Binder()
    tests = _rule_tests(b, definitions)
    present = []
    for key in REQUIRED_CONCEPTS:
        verb = key.removeprefix("level_")
        mapped = [sql for _, _, rule, sql in tests if rule["action"] == key]
        present.append(" OR ".join([f"moment.1 = {b.text(verb)}", *mapped]))
    columns = [f"max({test}) AS concept_{i}" for i, test in enumerate(present)]
    columns += [f"max({sql}) AS rule_{i}" for i, (*_, sql) in enumerate(tests)]
    game = b.game(game_id)
    (found,) = rows(
        clickhouse,
        f"""SELECT count() AS scanned, {", ".join(columns)}
            FROM (SELECT *, {moment_sql(b, definitions, verbs)} AS moment FROM events
                  WHERE events.game_id = {game} AND {_recent(clickhouse, game_id, b)})
                  AS events""",
        b.values,
    )
    issues = []
    if found["scanned"]:
        matched = [
            (name, json.dumps(rule, sort_keys=True))
            for i, (name, _, rule, _) in enumerate(tests)
            if found[f"rule_{i}"]
        ]
        for concept in stories.CONCEPTS:
            base = {
                "concept": concept["key"],
                "label": concept["label"],
                "used_by": concept["used_by"],
            }
            if concept["key"] in REQUIRED_CONCEPTS:
                if not found[f"concept_{REQUIRED_CONCEPTS.index(concept['key'])}"]:
                    issues.append({"kind": "missing", **base})
            # A rule is silent when no rule with its content on its event matched (as
            # events.mappings compares them).
            issues += [
                {"kind": "silent", **base, "event": name}
                for name, _, rule, _ in tests
                if rule["action"] == concept["key"]
                and (name, json.dumps(rule, sort_keys=True)) not in matched
            ]
    return {"ok": not issues, "has_events": bool(found["scanned"]), "issues": issues}
