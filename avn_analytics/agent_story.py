"""One thing's whole story for people and agents: what it is, why it exists, who changed it when
and for what reason, which tests, audiences, overrides and proposals touch it, and what was learned.

Agents (and a lead's own Claude) start from here instead of guessing or asking the person who
made it: everything is read from what the game's team already saved (audit log, proposals,
learnings). Read-only, game-scoped.
"""

import json

from fastapi import HTTPException

from . import audiences, experiment_ai, experiments, remote_config

KINDS = ("variable", "experiment", "audience")
TIMELINE = 60
LONG = 700


def _short(value):
    """A before/after value, left out when it would flood an answer."""
    if value is None:
        return None
    return value if len(json.dumps(value, default=str)) <= LONG else "(long: ask for the item)"


def _timeline(storage, game_id, *targets):
    seen, found = set(), []
    for target in targets:
        for row in remote_config.audit_log(storage, game_id, limit=TIMELINE, target=target):
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            found.append(
                {
                    "at": row["at"],
                    "who": row["actor"],
                    "via": row["via"],
                    "action": row["action"],
                    "reason": row["reason"],
                    "before": _short(row["before"]),
                    "after": _short(row["after"]),
                }
            )
    found.sort(key=lambda item: item["at"])
    return found[-TIMELINE:]


def _proposals(storage, game_id, match):
    rows = storage.records.rows("experiment_proposals", game_id=str(game_id))
    rows.sort(key=lambda row: row["created_at"])
    return [
        {key: item[key] for key in item if key != "payload"} | {"payload": item["payload"]}
        for item in (experiment_ai._proposal(row) for row in rows)
        if match(item["payload"])
    ]


def _learnings(storage, game_id, match):
    rows = [
        row
        for row in storage.records.rows("experiment_learnings", game_id=str(game_id))
        if not row["deleted_at"] and match(row)
    ]
    rows.sort(key=lambda row: row["created_at"])
    return [experiment_ai._learning(row) for row in rows]


def _tests(storage, game_id, match):
    found = []
    for row in storage.records.rows("experiments", game_id=str(game_id)):
        definition = json.loads(row["definition"])
        if match(definition):
            found.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "status": row["status"],
                    "idea": row["hypothesis"],
                    "goal": definition.get("goal"),
                    "decision": json.loads(row["decision"]) if row["decision"] else None,
                    "end_reason": row["end_reason"],
                }
            )
    return found


def _variable(storage, game_id, key):
    spec = remote_config.variables(storage, game_id, archived=True).get(key)
    asked = [item for item in remote_config.requests_list(storage, game_id) if item["key"] == key]
    if spec is None and not asked:
        raise HTTPException(404, f"There is no variable called {key}")
    uses = lambda definition: any(  # noqa: E731
        key in variant.get("values", {}) for variant in definition.get("variants", [])
    )
    return {
        "kind": "variable",
        "what": spec,
        "requests": asked,
        "overrides": [
            item for item in remote_config.overrides(storage, game_id) if item["key"] == key
        ],
        "tests": _tests(storage, game_id, uses),
        "proposals": _proposals(storage, game_id, lambda p: p.get("key") == key),
        "learnings": _learnings(storage, game_id, lambda row: row["variable"] == key),
        "timeline": _timeline(storage, game_id, key),
    }


def _experiment(storage, game_id, experiment_id):
    item = experiments.read(storage, game_id, experiment_id)
    mine = lambda payload: payload.get("experiment_id") == experiment_id  # noqa: E731
    return {
        "kind": "experiment",
        "what": item,
        "proposals": _proposals(storage, game_id, mine),
        "learnings": _learnings(storage, game_id, lambda row: row["experiment_id"] == item["id"]),
        "timeline": _timeline(storage, game_id, item["id"]),
    }


def _audience(storage, game_id, audience_id):
    found = next(
        (a for a in audiences.list_audiences(storage, game_id) if a["id"] == audience_id), None
    )
    if found is None:
        raise HTTPException(404, "There is no audience with that id")
    return {
        "kind": "audience",
        "what": found,
        "overrides": [
            o
            for o in remote_config.overrides(storage, game_id)
            if o.get("audience_id") == audience_id
        ],
        "tests": _tests(storage, game_id, lambda d: d.get("audience_id") == audience_id),
        "proposals": _proposals(storage, game_id, lambda p: p.get("audience_id") == audience_id),
        "timeline": _timeline(storage, game_id, audience_id),
    }


def story(storage, game_id, kind, item):
    """The story of a variable (item = its key), a test or an audience (item = its id)."""
    game_id, item = str(game_id), str(item or "")
    if kind not in KINDS:
        raise HTTPException(400, f"kind is one of: {', '.join(KINDS)}")
    if not item:
        raise HTTPException(400, "Say which one: a variable's key, or a test's or audience's id")
    return {"variable": _variable, "experiment": _experiment, "audience": _audience}[kind](
        storage, game_id, item
    )
