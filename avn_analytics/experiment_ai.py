"""The AI side of experiments: goals, the proposal inbox, learnings, game profiles, what-if
estimates and the planner agent's wake-ups.

The AI never changes what players get. It may save drafts (audiences, draft tests, variable
requests); anything that would reach players is a *proposal* that a lead approves on the website.
Approving runs the same code a lead's own click runs (experiments.start, experiments.decide,
remote_config ...), so the checks are identical.

Learnings are rows, not documents: game, game profile, variable, change, audience, the measured
effects (relative change per metric), evidence strength and status. Tools filter them exactly
(same variable, similar games, enough evidence) and every estimate names the rows it used.
Similar games are found from each game's profile (genre, core loop, how it earns, devices) plus
the lead's own "similar" and "different" links. A learning from another game is a starting guess,
never a result: it can only be used as a prior when a test opts in (`use_learnings`).

The planner agent runs only on triggers (a test ready to decide, a safety stop, a requested
variable now in a build, a weekly goal review) and never more than the game's daily cap. It runs
only for games with Remote Config turned on (features.py) and AI set to "propose".
"""

import json
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException

from . import features
from .models import timestamp
from .remote_config import audit

logger = logging.getLogger(__name__)

GAME_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiment_goals (
    id TEXT PRIMARY KEY,
    definition TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reviewed_at TEXT,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS experiment_proposals (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    payload TEXT NOT NULL,
    reasoning TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    created_by TEXT NOT NULL,
    via TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    result TEXT
);
"""

REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiment_learnings (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    variable TEXT,
    change TEXT NOT NULL DEFAULT '',
    audience TEXT NOT NULL DEFAULT '',
    effects TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    experiment_id TEXT,
    players INTEGER,
    created_by TEXT NOT NULL,
    via TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS experiment_learnings_variable ON experiment_learnings(variable);
CREATE TABLE IF NOT EXISTS game_profiles (
    game_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_agent_tasks (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    message TEXT NOT NULL,
    experiment_id TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    chat_id TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS experiment_agent_tasks_game
    ON experiment_agent_tasks(game_id, created_at);
"""

MAX_PENDING_AI = 10
REVIEW_DAYS = 7
EVIDENCE_WEIGHT = {"weak": 0.25, "medium": 0.6, "strong": 1.0}
AGENT_PRINCIPAL = "nutbot-planner"


def install_game(connection):
    connection.executescript(GAME_SCHEMA)


def install_registry(connection):
    connection.executescript(REGISTRY_SCHEMA)


def _registry(storage):
    return storage.connect(storage.root / "registry.sqlite3")


# ---- goals


def _goal(row):
    return {
        "id": row["id"],
        **json.loads(row["definition"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "reviewed_at": row["reviewed_at"],
    }


def goals(storage, game_id, *, progress=False):
    from . import experiments
    from .experiment_models import PlanQuery

    with storage.connect(storage.game_path(game_id)) as connection:
        rows = connection.execute(
            "SELECT * FROM experiment_goals WHERE deleted_at IS NULL ORDER BY created_at"
        ).fetchall()
    found = [_goal(row) for row in rows]
    if progress:
        for goal in found:
            try:
                estimate = experiments.plan(
                    storage,
                    game_id,
                    PlanQuery(goal=goal["metric"], audience_id=goal.get("audience_id")),
                )
            except HTTPException:
                estimate = {"available": False}
            goal["current"] = estimate.get("baseline") if estimate.get("available") else None
            goal["reached"] = (
                None
                if goal["current"] is None
                else (
                    goal["current"] >= goal["target"]
                    if experiments.METRICS[goal["metric"]][1]
                    else goal["current"] <= goal["target"]
                )
            )
    return found


def save_goal(storage, game_id, body, actor, goal_id=None):
    from . import audiences

    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if body.audience_id:
            audiences.require(connection, body.audience_id)
        now = timestamp()
        definition = json.dumps(body.model_dump())
        if goal_id:
            row = connection.execute(
                "SELECT * FROM experiment_goals WHERE id=? AND deleted_at IS NULL", (goal_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Goal not found")
            connection.execute(
                "UPDATE experiment_goals SET definition=?, updated_at=? WHERE id=?",
                (definition, now, goal_id),
            )
            before = _goal(row)
        else:
            goal_id = str(uuid4())
            connection.execute(
                "INSERT INTO experiment_goals VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                (goal_id, definition, actor, now, now),
            )
            before = None
        after = _goal(
            connection.execute("SELECT * FROM experiment_goals WHERE id=?", (goal_id,)).fetchone()
        )
        audit(connection, actor, "person", "goal.save", goal_id, before, after)
        return after


def delete_goal(storage, game_id, goal_id, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        changed = connection.execute(
            "UPDATE experiment_goals SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
            (timestamp(), goal_id),
        ).rowcount
        if not changed:
            raise HTTPException(404, "Goal not found")
        audit(connection, actor, "person", "goal.delete", goal_id)


# ---- proposals


def _proposal(row):
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "payload": json.loads(row["payload"]),
        "reasoning": row["reasoning"],
        "evidence": json.loads(row["evidence"]),
        "status": row["status"],
        "created_by": row["created_by"],
        "via": row["via"],
        "created_at": row["created_at"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "note": row["note"],
        "result": json.loads(row["result"]) if row["result"] else None,
    }


def propose(storage, game_id, kind, title, payload, reasoning, evidence, actor, via="ai"):
    """Put something in the inbox. It is checked now (so a lead never approves something that
    can't work) and again when approved."""
    _check_payload(storage, game_id, kind, payload)
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if via == "ai":
            pending = connection.execute(
                "SELECT count(*) FROM experiment_proposals WHERE status='pending' AND via='ai'"
            ).fetchone()[0]
            if pending >= MAX_PENDING_AI:
                raise HTTPException(
                    409,
                    f"There are already {MAX_PENDING_AI} AI proposals waiting; wait for the "
                    "team to decide some first.",
                )
        proposal_id = str(uuid4())
        connection.execute(
            "INSERT INTO experiment_proposals VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, "
            "NULL, NULL, '', NULL)",
            (
                proposal_id,
                kind,
                title[:200],
                json.dumps(payload),
                reasoning[:4000],
                json.dumps(evidence or [])[:20000],
                actor,
                via,
                timestamp(),
            ),
        )
        audit(
            connection,
            actor,
            via,
            "proposal.create",
            proposal_id,
            None,
            {"kind": kind, "title": title},
            reasoning[:500],
        )
        return _proposal(
            connection.execute(
                "SELECT * FROM experiment_proposals WHERE id=?", (proposal_id,)
            ).fetchone()
        )


def _check_payload(storage, game_id, kind, payload):
    from . import audiences, experiments
    from .experiment_models import GameProfileIn

    with storage.connect(storage.game_path(game_id)) as connection:
        if kind == "experiment":
            row = experiments.get(connection, str(payload.get("experiment_id") or ""))
            if row["status"] != "draft":
                raise HTTPException(400, "Only a draft test can be proposed for a start")
        elif kind == "decision":
            row = experiments.get(connection, str(payload.get("experiment_id") or ""))
            variants = {v["id"] for v in json.loads(row["definition"])["variants"]}
            if payload.get("variant") not in variants:
                raise HTTPException(400, "That variant isn't part of the test")
            if payload.get("audience_id"):
                audiences.require(connection, payload["audience_id"])
        elif kind == "config":
            from . import remote_config

            remote_config.value_for(connection, str(payload.get("key") or ""), payload.get("value"))
            if payload.get("audience_id"):
                audiences.require(connection, payload["audience_id"])
        elif kind == "profile":
            GameProfileIn(**payload)
        else:
            raise HTTPException(400, "Unknown proposal kind")


def inbox(storage, game_id, include_decided=False):
    from . import remote_config

    with storage.connect(storage.game_path(game_id)) as connection:
        sql = "SELECT * FROM experiment_proposals"
        if not include_decided:
            sql += " WHERE status='pending'"
        proposals = [
            _proposal(row)
            for row in connection.execute(sql + " ORDER BY created_at DESC LIMIT 200")
        ]
        requests = [
            item
            for item in remote_config.requests_list(connection)
            if include_decided or item["status"] == "requested"
        ]
    return {"proposals": proposals, "variable_requests": requests}


def decide_proposal(storage, game_id, proposal_id, decision, actor):
    """A lead approves (it is carried out now, with the usual checks) or rejects it (the
    rejection and its reason are kept as a learning, so it isn't proposed again)."""
    from . import experiments, remote_config
    from .experiment_models import GameProfileIn, ShipDecision

    with storage.connect(storage.game_path(game_id)) as connection:
        row = connection.execute(
            "SELECT * FROM experiment_proposals WHERE id=?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Proposal not found")
        if row["status"] != "pending":
            raise HTTPException(409, "This proposal was already decided")
    proposal = _proposal(row)
    payload = proposal["payload"]
    result = None
    status = "rejected"
    if decision.approve:
        status = "approved"
        try:
            if proposal["kind"] == "experiment":
                result = experiments.start(
                    storage,
                    game_id,
                    payload["experiment_id"],
                    actor,
                    note=f"Approved proposal: {proposal['title']}",
                )
                result = {"warnings": result["warnings"]}
            elif proposal["kind"] == "decision":
                experiments.decide(
                    storage,
                    game_id,
                    payload["experiment_id"],
                    ShipDecision(
                        variant=payload["variant"],
                        audience_id=payload.get("audience_id"),
                        note=decision.note or proposal["title"],
                    ),
                    actor,
                )
            elif proposal["kind"] == "config":
                with storage.connect(storage.game_path(game_id)) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    value = remote_config.value_for(connection, payload["key"], payload["value"])
                    experiments._ship(
                        connection,
                        {payload["key"]: value},
                        payload.get("audience_id"),
                        actor,
                        proposal["title"],
                    )
            elif proposal["kind"] == "profile":
                save_profile(storage, game_id, GameProfileIn(**payload), actor)
        except HTTPException as error:
            status = "failed"
            result = {"error": str(error.detail)}
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute(
            "UPDATE experiment_proposals SET status=?, decided_by=?, decided_at=?, note=?, "
            "result=? WHERE id=?",
            (
                status,
                actor,
                timestamp(),
                decision.note,
                json.dumps(result) if result is not None else None,
                proposal_id,
            ),
        )
        audit(
            connection,
            actor,
            "person",
            f"proposal.{status}",
            proposal_id,
            None,
            result,
            decision.note,
        )
    if status == "rejected" and proposal["via"] == "ai":
        add_learning(
            storage,
            game_id,
            {
                "summary": f"Rejected proposal: {proposal['title']}"[:300],
                "status": "rejected",
                "notes": (decision.note or "No reason given")
                + "\n\n"
                + proposal["reasoning"][:800],
                "evidence": "weak",
            },
            actor,
            via="person",
        )
    if status == "failed":
        raise HTTPException(409, f"Approved, but it couldn't be carried out: {result['error']}")
    with storage.connect(storage.game_path(game_id)) as connection:
        return _proposal(
            connection.execute(
                "SELECT * FROM experiment_proposals WHERE id=?", (proposal_id,)
            ).fetchone()
        )


def withdraw(storage, game_id, proposal_id, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        changed = connection.execute(
            "UPDATE experiment_proposals SET status='withdrawn', decided_by=?, decided_at=? "
            "WHERE id=? AND status='pending'",
            (actor, timestamp(), proposal_id),
        ).rowcount
        if not changed:
            raise HTTPException(404, "No pending proposal with that id")


# ---- game profiles and similarity


def profile(storage, game_id):
    with _registry(storage) as connection:
        row = connection.execute(
            "SELECT profile, updated_by, updated_at FROM game_profiles WHERE game_id=?",
            (game_id,),
        ).fetchone()
    if row is None:
        return {"profile": None}
    return {
        "profile": json.loads(row["profile"]),
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def save_profile(storage, game_id, body, actor):
    storage.get_game(game_id)
    with _registry(storage) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO game_profiles VALUES (?, ?, ?, ?)",
            (game_id, json.dumps(body.model_dump()), actor, timestamp()),
        )
    return profile(storage, game_id)


def _words(text):
    return {word for word in re.findall(r"[a-z]{3,}", (text or "").lower())}


def similarity(game_id, own, other_id, other):
    """0..1: how far a learning from `other_id` should be trusted for `game_id`."""
    if game_id == other_id:
        return 1.0
    own = own or {}
    other = other or {}
    if other_id in (own.get("different") or []) or game_id in (other.get("different") or []):
        return 0.0
    if other_id in (own.get("similar") or []) or game_id in (other.get("similar") or []):
        return 0.9
    score = 0.0
    if own.get("genre") and own.get("genre", "").lower() == (other.get("genre") or "").lower():
        score += 0.4
    if own.get("monetisation") and own.get("monetisation") == other.get("monetisation"):
        score += 0.25
    a, b = _words(own.get("core_loop")), _words(other.get("core_loop"))
    if a and b:
        score += 0.2 * len(a & b) / len(a | b)
    if own.get("device_tier") and own.get("device_tier") == other.get("device_tier"):
        score += 0.1
    if own.get("session_style") and own.get("session_style") == other.get("session_style"):
        score += 0.05
    return round(min(score, 0.85), 3)


def _profiles(connection):
    return {
        row["game_id"]: json.loads(row["profile"])
        for row in connection.execute("SELECT game_id, profile FROM game_profiles")
    }


# ---- learnings


def _learning(row):
    return {
        "id": row["id"],
        "game_id": row["game_id"],
        "variable": row["variable"],
        "change": row["change"],
        "audience": row["audience"],
        "effects": json.loads(row["effects"]),
        "evidence": row["evidence"],
        "status": row["status"],
        "summary": row["summary"],
        "notes": row["notes"],
        "experiment_id": row["experiment_id"],
        "players": row["players"],
        "via": row["via"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
    }


def add_learning(storage, game_id, body, actor, via="person"):
    from .experiment_models import LearningIn

    players = body.get("players") if isinstance(body, dict) else None
    if isinstance(body, dict):
        body = LearningIn(**{key: value for key, value in body.items() if key != "players"})
    item = body
    learning_id = str(uuid4())
    with _registry(storage) as connection:
        own = _profiles(connection).get(game_id) or {}
        connection.execute(
            "INSERT INTO experiment_learnings VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                learning_id,
                game_id,
                json.dumps(own),
                item.variable,
                item.change,
                item.audience,
                json.dumps(item.effects),
                item.evidence,
                item.status,
                item.summary,
                item.notes,
                item.experiment_id,
                players,
                actor,
                via,
                timestamp(),
            ),
        )
        return _learning(
            connection.execute(
                "SELECT * FROM experiment_learnings WHERE id=?", (learning_id,)
            ).fetchone()
        )


def delete_learning(storage, learning_id, actor, can_see):
    with _registry(storage) as connection:
        row = connection.execute(
            "SELECT game_id FROM experiment_learnings WHERE id=? AND deleted_at IS NULL",
            (learning_id,),
        ).fetchone()
        if row is None or not can_see(row["game_id"]):
            raise HTTPException(404, "Learning not found")
        connection.execute(
            "UPDATE experiment_learnings SET deleted_at=? WHERE id=?", (timestamp(), learning_id)
        )


def learnings(
    storage,
    game_id,
    can_see,
    *,
    variable=None,
    search=None,
    min_similarity=0.3,
    min_evidence=None,
    limit=100,
):
    """Learnings that apply to `game_id`: its own, and those of games the caller may see whose
    profile is similar enough. Each carries the similarity it was used with."""
    order = ["weak", "medium", "strong"]
    with _registry(storage) as connection:
        profiles = _profiles(connection)
        sql = "SELECT * FROM experiment_learnings WHERE deleted_at IS NULL"
        args = []
        if variable:
            sql += " AND variable=?"
            args.append(variable)
        if search:
            for word in search.split()[:6]:
                sql += " AND (summary LIKE ? OR notes LIKE ? OR change LIKE ? OR audience LIKE ?)"
                args += [f"%{word}%"] * 4
        rows = connection.execute(sql + " ORDER BY created_at DESC LIMIT 1000", args).fetchall()
    own = profiles.get(game_id)
    found = []
    for row in rows:
        if row["game_id"] != game_id and not can_see(row["game_id"]):
            continue
        if min_evidence and order.index(row["evidence"]) < order.index(min_evidence):
            continue
        score = similarity(game_id, own, row["game_id"], profiles.get(row["game_id"]))
        if score < min_similarity:
            continue
        found.append({**_learning(row), "similarity": score})
    found.sort(key=lambda item: -item["similarity"])  # newest first within equal similarity
    return found[:limit]


def _evidence(chance, players):
    if chance is not None and chance >= 0.95 and players >= 2000:
        return "strong"
    if (chance is not None and chance >= 0.8) or players >= 500:
        return "medium"
    return "weak"


def learn_from(storage, game_id, experiment, result):
    """Write the learning a decided test leaves behind (never fails the decision)."""
    try:
        decision = experiment.get("decision") or {}
        variants = experiment["variants"]
        control = variants[0]
        chosen = decision.get("variant")
        compared = next((v for v in variants[1:] if v["id"] == chosen), None) or (
            variants[1] if len(variants) > 1 else None
        )
        if compared is None:
            return None
        effects = {}
        chance = None
        for metric, data in ((result or {}).get("metrics") or {}).items():
            comparison = (data.get("vs_control") or {}).get(compared["id"])
            if comparison and comparison.get("relative") is not None:
                effects[metric] = round(comparison["relative"], 4)
                if metric == experiment["goal"]:
                    chance = comparison["chance_better"]
        players = (result or {}).get("players") or 0
        changes = []
        for key, value in compared["values"].items():
            before = control["values"].get(key, "current value")
            changes.append(f"{key}: {before} → {value}")
        outcome = decision.get("outcome") or "inconclusive"
        status = {
            "shipped": "shipped",
            "shipped_to_audience": "shipped",
            "kept_control": "rolled_back",
        }.get(outcome, "inconclusive")
        goal_effect = effects.get(experiment["goal"])
        summary = (
            f"{experiment['name']}: {', '.join(changes)}; "
            + (
                f"{experiment['goal']} {goal_effect * 100:+.1f}%"
                if goal_effect is not None
                else "no measurable effect"
            )
            + f" ({outcome.replace('_', ' ')})"
        )
        return add_learning(
            storage,
            game_id,
            {
                "summary": summary[:300],
                "variable": next(iter(compared["values"]), None),
                "change": "; ".join(changes)[:200],
                "audience": experiment.get("audience_id") or "everyone",
                "effects": effects,
                "evidence": _evidence(chance, players),
                "status": status,
                "experiment_id": experiment["id"],
                "notes": (experiment.get("hypothesis") or "")[:1000],
                "players": players,
            },
            "system",
            via="system",
        )
    except Exception:  # noqa: BLE001 - a learning is a by-product; the decision stands
        logger.exception("Could not record the learning of test %s", experiment.get("id"))
        return None


def prior_for(storage, game_id, experiment):
    """A prior for the goal from earlier learnings on the same variables in similar games, only
    when the test opted in. Spread is kept wide so a prior can never decide a test alone."""
    if not experiment.get("use_learnings"):
        return None
    keys = {key for variant in experiment["variants"] for key in variant["values"]}
    effects = []
    for key in keys:
        for item in learnings(
            storage,
            game_id,
            lambda _g: True,
            variable=key,
            min_similarity=0.5,
            min_evidence="medium",
        ):
            if experiment["goal"] in item["effects"]:
                weight = item["similarity"] * EVIDENCE_WEIGHT[item["evidence"]]
                effects.append((item["effects"][experiment["goal"]], weight))
    if not effects:
        return None
    total = sum(weight for _, weight in effects)
    mean = sum(value * weight for value, weight in effects) / total
    spread = math.sqrt(sum(weight * (value - mean) ** 2 for value, weight in effects) / total)
    return {"mean": mean, "sd": max(0.1, spread, abs(mean)), "from": len(effects)}


# ---- what-if estimates


def estimate(storage, game_id, can_see, *, variable, metric, change="", audience_id=None):
    """A what-if estimate for changing `variable`, always with its reasons: which learnings it
    used and how similar their games are, the arithmetic, the assumptions, and the cheapest
    test that would settle it."""
    from . import experiments
    from .experiment_models import PlanQuery

    if metric not in experiments.METRICS:
        raise HTTPException(400, "Unknown metric")
    rows = [
        item
        for item in learnings(storage, game_id, can_see, variable=variable, min_similarity=0.3)
        if metric in item["effects"] and item["status"] != "rejected"
    ]
    used = []
    for item in rows:
        weight = item["similarity"] * EVIDENCE_WEIGHT[item["evidence"]]
        used.append(
            {
                "learning_id": item["id"],
                "game_id": item["game_id"],
                "summary": item["summary"],
                "change": item["change"],
                "effect": item["effects"][metric],
                "evidence": item["evidence"],
                "similarity": item["similarity"],
                "weight": round(weight, 3),
            }
        )
    try:
        baseline = experiments.plan(
            storage, game_id, PlanQuery(goal=metric, audience_id=audience_id)
        )
    except HTTPException:
        baseline = {"available": False}
    words = experiments.METRICS[metric][3]
    assumptions = [
        "Earlier results carry over to this game in proportion to how similar the games are.",
        "The change asked about is about as large as the changes in those results.",
        "Nothing else that matters (season, campaigns, a new build) changes at the same time.",
    ]
    if not used:
        test = baseline if baseline.get("available") else None
        return {
            "available": False,
            "reason": f"No earlier result on {variable} measured {words} in this game or a "
            "similar one.",
            "baseline": baseline.get("baseline") if baseline.get("available") else None,
            "cheapest_test": test.get("summary") if test else None,
            "confidence": "none",
        }
    total = sum(item["weight"] for item in used)
    mean = sum(item["effect"] * item["weight"] for item in used) / total
    spread = math.sqrt(sum(item["weight"] * (item["effect"] - mean) ** 2 for item in used) / total)
    width = max(spread, abs(mean) * 0.5, 0.02) * (1.5 if len(used) < 3 else 1.0)
    low, high = mean - width, mean + width
    strength = total / len(used)
    confidence = (
        "high" if len(used) >= 3 and strength >= 0.6 else ("medium" if strength >= 0.35 else "low")
    )
    test = None
    if baseline.get("available"):
        test = experiments.plan(
            storage,
            game_id,
            PlanQuery(
                goal=metric,
                audience_id=audience_id,
                change_percent=max(1.0, min(abs(mean) * 100, 500)),
            ),
        )
    arithmetic = (
        f"Weighted mean of {len(used)} earlier effect(s) on {words} "
        f"(weight = similarity × evidence): {mean * 100:+.1f}%. Range widened to "
        f"{low * 100:+.1f}% … {high * 100:+.1f}% for disagreement between them"
        + (" and because there are fewer than three." if len(used) < 3 else ".")
    )
    if baseline.get("available"):
        base = baseline["baseline"]
        arithmetic += (
            f" Applied to the current {experiments.figure(base)}: about "
            f"{experiments.figure(base * (1 + low))} … {experiments.figure(base * (1 + high))}."
        )
    return {
        "available": True,
        "variable": variable,
        "change": change,
        "metric": metric,
        "words": words,
        "estimate": round(mean, 4),
        "low": round(low, 4),
        "high": round(high, 4),
        "confidence": confidence,
        "baseline": baseline.get("baseline") if baseline.get("available") else None,
        "explain": {
            "evidence": used,
            "arithmetic": arithmetic,
            "assumptions": assumptions,
            "would_prove_it_wrong": (
                "A test on this game whose range for the effect excludes the estimate."
            ),
            "cheapest_test": test.get("summary") if test else None,
        },
        "label": "Estimate, not a result",
    }


# ---- the planner agent's wake-ups


def trigger(storage, game_id, kind, message, experiment_id=None):
    """Queue a planner run for this game if its AI setting allows (never runs anything itself)."""
    from . import remote_config

    try:
        if not features.enabled(storage, game_id):
            return None
        with storage.connect(storage.game_path(game_id)) as connection:
            mode = remote_config.settings(connection)["ai_mode"]
        if mode != "propose":
            return None
        with _registry(storage) as connection:
            if connection.execute(
                "SELECT 1 FROM experiment_agent_tasks WHERE game_id=? AND trigger=? "
                "AND coalesce(experiment_id, '')=? AND status='queued'",
                (game_id, kind, experiment_id or ""),
            ).fetchone():
                return None
            task_id = str(uuid4())
            connection.execute(
                "INSERT INTO experiment_agent_tasks VALUES "
                "(?, ?, ?, ?, ?, 'queued', ?, NULL, NULL, NULL, NULL)",
                (task_id, game_id, kind, message[:1000], experiment_id, timestamp()),
            )
            return task_id
    except Exception:  # noqa: BLE001 - a trigger must never break the worker
        logger.exception("Could not queue a planner run for %s", game_id)
        return None


def weekly_review(storage, game_id, now=None):
    """Queue a goal review for each active goal not reviewed in REVIEW_DAYS days."""
    now = now or datetime.now(UTC)
    with storage.connect(storage.game_path(game_id)) as connection:
        rows = connection.execute(
            "SELECT * FROM experiment_goals WHERE deleted_at IS NULL"
        ).fetchall()
        due = []
        for row in rows:
            goal = _goal(row)
            if not goal.get("active", True):
                continue
            last = row["reviewed_at"] or row["created_at"]
            if datetime.fromisoformat(last) <= now - timedelta(days=REVIEW_DAYS):
                due.append(goal)
                connection.execute(
                    "UPDATE experiment_goals SET reviewed_at=? WHERE id=?",
                    (timestamp(now), goal["id"]),
                )
    for goal in due:
        trigger(storage, game_id, "goal_review", f"Weekly review of the goal “{goal['name']}”.")
    return bool(due)


def tasks(storage, game_id, limit=30):
    with _registry(storage) as connection:
        rows = connection.execute(
            "SELECT * FROM experiment_agent_tasks WHERE game_id=? ORDER BY created_at DESC LIMIT ?",
            (game_id, limit),
        ).fetchall()
        found = []
        for row in rows:
            item = dict(row)
            item["answer"] = None
            if row["chat_id"]:
                try:
                    message = connection.execute(
                        "SELECT text FROM nutbot_messages WHERE chat_id=? AND role='assistant' "
                        "ORDER BY rowid DESC LIMIT 1",
                        (row["chat_id"],),
                    ).fetchone()
                except Exception:  # noqa: BLE001 - NutBot's tables may not exist here
                    message = None
                item["answer"] = message["text"] if message else None
            found.append(item)
    return found


def next_task(storage, now=None):
    """The oldest queued task whose game still has runs left today (others are skipped)."""
    from . import remote_config

    now = now or datetime.now(UTC)
    day = now.date().isoformat()
    with _registry(storage) as connection:
        rows = connection.execute(
            "SELECT * FROM experiment_agent_tasks WHERE status='queued' ORDER BY created_at"
        ).fetchall()
        for row in rows:
            try:
                with storage.connect(storage.game_path(row["game_id"])) as game:
                    values = remote_config.settings(game)
            except Exception:  # noqa: BLE001 - a missing game skips its tasks
                values = {"ai_mode": "off", "agent_runs_per_day": 0}
            if values["ai_mode"] != "propose":
                connection.execute(
                    "UPDATE experiment_agent_tasks SET status='skipped', finished_at=?, "
                    "error='AI proposals are off for this game' WHERE id=?",
                    (timestamp(now), row["id"]),
                )
                continue
            used = connection.execute(
                "SELECT count(*) FROM experiment_agent_tasks WHERE game_id=? "
                "AND status IN ('running', 'done', 'failed') AND substr(started_at, 1, 10)=?",
                (row["game_id"], day),
            ).fetchone()[0]
            if used >= int(values["agent_runs_per_day"] or 0):
                continue  # waits for tomorrow
            connection.execute(
                "UPDATE experiment_agent_tasks SET status='running', started_at=? WHERE id=?",
                (timestamp(now), row["id"]),
            )
            return dict(row)
    return None


def finish_task(storage, task_id, status, chat_id=None, error=None):
    with _registry(storage) as connection:
        connection.execute(
            "UPDATE experiment_agent_tasks SET status=?, finished_at=?, chat_id=?, error=? "
            "WHERE id=?",
            (status, timestamp(), chat_id, (error or "")[:500] or None, task_id),
        )


def task_prompt(task):
    return (
        "/plan-tests "
        + {
            "decision": "A test is ready to decide. ",
            "safety": "A test was stopped by a safety check. ",
            "sample_ratio": "A test's players aren't splitting as planned. ",
            "variable_live": "A requested variable is now in a build. ",
            "goal_review": "Weekly goal review. ",
            "manual": "A lead asked for a review. ",
        }.get(task["trigger"], "")
        + task["message"]
    )
