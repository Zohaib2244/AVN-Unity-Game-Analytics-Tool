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

from . import features, remote_config
from .ch.records import game_lock, registry_lock
from .models import timestamp
from .remote_config import audit

logger = logging.getLogger(__name__)

MAX_PENDING_AI = 10
REVIEW_DAYS = 7
EVIDENCE_WEIGHT = {"weak": 0.25, "medium": 0.6, "strong": 1.0}
AGENT_PRINCIPAL = "nutbot-planner"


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

    rows = sorted(
        _live_rows(storage, "experiment_goals", game_id), key=lambda row: row["created_at"]
    )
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


def _live_rows(storage, table, game_id):
    return [
        row for row in storage.records.rows(table, game_id=str(game_id)) if not row["deleted_at"]
    ]


def save_goal(storage, game_id, body, actor, goal_id=None):
    from . import audiences

    game_id = str(game_id)
    with game_lock(game_id):
        if body.audience_id:
            audiences.require(storage, game_id, body.audience_id)
        now = timestamp()
        previous = None
        if goal_id:
            previous = storage.records.one("experiment_goals", game_id=game_id, id=goal_id)
            if previous is None or previous["deleted_at"]:
                raise HTTPException(404, "Goal not found")
        row = {
            "game_id": game_id,
            "id": goal_id or str(uuid4()),
            "definition": json.dumps(body.model_dump()),
            "created_by": previous["created_by"] if previous else actor,
            "created_at": previous["created_at"] if previous else now,
            "updated_at": now,
            "reviewed_at": previous["reviewed_at"] if previous else None,
            "deleted_at": None,
        }
        storage.records.write("experiment_goals", [row])
        after = _goal(row)
        audit(
            storage,
            game_id,
            actor,
            "person",
            "goal.save",
            row["id"],
            _goal(previous) if previous else None,
            after,
        )
        return after


def delete_goal(storage, game_id, goal_id, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("experiment_goals", game_id=game_id, id=goal_id)
        if row is None or row["deleted_at"]:
            raise HTTPException(404, "Goal not found")
        storage.records.write("experiment_goals", [{**row, "deleted_at": timestamp()}])
        audit(storage, game_id, actor, "person", "goal.delete", goal_id)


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
    """Save a pending proposal. Approval is handled by the lead-only route."""
    game_id = str(game_id)
    with game_lock(game_id):
        _check_payload(storage, game_id, kind, payload)
        if via == "ai":
            features.require(storage, game_id)
            # An outside agent's key carries its own permission (Agent access); the game's
            # NutBot and planner setting is for NutBot and the planner.
            keyed = str(actor).startswith("mcp:")
            if not keyed and remote_config.settings(storage, game_id)["ai_mode"] != "propose":
                raise HTTPException(403, "Set this game's AI to “propose” first")
            pending = storage.records.rows(
                "experiment_proposals", game_id=game_id, status="pending", via="ai"
            )
            if len(pending) >= MAX_PENDING_AI:
                raise HTTPException(
                    409,
                    f"There are already {MAX_PENDING_AI} AI proposals waiting; wait for the "
                    "team to decide some first.",
                )
        row = {
            "game_id": game_id,
            "id": str(uuid4()),
            "kind": kind,
            "title": title[:200],
            "payload": json.dumps(payload),
            "reasoning": reasoning[:4000],
            "evidence": json.dumps([str(line)[:300] for line in (evidence or [])[:20]]),
            "created_by": actor,
            "via": via,
            "created_at": timestamp(),
            "status": "pending",
            "decided_at": None,
            "decided_by": None,
            "result": None,
            "note": "",
        }
        storage.records.write("experiment_proposals", [row])
        audit(
            storage,
            game_id,
            actor,
            via,
            "proposal.create",
            row["id"],
            None,
            {"kind": kind, "title": title},
            reasoning[:500],
        )
        return _proposal(row)


def _check_payload(storage, game_id, kind, payload):
    from . import audiences, experiments
    from .experiment_models import GameProfileIn

    if kind == "experiment":
        row = experiments.get(storage, game_id, str(payload.get("experiment_id") or ""))
        if row["status"] != "draft":
            raise HTTPException(400, "Only a draft test can be proposed for a start")
    elif kind == "decision":
        row = experiments.get(storage, game_id, str(payload.get("experiment_id") or ""))
        variants = {v["id"] for v in json.loads(row["definition"])["variants"]}
        if payload.get("variant") not in variants:
            raise HTTPException(400, "That variant isn't part of the test")
        if payload.get("audience_id"):
            audiences.require(storage, game_id, payload["audience_id"])
    elif kind == "config":
        remote_config.value_for(
            storage, game_id, str(payload.get("key") or ""), payload.get("value")
        )
        if payload.get("audience_id"):
            audiences.require(storage, game_id, payload["audience_id"])
    elif kind == "profile":
        GameProfileIn(**payload)
    else:
        raise HTTPException(400, "Unknown proposal kind")


def inbox(storage, game_id, include_decided=False):
    rows = storage.records.rows("experiment_proposals", game_id=str(game_id))
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    return {
        "proposals": [
            _proposal(row) for row in rows if include_decided or row["status"] == "pending"
        ][:200],
        "variable_requests": [
            item
            for item in remote_config.requests_list(storage, game_id)
            if include_decided or item["status"] == "requested"
        ],
    }


def _approve(storage, game_id, proposal, decision, actor):
    from . import experiment_queue, experiments
    from .experiment_models import GameProfileIn, ShipDecision

    kind = proposal["kind"]
    payload = proposal["payload"]
    _check_payload(storage, game_id, kind, payload)
    if kind == "experiment":
        return experiment_queue.start_or_add(
            storage,
            game_id,
            payload["experiment_id"],
            actor,
            note=f"Approved proposal: {proposal['title']}",
        )
    if kind == "decision":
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
    elif kind == "config":
        key = payload["key"]
        values = {key: remote_config.value_for(storage, game_id, key, payload["value"])}
        audience_id = payload.get("audience_id")
        name = proposal["title"]
        shipment = experiments._prepare_ship(
            storage, game_id, proposal["id"], values, audience_id, name
        )
        experiments._ship(storage, game_id, actor, name, values, audience_id, shipment)
    elif kind == "profile":
        save_profile(storage, game_id, GameProfileIn(**payload), actor)
    return None


def decide_proposal(storage, game_id, proposal_id, decision, actor):
    """Approve or reject once, under the lock also used for publishing config."""
    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("experiment_proposals", game_id=game_id, id=proposal_id)
        if row is None:
            raise HTTPException(404, "Proposal not found")
        if row["status"] != "pending":
            raise HTTPException(409, "This proposal was already decided")
        proposal = _proposal(row)
        result = None
        status = "rejected"
        if decision.approve:
            try:
                result = _approve(storage, game_id, proposal, decision, actor)
                status = "approved"
            except HTTPException as error:
                status = "failed"
                result = {"error": str(error.detail)}
        changed = {
            **row,
            "status": status,
            "decided_by": actor,
            "decided_at": timestamp(),
            "note": decision.note,
            "result": json.dumps(result) if result is not None else None,
        }
        audit(
            storage,
            game_id,
            actor,
            "person",
            f"proposal.{status}",
            proposal_id,
            None,
            result,
            decision.note,
        )
        storage.records.write("experiment_proposals", [changed])
        if status == "rejected" and proposal["via"] == "ai":
            add_learning(
                storage,
                game_id,
                {
                    "summary": f"Rejected proposal: {proposal['title']}"[:300],
                    "status": "rejected",
                    "variable": (proposal["payload"] or {}).get("key") or None,
                    "notes": (
                        (decision.note or "No reason given") + "\n\n" + proposal["reasoning"][:800]
                    )[:2000],
                    "evidence": "weak",
                },
                actor,
                via="person",
            )
        if status == "failed":
            raise HTTPException(409, f"Approved, but it couldn't be carried out: {result['error']}")
        return _proposal(changed)


def withdraw(storage, game_id, proposal_id, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("experiment_proposals", game_id=game_id, id=proposal_id)
        if row is None or row["status"] != "pending":
            raise HTTPException(404, "No pending proposal with that id")
        storage.records.write(
            "experiment_proposals",
            [{**row, "status": "withdrawn", "decided_by": actor, "decided_at": timestamp()}],
        )


def profile(storage, game_id):
    row = storage.records.one("game_profiles", game_id=str(game_id))
    if row is None:
        return {"profile": None}
    return {
        "profile": json.loads(row["profile"]),
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def save_profile(storage, game_id, body, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        storage.get_game(game_id)
        storage.records.write(
            "game_profiles",
            [
                {
                    "game_id": game_id,
                    "profile": json.dumps(body.model_dump()),
                    "updated_by": actor,
                    "updated_at": timestamp(),
                }
            ],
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
    game_id = str(game_id)
    row = {
        **body.model_dump(),
        "id": str(uuid4()),
        "game_id": game_id,
        "profile": json.dumps(profile(storage, game_id)["profile"] or {}),
        "effects": json.dumps(body.effects),
        "players": players,
        "created_by": actor,
        "via": via,
        "created_at": timestamp(),
        "deleted_at": None,
    }
    storage.records.write("experiment_learnings", [row])
    return _learning(row)


def delete_learning(storage, learning_id, actor, can_see, *, game_id=None):
    with registry_lock:
        row = storage.records.one("experiment_learnings", id=learning_id)
        if (
            row is None
            or row["deleted_at"]
            or not can_see(row["game_id"])
            or (game_id is not None and str(game_id) != row["game_id"])
        ):
            raise HTTPException(404, "Learning not found")
        storage.records.write("experiment_learnings", [{**row, "deleted_at": timestamp()}])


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
    game_id = str(game_id)
    profiles = {
        row["game_id"]: json.loads(row["profile"]) for row in storage.records.rows("game_profiles")
    }
    sql = "SELECT * FROM experiment_learnings FINAL WHERE deleted_at IS NULL"
    args = []
    if variable:
        sql += " AND variable = %s"
        args.append(variable)
    if search:
        for word in search.split()[:6]:
            sql += (
                " AND ("
                + " OR ".join(
                    f"positionCaseInsensitiveUTF8({field}, %s) > 0"
                    for field in ("summary", "notes", "change", "audience")
                )
                + ")"
            )
            args += [word] * 4
    rows = storage.records.query(sql + " ORDER BY created_at DESC LIMIT 1000", args)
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


END_WORDS = {
    "lead": "stopped by a lead",
    "safety": "stopped by a safety check",
    "max_days": "reached its longest length without a decision",
    "answered": "had its answer and made way for the next test in the queue",
}


def learn_from_end(storage, game_id, experiment, result, reason, note=""):
    """Write down a test that ended without a decision, so the idea and why it stopped are never
    lost (never fails the stop). A safety stop keeps the measured effects: they are real harm."""
    try:
        data = json.loads(result["result"]) if result else {}
        players = data.get("players") or 0
        effects = {}
        if reason == "safety":
            for metric, found in (data.get("metrics") or {}).items():
                for comparison in (found.get("vs_control") or {}).values():
                    if comparison and comparison.get("relative") is not None:
                        effects[metric] = min(
                            effects.get(metric, 0), round(comparison["relative"], 4)
                        )
        variants = experiment["variants"]
        changes = [
            f"{key}: {variants[0]['values'].get(key, 'current value')} → {value}"
            for variant in variants[1:]
            for key, value in variant["values"].items()
        ]
        words = END_WORDS.get(reason, f"ended ({reason})")
        notes = "\n\n".join(
            part
            for part in (
                f"Idea: {experiment.get('hypothesis') or ''}".strip(),
                f"Why it ended: {words}. {note}".strip(),
                (data.get("summary") or ""),
            )
            if part
        )
        return add_learning(
            storage,
            game_id,
            {
                "summary": f"{experiment['name']}: {words} ({players} players)"[:300],
                "variable": next(iter(variants[1]["values"]), None) if len(variants) > 1 else None,
                "change": "; ".join(changes)[:200],
                "audience": experiment.get("audience_id") or "everyone",
                "effects": effects,
                "evidence": _evidence(None, players) if reason == "safety" else "weak",
                "status": "rolled_back" if reason == "safety" else "inconclusive",
                "experiment_id": experiment["id"],
                "notes": notes[:2000],
                "players": players,
            },
            "system",
            via="system",
        )
    except Exception:  # noqa: BLE001 - a learning is a by-product; the stop stands
        logger.exception("Could not record the end of test %s", experiment.get("id"))
        return None


def prior_for(storage, game_id, experiment):
    """A prior for the goal from earlier learnings on the same variables in similar games, only
    when the test opted in. Spread is kept wide so a prior can never decide a test alone."""
    if not experiment.get("use_learnings"):
        return None
    keys = {key for variant in experiment["variants"] for key in variant["values"]}
    workspaces = {game["id"]: game.get("workspace_id") for game in storage.list_games()}
    workspace = workspaces.get(str(game_id))

    def shares_workspace(other_id):
        return workspace is not None and workspaces.get(other_id) == workspace

    effects = []
    for key in keys:
        for item in learnings(
            storage,
            game_id,
            shares_workspace,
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
    """Queue one wake-up of this kind while the game is set to propose."""
    game_id = str(game_id)
    try:
        with game_lock(game_id):
            if not features.enabled(storage, game_id, fresh=True):
                return None
            if remote_config.settings(storage, game_id)["ai_mode"] != "propose":
                return None
            queued = storage.records.rows(
                "experiment_agent_tasks",
                game_id=game_id,
                trigger=kind,
                experiment_id=experiment_id,
                status="queued",
            )
            if queued:
                return None
            task_id = str(uuid4())
            storage.records.write(
                "experiment_agent_tasks",
                [
                    {
                        "game_id": game_id,
                        "id": task_id,
                        "trigger": kind,
                        "message": message[:1000],
                        "experiment_id": experiment_id,
                        "status": "queued",
                        "created_at": timestamp(),
                        "started_at": None,
                        "finished_at": None,
                        "chat_id": None,
                        "error": None,
                    }
                ],
            )
            return task_id
    except Exception:
        logger.exception("Could not queue a planner run for %s", game_id)
        return None


def weekly_review(storage, game_id, now=None):
    """Wake the planner for goals due for their weekly review."""
    now = now or datetime.now(UTC)
    game_id = str(game_id)
    with game_lock(game_id):
        due = [
            row
            for row in _live_rows(storage, "experiment_goals", game_id)
            if _goal(row).get("active", True)
            and datetime.fromisoformat(row["reviewed_at"] or row["created_at"])
            <= now - timedelta(days=REVIEW_DAYS)
        ]
        if not due:
            return False
        names = ", ".join(f"“{_goal(row)['name']}”" for row in due)
        if trigger(storage, game_id, "goal_review", f"Weekly review of the goals {names}."):
            storage.records.write(
                "experiment_goals", [{**row, "reviewed_at": timestamp(now)} for row in due]
            )
            return True
        return False


def tasks(storage, game_id, limit=30):
    rows = storage.records.query(
        "SELECT * EXCEPT row_version FROM experiment_agent_tasks FINAL "
        "WHERE game_id = %s ORDER BY created_at DESC LIMIT %s",
        [str(game_id), limit],
    )
    for row in rows:
        row["answer"] = None
        if row["chat_id"]:
            answer = storage.records.query(
                "SELECT text FROM nutbot_messages WHERE chat_id = %s "
                "AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                [row["chat_id"]],
            )
            if answer:
                row["answer"] = answer[0]["text"]
    return rows


def next_task(storage, now=None):
    """Claim the oldest queued run whose game has allowance for today."""
    now = now or datetime.now(UTC)
    games = {game["id"] for game in storage.list_games()}
    rows = storage.records.rows("experiment_agent_tasks", status="queued")
    for queued in sorted(rows, key=lambda row: row["created_at"]):
        game_id = queued["game_id"]
        with game_lock(game_id):
            row = storage.records.one("experiment_agent_tasks", game_id=game_id, id=queued["id"])
            if row is None or row["status"] != "queued":
                continue
            allowed = game_id in games and features.enabled(storage, game_id, fresh=True)
            values = remote_config.settings(storage, game_id) if allowed else {}
            if values.get("ai_mode") != "propose":
                storage.records.write(
                    "experiment_agent_tasks",
                    [
                        {
                            **row,
                            "status": "skipped",
                            "finished_at": timestamp(now),
                            "error": "AI proposals are off for this game",
                        }
                    ],
                )
                continue
            used = storage.records.query(
                "SELECT count() AS used FROM experiment_agent_tasks FINAL WHERE game_id = %s "
                "AND toDate(started_at) = toDate(%s)",
                [game_id, str(now.date())],
            )[0]["used"]
            if used >= int(values["agent_runs_per_day"] or 0):
                continue
            claimed = {**row, "status": "running", "started_at": timestamp(now)}
            storage.records.write("experiment_agent_tasks", [claimed])
            return claimed
    return None


def finish_task(storage, task_id, status, chat_id=None, error=None):
    row = storage.records.one("experiment_agent_tasks", id=task_id)
    if row is not None:
        with game_lock(row["game_id"]):
            storage.records.write(
                "experiment_agent_tasks",
                [
                    {
                        **row,
                        "status": status,
                        "finished_at": timestamp(),
                        "chat_id": chat_id,
                        "error": (error or "")[:500] or None,
                    }
                ],
            )


def recover_tasks(storage):
    """A running task left by a stopped process has no live NutBot session."""
    for row in storage.records.rows("experiment_agent_tasks", status="running"):
        finish_task(storage, row["id"], "failed", error="The planner was interrupted")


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
