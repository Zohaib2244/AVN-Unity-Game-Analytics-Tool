"""The tools an MCP key may also use when the admin has let it write (mcp_server.py).

They keep the team's memory of a game and prepare changes. None of them changes what players get:
a config value is only saved to the draft, and a person publishes it on the Config page.
"""

from pydantic import ValidationError

from . import features, game_memory, releases, remote_config
from .experiment_models import VariableRequestIn, VariableSpec
from .models import timestamp
from .nutbot_base import ToolError, _tool

FINDING_KINDS = ("finding", "decision", "other")
SPEC_FIELDS = ("key", "type", "default", "min", "max", "allowed", "live", "description")
TEXT = {"type": "string"}
VALUE = {"description": "A value of the variable's type (true/false, number, text or JSON)."}

READS = ("get_config_draft",)

WRITE_TOOLS = [
    _tool(
        "get_config_draft",
        "The Remote Config draft: every variable with its type and draft value, what is not "
        "published yet, and the variables waiting for a person to accept.",
        {},
    ),
    _tool(
        "record_finding",
        "Save what you learned or what was decided, so it stays on the game's timeline for the "
        "next person or agent. In details say why, what was done and how it turned out, with the "
        "numbers and dates behind it. Don't record guesses as findings.",
        {
            "kind": {"type": "string", "enum": list(FINDING_KINDS)},
            "title": {**TEXT, "description": "One line, at most 120 characters."},
            "details": {**TEXT, "description": "At most 2000 characters."},
        },
        ["kind", "title"],
    ),
    _tool(
        "add_to_next_build",
        "Line up a change that needs a new build of the game (code, art, levels, a new config "
        "variable). Read get_next_build first so it isn't listed twice.",
        {
            "title": {**TEXT, "description": "The change, at most 160 characters."},
            "why": {**TEXT, "description": "The evidence for it, at most 2000 characters."},
        },
        ["title"],
    ),
    _tool(
        "update_next_build",
        "Mark an item done or dropped (give the version it shipped in), or reword it.",
        {
            "item_id": TEXT,
            "status": {"type": "string", "enum": ["open", "done", "dropped"]},
            "version": TEXT,
            "title": TEXT,
            "why": TEXT,
        },
        ["item_id"],
    ),
    _tool(
        "draft_config_value",
        "Change one variable's value in the Remote Config draft. Players get nothing until a "
        "person publishes it on the Config page; tell them what you changed and why.",
        {"key": TEXT, "value": VALUE, "reason": TEXT},
        ["key", "value", "reason"],
    ),
    _tool(
        "request_config_variable",
        "Ask for a new Remote Config variable. A person accepts it on the Config page, and the "
        "game must read it in a new build before it does anything.",
        {
            "key": TEXT,
            "type": {"type": "string", "enum": ["bool", "int", "float", "string", "json"]},
            "default": VALUE,
            "description": TEXT,
            "where_used": TEXT,
            "why": TEXT,
        },
        ["key", "type", "default", "why"],
    ),
]
WRITE_NAMES = tuple(tool["name"] for tool in WRITE_TOOLS)


def run(storage, game_id, name, arguments, actor):
    """One tool call by a key that may write and may see this game. Returns what to answer."""
    args = {key: value for key, value in arguments.items() if key != "game_id"}
    try:
        return _HANDLERS[name](storage, game_id, args, actor)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'value'}: {item['msg']}"
            for item in error.errors()
        )
        raise ToolError(f"Bad arguments: {problems}") from error


def _get_config_draft(storage, game_id, args, actor):
    features.require(storage, game_id)
    found = remote_config.overview(storage, game_id)
    return {
        key: found[key]
        for key in ("variables", "overrides", "unpublished", "published_version", "requests")
    }


def _record_finding(storage, game_id, args, actor):
    if args.get("kind") not in FINDING_KINDS:
        raise ToolError(f"kind is one of: {', '.join(FINDING_KINDS)}")
    body = releases.HistoryNoteIn(at=timestamp(), **args)
    return releases.add_note(storage, game_id, body, actor)


def _add_to_next_build(storage, game_id, args, actor):
    return game_memory.add_item(storage, game_id, game_memory.NextBuildIn(**args), actor)


def _update_next_build(storage, game_id, args, actor):
    item_id = str(args.pop("item_id", ""))
    return game_memory.change_item(storage, game_id, item_id, game_memory.NextBuildChange(**args))


def _draft_config_value(storage, game_id, args, actor):
    features.require(storage, game_id)
    key, reason = str(args.get("key", "")), str(args.get("reason", ""))[:1000]
    if "value" not in args or not reason.strip():
        raise ToolError("Give the value and the reason for it.")
    current = remote_config.variables(storage, game_id).get(key)
    if current is None:
        raise ToolError(f"There is no variable called {key}. get_config_draft lists them.")
    spec = VariableSpec(
        **{name: current[name] for name in SPEC_FIELDS if name != "default"},
        default=args["value"],
    )
    saved = remote_config.save_variable(storage, game_id, spec, actor, via="ai", reason=reason)
    return {
        "key": key,
        "was": current["default"],
        "draft": saved["default"],
        "published": False,
        "next": "A person publishes it on the Config page.",
    }


def _request_config_variable(storage, game_id, args, actor):
    features.require(storage, game_id)
    body = VariableRequestIn(**args)
    return remote_config.request_variable(storage, game_id, body, actor, via="ai")


_HANDLERS = {
    "get_config_draft": _get_config_draft,
    "record_finding": _record_finding,
    "add_to_next_build": _add_to_next_build,
    "update_next_build": _update_next_build,
    "draft_config_value": _draft_config_value,
    "request_config_variable": _request_config_variable,
}
