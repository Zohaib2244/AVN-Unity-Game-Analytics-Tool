"""The memory tools an MCP key may also use when the admin has let it write (mcp_server.py).

They keep what the team learned and what waits for the next build. A writing key also gets
NutBot's test and config tools, which only save drafts and proposals a person has to approve.
"""

from pydantic import ValidationError

from . import game_memory, releases
from .models import timestamp
from .nutbot_base import ToolError, _tool

FINDING_KINDS = ("finding", "decision", "other")
TEXT = {"type": "string"}

WRITE_TOOLS = [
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


_HANDLERS = {
    "record_finding": _record_finding,
    "add_to_next_build": _add_to_next_build,
    "update_next_build": _update_next_build,
}
