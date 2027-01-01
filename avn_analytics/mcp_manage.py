"""The tools that let an outside agent run the whole A/B test and Remote Config pipeline.

An MCP key gets them one permission at a time, set by an admin on the key (mcp_keys.py):

- `can_run_tests`: edit and delete drafts, start, pause, resume, stop, queue and reorder tests,
  ship a winner, the test queue's settings, audiences, goals, the inbox, the game profile.
- `can_edit_config`: change and archive variables, overrides, publish, roll back, the game's
  protection settings, answer variable requests.

Each tool calls the same function the website's button calls (experiments.py, remote_config.py,
experiment_queue.py, ...), under the same lock, so a test started here behaves exactly like one a
lead started. Every call is written to the game's audit log as the key (`mcp:<name>`, shown as
the AI) and anything that changes what players get needs a `why`, kept in that log.

What stays with a person: who may use these tools (the key's permissions), and what the AI may
do on its own (`ai_mode`, `agent_runs_per_day`), which no tool here can change.
"""

import json

from pydantic import ValidationError

from . import (
    audiences,
    experiment_ai,
    experiment_queue,
    experiments,
    features,
    remote_config,
)
from .experiment_models import (
    AudienceIn,
    ExperimentAction,
    ExperimentExtend,
    ExperimentIn,
    ExperimentStart,
    GameProfileIn,
    GameSettingsIn,
    GoalIn,
    OverrideIn,
    ProposalDecision,
    Publish,
    RequestDecision,
    Rollback,
    ShipDecision,
    VariableSpec,
)
from .nutbot_base import ToolError, _tool
from .nutbot_experiments import EXPERIMENT_TOOLS, METRIC, RULES

TEXT = {"type": "string"}
EXPERIMENT_ID = {"type": "string", "description": "The test's id, from list_experiments."}
WHY_NOW = {
    "type": "string",
    "description": "Required. Why you are doing this, with the evidence. It is kept in the "
    "game's audit log under your key's name.",
}


def _fields(tool, *skip):
    """The properties of an existing tool, so a tool that edits what it drafts says the same."""
    properties = next(item for item in EXPERIMENT_TOOLS if item["name"] == tool)["inputSchema"][
        "properties"
    ]
    return {key: value for key, value in properties.items() if key not in ("game_id", *skip)}


VARIABLE_FIELDS = {
    "key": {"type": "string", "description": "Exactly as the game's code reads it."},
    "type": {"type": "string", "enum": ["int", "float", "bool", "string", "json"]},
    "default": {"description": "The value the game uses when nothing overrides it."},
    "min": {"type": "number"},
    "max": {"type": "number"},
    "allowed": {"type": "array"},
    "live": {"type": "boolean", "description": "May change during a session."},
    "description": {"type": "string", "description": "What it changes in the game."},
}
OVERRIDE_FIELDS = {
    "key": {"type": "string", "description": "The variable this value is for."},
    "value": {"description": "The value those players get."},
    "audience_id": {"type": "string", "description": "Only this audience (list_audiences)."},
    "platforms": {"type": "array", "items": {"type": "string"}},
    "countries": {"type": "array", "items": {"type": "string"}, "description": "ISO codes."},
    "min_version": {"type": "string"},
    "max_version": {"type": "string"},
    "note": TEXT,
    "enabled": {"type": "boolean"},
}
SETTINGS_FIELDS = {
    "ramp_percent": {
        "type": "integer",
        "description": "Share of a new test's players let in on its first day; 100 turns it off.",
    },
    "holdout_percent": {"type": "number", "description": "0-20, kept out of every test."},
    "kill": {
        "type": "boolean",
        "description": "The kill switch: everyone gets the build defaults while on.",
    },
    "refresh_seconds": {"type": "integer", "description": "How often games ask again (60+)."},
    "protect_payers": {"type": "boolean", "description": "Keep players who bought out of tests."},
    "protect_new_paid_days": {
        "type": "integer",
        "description": "Days a new paid install stays out of tests (0 = from day one).",
    },
    "protect_countries": {"type": "array", "items": {"type": "string"}},
}

TEST_TOOLS = [
    _tool(
        "update_experiment",
        "Change a test that has not started (a draft or a queued test), the same fields as "
        "draft_experiment. Send the whole test: what you leave out goes back to its default.",
        {"experiment_id": EXPERIMENT_ID, **_fields("draft_experiment")},
        ["experiment_id", "name", "hypothesis", "variants", "goal"],
    ),
    _tool(
        "delete_experiment",
        "Delete a test that has not started. A test that has run is kept for its results.",
        {"experiment_id": EXPERIMENT_ID},
        ["experiment_id"],
    ),
    _tool(
        "get_experiment_room",
        "Whether a draft can start beside the tests already running (a player is in one test at "
        "a time), or the split of players that would let it, with the days each test then needs. "
        "Its estimate counts the smaller first day (ramp_percent) and gives the players per "
        "variant with a complete goal by the end date. Check it before start_experiment.",
        {"experiment_id": EXPERIMENT_ID},
        ["experiment_id"],
    ),
    _tool(
        "start_experiment",
        "Start a draft test now, or resume a paused one. Players get its values within the "
        "refresh interval, so check list_experiments and get_experiment_room first. When there "
        "is no room, pass the split from get_experiment_room (test id -> percent of players) to "
        "accept it, or use queue_experiment to wait for a free slot.",
        {
            "experiment_id": EXPERIMENT_ID,
            "why": WHY_NOW,
            "split": {
                "type": "object",
                "description": "The split from get_experiment_room, to start beside other tests.",
            },
        },
        ["experiment_id", "why"],
    ),
    _tool(
        "extend_experiment",
        "Give a running test a longer max_days. It is not paused or restarted: players keep "
        "their variant, and the start, first-day ramp, split and results stay. Only a higher "
        "number than now. Returns the old and new max_days, ends_at (when it stops taking new "
        "players, UTC) and results_at (the final verdict, after the last players' goal window).",
        {
            "experiment_id": EXPERIMENT_ID,
            "max_days": {"type": "integer", "minimum": 2, "maximum": 180},
            "why": WHY_NOW,
        },
        ["experiment_id", "max_days", "why"],
    ),
    _tool(
        "pause_experiment",
        "Pause a running test: its players get the build defaults until start_experiment "
        "resumes it. Its results so far are kept.",
        {"experiment_id": EXPERIMENT_ID, "why": WHY_NOW},
        ["experiment_id", "why"],
    ),
    _tool(
        "stop_experiment",
        "End a running, finishing or paused test at once, without shipping anything: players "
        "go back to the current values. It writes a learning with your reason.",
        {"experiment_id": EXPERIMENT_ID, "why": WHY_NOW},
        ["experiment_id", "why"],
    ),
    _tool(
        "ship_experiment",
        "Decide a test: make one variant the new value (for everyone, or only audience_id) or "
        "keep the control. It ends the test and publishes a new config version, so players get "
        "it. Read get_experiment_results first and say in why what the numbers showed.",
        {
            "experiment_id": EXPERIMENT_ID,
            "variant": {"type": "string", "description": "A variant id; the first is the control."},
            "audience_id": {"type": "string", "description": "Ship to this audience only."},
            "why": WHY_NOW,
        },
        ["experiment_id", "variant", "why"],
    ),
    _tool(
        "refresh_experiment",
        "Work out a test's results now instead of at the next background pass.",
        {"experiment_id": EXPERIMENT_ID},
        ["experiment_id"],
    ),
    _tool(
        "queue_experiment",
        "Put a draft at the end of the queue: it starts by itself, in order, when a slot is free "
        "(settings tests_at_once and queue_on, see set_test_queue). get_queue_plan shows when.",
        {"experiment_id": EXPERIMENT_ID},
        ["experiment_id"],
    ),
    _tool(
        "unqueue_experiment",
        "Take a test out of the queue; it stays a draft.",
        {"experiment_id": EXPERIMENT_ID},
        ["experiment_id"],
    ),
    _tool(
        "order_queue",
        "Set the order of the queued tests, first to start first. Send every queued test's id.",
        {"ids": {"type": "array", "items": {"type": "string"}}},
        ["ids"],
    ),
    _tool(
        "set_test_queue",
        "How many tests may run side by side (tests_at_once, 1-10; running tests share the "
        "players, so more at once means each takes longer) and whether the queue starts tests "
        "by itself (queue_on; false pauses it).",
        {
            "tests_at_once": {"type": "integer", "minimum": 1, "maximum": 10},
            "queue_on": {"type": "boolean"},
        },
    ),
    _tool(
        "update_audience",
        "Change a saved audience. Tests and overrides that use it follow the change.",
        {
            "audience_id": {"type": "string"},
            "name": TEXT,
            "description": {"type": "string", "description": "Required: what it is for."},
            "rules": RULES,
        },
        ["audience_id", "name", "description", "rules"],
    ),
    _tool(
        "delete_audience",
        "Delete an audience that no test or override uses.",
        {"audience_id": {"type": "string"}},
        ["audience_id"],
    ),
    _tool(
        "save_goal",
        "Create a goal for the game (a metric to move and a target), or change one with goal_id.",
        {
            "goal_id": {"type": "string", "description": "Leave out to create a goal."},
            "name": TEXT,
            "metric": METRIC,
            "target": {"type": "number"},
            "audience_id": {"type": "string"},
            "deadline": {"type": "string", "description": "YYYY-MM-DD"},
            "notes": TEXT,
            "active": {"type": "boolean"},
        },
        ["name", "metric", "target"],
    ),
    _tool(
        "delete_goal",
        "Delete a goal.",
        {"goal_id": {"type": "string"}},
        ["goal_id"],
    ),
    _tool(
        "decide_proposal",
        "Approve or reject a proposal in the inbox (get_inbox). Approving does what it asks: "
        "starts or queues the test, ships the variant, sets the value or changes the profile. "
        "Do not approve a proposal you made yourself without saying so in note.",
        {
            "proposal_id": {"type": "string"},
            "approve": {"type": "boolean"},
            "note": {"type": "string", "description": "Why; shown with the decision."},
        },
        ["proposal_id", "approve"],
    ),
    _tool(
        "withdraw_proposal",
        "Take back a proposal that is still waiting.",
        {"proposal_id": {"type": "string"}},
        ["proposal_id"],
    ),
    _tool(
        "save_game_profile",
        "Set what the game is (genre, core loop, monetisation, countries, device tier, notes, "
        "similar and different games), which planning and estimates use.",
        {
            "genre": TEXT,
            "core_loop": TEXT,
            "session_style": TEXT,
            "monetisation": {"type": "string", "enum": ["ads", "purchases", "both", ""]},
            "countries": {"type": "array", "items": {"type": "string"}},
            "device_tier": {"type": "string", "enum": ["low", "mid", "high", "mixed", ""]},
            "notes": TEXT,
            "similar": {"type": "array", "items": {"type": "string"}},
            "different": {"type": "array", "items": {"type": "string"}},
        },
    ),
    _tool(
        "delete_learning",
        "Delete a learning that is wrong or out of date.",
        {"learning_id": {"type": "string"}},
        ["learning_id"],
    ),
]

CONFIG_TOOLS = [
    _tool(
        "update_variable",
        "Change a variable's definition in the draft: default, bounds, allowed values, live or "
        "launch-only, description. Players see nothing until publish_config. Its type can't "
        "change while an override or test uses it. add_variable creates new ones.",
        {**VARIABLE_FIELDS, "why": WHY_NOW},
        ["key", "type", "default", "why"],
    ),
    _tool(
        "archive_variable",
        "Remove a variable from the draft. It must have no overrides and no running or queued "
        "tests. Takes effect at the next publish_config.",
        {"key": {"type": "string"}, "why": WHY_NOW},
        ["key", "why"],
    ),
    _tool(
        "save_override",
        "Give some players a different value for a variable than its default, in the draft: "
        "everyone, or an audience, platforms, countries or a version range. Pass override_id to "
        "change one (see get_config). Players get it after publish_config. Order matters: the "
        "first matching override wins (order_overrides).",
        {
            "override_id": {"type": "string", "description": "Leave out to add one."},
            **OVERRIDE_FIELDS,
            "why": WHY_NOW,
        },
        ["key", "value", "why"],
    ),
    _tool(
        "delete_override",
        "Remove an override from the draft; takes effect at the next publish_config.",
        {"override_id": {"type": "string"}, "why": WHY_NOW},
        ["override_id", "why"],
    ),
    _tool(
        "order_overrides",
        "Set the order overrides are checked in (first match wins). Send every override's id.",
        {"ids": {"type": "array", "items": {"type": "string"}}},
        ["ids"],
    ),
    _tool(
        "publish_config",
        "Publish the draft: every change since the last version (variables, overrides, settings) "
        "reaches players as a new version at their next refresh. Read get_config first so you "
        "know what is unpublished, and pass expected_version so it fails if someone published in "
        "between. Reversible with rollback_config.",
        {
            "why": WHY_NOW,
            "expected_version": {
                "type": "integer",
                "description": "The version you read; refused if it moved since.",
            },
        },
        ["why"],
    ),
    _tool(
        "rollback_config",
        "Publish an earlier version again (list_config_versions) as a new version. Use it when a "
        "published change is hurting players.",
        {"version": {"type": "integer", "minimum": 1}, "why": WHY_NOW},
        ["version", "why"],
    ),
    _tool(
        "update_game_settings",
        "The game's protection and delivery settings. Changes publish a new version. The "
        "queue's settings are set_test_queue; what the AI may do is not changeable here.",
        {**SETTINGS_FIELDS, "why": WHY_NOW},
        ["why"],
    ),
    _tool(
        "decide_variable_request",
        "Answer a variable request in get_config: accept it (it becomes a variable) or decline.",
        {
            "request_id": {"type": "string"},
            "status": {"type": "string", "enum": ["accepted", "declined"]},
            "note": TEXT,
        },
        ["request_id", "status"],
    ),
]

TEST_NAMES = tuple(tool["name"] for tool in TEST_TOOLS)
CONFIG_NAMES = tuple(tool["name"] for tool in CONFIG_TOOLS)
MANAGE_NAMES = (*TEST_NAMES, *CONFIG_NAMES)
# The permission on the key that opens each group of tools.
PERMISSION_OF = {
    **{name: "can_run_tests" for name in TEST_NAMES},
    **{name: "can_edit_config" for name in CONFIG_NAMES},
}


def names_for(key):
    """The manage tools a key may call."""
    return tuple(name for name in MANAGE_NAMES if key.get(PERMISSION_OF[name]))


def _why(args):
    why = str(args.get("why") or "").strip()
    if not why:
        raise ToolError("why: say why you are doing this; it is kept in the audit log")
    return why[:2000]


def _model(model, data):
    try:
        return model(**data)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ToolError(f"{where}: {first['msg']}".strip(": ")) from None


def _id(args, name="experiment_id"):
    value = str(args.get(name) or "").strip()
    if not value:
        raise ToolError(f"{name}: which one?")
    return value


def _body(args, *skip):
    return {key: value for key, value in args.items() if key not in ("game_id", *skip)}


# ---- tests


def _update_experiment(storage, game_id, args, actor):
    experiment_id = _id(args)
    body = _model(ExperimentIn, _body(args, "experiment_id"))
    return experiments.save(
        storage, game_id, body, actor, experiment_id=experiment_id, via="ai", manages=True
    )


def _delete_experiment(storage, game_id, args, actor):
    experiments.delete_draft(storage, game_id, _id(args), actor, manages=True)
    return {"deleted": _id(args)}


def _get_experiment_room(storage, game_id, args, actor):
    return experiments.room(storage, game_id, _id(args))


def _start_experiment(storage, game_id, args, actor):
    body = _model(ExperimentStart, {"note": _why(args), "split": args.get("split")})
    return experiments.start(
        storage, game_id, _id(args), actor, note=body.note, split=body.split, via="ai"
    )


def _extend_experiment(storage, game_id, args, actor):
    body = _model(ExperimentExtend, {"max_days": args.get("max_days"), "why": _why(args)})
    return experiments.extend(storage, game_id, _id(args), body.max_days, actor, body.why, via="ai")


def _pause_experiment(storage, game_id, args, actor):
    note = _model(ExperimentAction, {"note": _why(args)}).note
    return experiments.pause(storage, game_id, _id(args), actor, note)


def _stop_experiment(storage, game_id, args, actor):
    note = _model(ExperimentAction, {"note": _why(args)}).note
    return experiments.stop(storage, game_id, _id(args), actor, note)


def _ship_experiment(storage, game_id, args, actor):
    decision = _model(
        ShipDecision,
        {
            "variant": args.get("variant"),
            "audience_id": args.get("audience_id"),
            "note": _why(args),
        },
    )
    return experiments.decide(storage, game_id, _id(args), decision, actor)


def _refresh_experiment(storage, game_id, args, actor):
    experiments.refresh_results(storage, game_id, _id(args))
    return experiments.read(storage, game_id, _id(args))


def _queue_experiment(storage, game_id, args, actor):
    return experiment_queue.add(storage, game_id, _id(args), actor)


def _unqueue_experiment(storage, game_id, args, actor):
    return experiment_queue.remove(storage, game_id, _id(args), actor)


def _order_queue(storage, game_id, args, actor):
    ids = args.get("ids")
    if not isinstance(ids, list):
        raise ToolError("ids: send the queued tests' ids as a list")
    return experiment_queue.reorder(storage, game_id, [str(item) for item in ids], actor)


def _set_test_queue(storage, game_id, args, actor):
    changes = {key: args.get(key) for key in ("tests_at_once", "queue_on")}
    if all(value is None for value in changes.values()):
        raise ToolError("Send tests_at_once, queue_on or both")
    body = _model(
        GameSettingsIn, {key: value for key, value in changes.items() if value is not None}
    )
    return remote_config.save_settings(
        storage, game_id, body.model_dump(exclude_none=True), actor, via="ai"
    )


def _update_audience(storage, game_id, args, actor):
    body = _model(
        AudienceIn,
        {
            "name": args.get("name"),
            "description": args.get("description") or "",
            "rules": args.get("rules") or {},
        },
    )
    return audiences.save(
        storage, game_id, body, actor, manages=True, audience_id=_id(args, "audience_id"), via="ai"
    )


def _delete_audience(storage, game_id, args, actor):
    audiences.delete(storage, game_id, _id(args, "audience_id"), actor)
    return {"deleted": _id(args, "audience_id")}


def _save_goal(storage, game_id, args, actor):
    goal_id = args.get("goal_id")
    body = _model(GoalIn, _body(args, "goal_id"))
    return experiment_ai.save_goal(storage, game_id, body, actor, str(goal_id) if goal_id else None)


def _delete_goal(storage, game_id, args, actor):
    experiment_ai.delete_goal(storage, game_id, _id(args, "goal_id"), actor)
    return {"deleted": _id(args, "goal_id")}


def _decide_proposal(storage, game_id, args, actor):
    if not isinstance(args.get("approve"), bool):
        raise ToolError("approve: true to approve, false to reject")
    body = _model(ProposalDecision, {"approve": args["approve"], "note": args.get("note") or ""})
    return experiment_ai.decide_proposal(storage, game_id, _id(args, "proposal_id"), body, actor)


def _withdraw_proposal(storage, game_id, args, actor):
    experiment_ai.withdraw(storage, game_id, _id(args, "proposal_id"), actor)
    return {"withdrawn": _id(args, "proposal_id")}


def _save_game_profile(storage, game_id, args, actor):
    return experiment_ai.save_profile(storage, game_id, _model(GameProfileIn, _body(args)), actor)


def _delete_learning(storage, game_id, args, actor):
    experiment_ai.delete_learning(
        storage, _id(args, "learning_id"), actor, lambda _: True, game_id=game_id
    )
    return {"deleted": _id(args, "learning_id")}


# ---- config


def _update_variable(storage, game_id, args, actor):
    why = _why(args)
    spec = _model(VariableSpec, _body(args, "why"))
    return remote_config.save_variable(storage, game_id, spec, actor, via="ai", reason=why)


def _archive_variable(storage, game_id, args, actor):
    _why(args)
    remote_config.archive_variable(storage, game_id, _id(args, "key"), actor)
    return {"archived": _id(args, "key")}


def _save_override(storage, game_id, args, actor):
    why = _why(args)
    override_id = args.get("override_id")
    body = _model(OverrideIn, _body(args, "why", "override_id"))
    return remote_config.save_override(
        storage,
        game_id,
        body,
        actor,
        str(override_id) if override_id else None,
        via="ai",
        reason=why,
    )


def _delete_override(storage, game_id, args, actor):
    _why(args)
    remote_config.delete_override(storage, game_id, _id(args, "override_id"), actor)
    return {"deleted": _id(args, "override_id")}


def _order_overrides(storage, game_id, args, actor):
    ids = args.get("ids")
    if not isinstance(ids, list):
        raise ToolError("ids: send the overrides' ids as a list")
    return remote_config.order_overrides(storage, game_id, [str(item) for item in ids], actor)


def _publish_config(storage, game_id, args, actor):
    body = _model(Publish, {"note": _why(args), "expected_version": args.get("expected_version")})
    return remote_config.publish(
        storage, game_id, actor, body.note, body.expected_version, via="ai"
    )


def _rollback_config(storage, game_id, args, actor):
    body = _model(Rollback, {"version": args.get("version"), "note": _why(args)})
    return remote_config.rollback(storage, game_id, body.version, actor, body.note)


# What the AI may do on its own is an admin's choice on the website, never a tool's.
ADMIN_ONLY_SETTINGS = ("ai_mode", "agent_runs_per_day")
QUEUE_SETTINGS = ("tests_at_once", "queue_on")


def _update_game_settings(storage, game_id, args, actor):
    _why(args)
    refused = [key for key in (*ADMIN_ONLY_SETTINGS, *QUEUE_SETTINGS) if key in args]
    if refused:
        raise ToolError(
            f"{', '.join(refused)} can't be set here: use set_test_queue for the queue; "
            "an admin sets what the AI may do on the website"
        )
    body = _model(GameSettingsIn, _body(args, "why"))
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise ToolError("Send at least one setting to change")
    return remote_config.save_settings(storage, game_id, changes, actor, via="ai")


def _decide_variable_request(storage, game_id, args, actor):
    body = _model(RequestDecision, {"status": args.get("status"), "note": args.get("note") or ""})
    return remote_config.decide_request(storage, game_id, _id(args, "request_id"), body, actor)


_HANDLERS = {
    "update_experiment": _update_experiment,
    "delete_experiment": _delete_experiment,
    "get_experiment_room": _get_experiment_room,
    "start_experiment": _start_experiment,
    "extend_experiment": _extend_experiment,
    "pause_experiment": _pause_experiment,
    "stop_experiment": _stop_experiment,
    "ship_experiment": _ship_experiment,
    "refresh_experiment": _refresh_experiment,
    "queue_experiment": _queue_experiment,
    "unqueue_experiment": _unqueue_experiment,
    "order_queue": _order_queue,
    "set_test_queue": _set_test_queue,
    "update_audience": _update_audience,
    "delete_audience": _delete_audience,
    "save_goal": _save_goal,
    "delete_goal": _delete_goal,
    "decide_proposal": _decide_proposal,
    "withdraw_proposal": _withdraw_proposal,
    "save_game_profile": _save_game_profile,
    "delete_learning": _delete_learning,
    "update_variable": _update_variable,
    "archive_variable": _archive_variable,
    "save_override": _save_override,
    "delete_override": _delete_override,
    "order_overrides": _order_overrides,
    "publish_config": _publish_config,
    "rollback_config": _rollback_config,
    "update_game_settings": _update_game_settings,
    "decide_variable_request": _decide_variable_request,
}
assert set(_HANDLERS) == set(MANAGE_NAMES)


def run(storage, game_id, name, arguments, actor, key):
    """One tool call by a key that may use it and may see this game. Returns what to answer.

    The key's permission is checked here as well as when tools are listed, so a client that
    calls a tool it was never shown is refused the same way.
    """
    if name not in names_for(key):
        raise ToolError(f"This key may not use {name}. An admin sets its permissions.")
    if not features.enabled(storage, game_id, fresh=True):
        raise ToolError("Remote Config is turned off for this game. An admin turns it on.")
    args = {field: value for field, value in arguments.items() if field != "game_id"}
    try:
        return _HANDLERS[name](storage, game_id, args, actor)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'value'}: {item['msg']}"
            for item in error.errors()
        )
        raise ToolError(f"Bad arguments: {problems}") from error


def answer(result):
    return json.dumps(result, ensure_ascii=False, default=str)
