"""The MCP server for outside agents (Claude Code, Codex, the Claude app, ...).

NutBot's tools already answer most questions; this serves the ones that only read, to anyone
holding an MCP key (mcp_keys.py). The list below is the whole NutBot surface: a tool that is not
named here cannot be called, whatever its name, so a new NutBot tool that changes data stays out
until someone adds it on purpose (tests/test_mcp.py checks that a read key can't write).

A key the admin lets write also gets mcp_write.py's memory tools and NutBot's test tools that
save drafts and proposals. Two more permissions, set per key, open mcp_manage.py: running the A/B
test pipeline (start, stop, queue, ship winners) and editing Remote Config (variables, overrides,
publish, roll back). Without them a key never changes what players get.

A key sees only the games its scope allows; NutBot's tools run with no rights to write, and their
own date and filter defaults are replaced by "the last 30 days, test data hidden".
"""

import copy
import json
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException

from . import mcp_manage, mcp_protocol, mcp_write, usage
from .nutbot import TOOLS, Run
from .nutbot_base import ToolError
from .nutbot_experiments import EXPERIMENT_READ_ONLY, EXPERIMENT_WRITES
from .nutbot_extras import EXTRA_READ_ONLY
from .nutbot_playertools import PLAYER_READ_ONLY
from .nutbot_systems import SYSTEM_READ_ONLY

# Everything below only reads. Names that change data or build a card for a page are left out.
READ_ONLY_TOOLS = (
    "list_events",
    "get_overview",
    "run_funnel",
    "get_journeys",
    "list_journey_players",
    "get_player_story",
    "find_players",
    "get_level_progress",
    "get_player_events",
    "get_player_levels",
    "compare_player",
    "get_level_detail",
    "get_exits",
    "compare_cohorts",
    "get_behaviour",
    "get_level_features",
    "get_event_activity",
    "get_sessions",
    "get_retention",
    "compare_segments",
    "get_ad_revenue",
    "get_ad_health",
    "get_ad_serving",
    "get_acquisition",
    "get_ltv",
    "compare_player_groups",
    "list_saved_groups",
    "explain_conditions",
    *SYSTEM_READ_ONLY,
    *PLAYER_READ_ONLY,
    *EXTRA_READ_ONLY,  # includes get_history and get_about_game
    *EXPERIMENT_READ_ONLY,  # each game's AI setting (Tests → AI) must allow these
)
LOCAL_TOOLS = ("list_games",)

INSTRUCTIONS = (
    "Read-only analytics for mobile games. Call list_games first to get game ids, then pass "
    "game_id to every other tool. Dates are YYYY-MM-DD in UTC and default to the last 30 days; "
    "editor and development builds are left out unless include_test_data is true. Results are "
    "kept short, so ask for a narrower range or fewer rows when one is cut. Read "
    "get_analysis_guide once; its topics remote-config and experiments explain config and A/B "
    "tests, and get_story gives one variable, test or audience's whole history."
)

# Said instead of the read-only instructions to a key that may write.
_MANAGER_HEAD = (
    "You help manage mobile games. Call list_games first, then pass game_id to every other tool. "
    "Before advising, read get_analysis_guide (topics remote-config and experiments), "
    "get_history (builds, config changes, findings, decisions) and "
    "get_next_build, so you don't repeat what was already tried. Judge results from the "
    "analytics tools and say how many players they rest on. Record what you learn or what is "
    "decided with record_finding. Put changes that need a build in add_to_next_build, and mark "
    "them done with the version once they ship. "
)
_DRAFTS_ONLY = (
    "For A/B tests: plan_experiment, then "
    "draft_experiment, then propose_change so a person can start it; read results with "
    "get_experiment_results. add_variable puts a new config variable in the draft; a person "
    "publishes it. A published value changes only through propose_change (kind config). "
)
_NEVER_CHANGES_PLAYERS = (
    "You never change what players get: tell the person what is waiting in Tests → AI. "
)
_DATES = (
    "Dates are YYYY-MM-DD in UTC; editor and development builds are left out unless "
    "include_test_data is true."
)
MANAGER_INSTRUCTIONS = _MANAGER_HEAD + _DRAFTS_ONLY + _NEVER_CHANGES_PLAYERS + _DATES

# Said to a key that may run tests and/or edit config, instead of the drafts-only paragraph.
OPERATOR_INSTRUCTIONS = (
    "This key can run the game's A/B tests and Remote Config yourself, so the person does not "
    "have to open the website. Changes you make reach real players: read get_analysis_guide "
    "(topics remote-config and experiments) first, check get_config, list_experiments and "
    "get_queue_plan before acting, and give a `why` with the evidence for every change; it is "
    "kept in the audit log under this key's name. Flow: plan_experiment, draft_experiment, "
    "get_experiment_room, then start_experiment (or queue_experiment to wait for a free slot); "
    "read get_experiment_results and judge it before stopping a test or shipping a winner with "
    "ship_experiment. Config changes are a draft until publish_config; pass expected_version "
    "and use rollback_config if a published change hurts players. A player is in one test at a "
    "time, and players who buy stay out of tests unless the test adds them. If a tool says this "
    "key may not use it, tell the person which permission to add under Agent access."
)

LIST_GAMES = {
    "name": "list_games",
    "description": "The games this key can read: id, name, platform, bundle id and workspace. "
    "Call this first; every other tool takes one of these ids as game_id.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

RANGE_WORDS = {
    "start": "First day, YYYY-MM-DD (UTC). Defaults to 29 days before the end.",
    "end": "Last day (included), YYYY-MM-DD (UTC). Defaults to today.",
    "include_test_data": "Include editor and development builds. Defaults to false.",
}


def external_tool(tool):
    """A NutBot tool as an outside agent should see it: no open game, no dashboard, read-only."""
    tool = copy.deepcopy(tool)
    schema = tool["inputSchema"]
    properties = schema["properties"]
    properties["game_id"] = {
        "type": "string",
        "description": "The game to read. Get ids from list_games.",
    }
    schema["required"] = ["game_id", *[item for item in schema["required"] if item != "game_id"]]
    for key, words in RANGE_WORDS.items():
        if key in properties:
            properties[key]["description"] = words
    tool["annotations"] = {
        "title": tool["name"].replace("_", " ").capitalize(),
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": False,
    }
    return tool


WRITE_NAMES = (*mcp_write.WRITE_NAMES, *sorted(EXPERIMENT_WRITES))


def write_tool(tool):
    """A writing tool as an outside agent sees it."""
    listed = external_tool(tool)
    listed["annotations"]["readOnlyHint"] = False
    return listed


class McpServer:
    def __init__(self, settings, accounts, nutbot, keys, invalidate_reads=None):
        self.settings = settings
        self.accounts = accounts
        self.nutbot = nutbot
        self.keys = keys
        self.invalidate_reads = invalidate_reads
        self._recent = defaultdict(deque)
        self._lock = threading.Lock()
        self._query_slots = threading.BoundedSemaphore(settings.mcp_concurrent_queries)
        by_name = {tool["name"]: tool for tool in TOOLS}
        missing = [name for name in READ_ONLY_TOOLS if name not in by_name]
        if missing:
            raise RuntimeError(f"MCP tools that NutBot doesn't have: {', '.join(missing)}")
        list_games = copy.deepcopy(LIST_GAMES)
        list_games["annotations"] = {
            "title": "List games",
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }
        self.tools = [list_games, *(external_tool(by_name[name]) for name in READ_ONLY_TOOLS)]
        drafting = [by_name[name] for name in sorted(EXPERIMENT_WRITES)]
        self.write_tools = [write_tool(tool) for tool in (*mcp_write.WRITE_TOOLS, *drafting)]
        self.manage_tools = {
            tool["name"]: write_tool(tool)
            for tool in (*mcp_manage.TEST_TOOLS, *mcp_manage.CONFIG_TOOLS)
        }

    def _names(self, key):
        extra = WRITE_NAMES if key.get("can_write") else ()
        return (*LOCAL_TOOLS, *READ_ONLY_TOOLS, *extra, *mcp_manage.names_for(key))

    # ---- one JSON-RPC message from someone holding a key

    def handle(self, key, payload):
        writes = bool(key.get("can_write"))
        managed = mcp_manage.names_for(key)
        tools = [*self.tools, *self.write_tools] if writes else list(self.tools)
        tools += [self.manage_tools[name] for name in managed]
        if managed:
            instructions = _MANAGER_HEAD + OPERATOR_INSTRUCTIONS + " " + _DATES
        else:
            instructions = MANAGER_INSTRUCTIONS if writes else INSTRUCTIONS
        return mcp_protocol.handle(
            payload,
            tools=tools,
            call=lambda name, arguments: self._call(key, name, arguments),
            name="avn-analytics",
            instructions=instructions,
        )

    def _within_rate(self, key_id):
        now = time.monotonic()
        with self._lock:
            recent = self._recent[key_id]
            while recent and now - recent[0] > 60:
                recent.popleft()
            if len(recent) >= self.settings.mcp_calls_per_minute:
                return False
            recent.append(now)
        return True

    def _call(self, key, name, arguments):
        if name in self._names(key):
            usage.note(what=name, shape=usage.argument_shape(arguments))
        text, error = self._call_tool(key, name, arguments)
        if error:
            usage.note(outcome=usage.outcome_for(400, text))
        return text, error

    def _call_tool(self, key, name, arguments):
        if not isinstance(arguments, dict) or name not in self._names(key):
            return f"There is no tool called {name}.", True
        needs_slot = name != "list_games"
        # Return a tool error immediately so excess queries never queue in the admin server.
        if needs_slot and not self._query_slots.acquire(blocking=False):
            return "Analytics is busy. Wait a little and retry this query.", True
        try:
            return self._run_tool(key, name, arguments)
        except HTTPException as error:
            if error.status_code != 504:
                raise
            return str(error.detail), True
        finally:
            if needs_slot:
                self._query_slots.release()

    def _run_tool(self, key, name, arguments):
        if not self._within_rate(key["id"]):
            return "Too many calls this minute. Wait a little and try again.", True
        self.keys.used(key["id"])
        games = self.keys.games(key)
        if name == "list_games":
            usage.mark("registry")
            return self._list_games(games)
        game_id = str(arguments.get("game_id") or "")
        if not game_id and len(games) == 1:
            game_id = games[0]["id"]
        if not game_id:
            return "Pass game_id. list_games shows the ids you can use.", True
        if game_id not in {game["id"] for game in games}:
            return "You can't look at that game.", True
        usage.note(game_id=game_id)
        if name in mcp_write.WRITE_NAMES:
            return self._write(key, game_id, name, arguments)
        if name in mcp_manage.MANAGE_NAMES:
            return self._manage(key, game_id, name, arguments)
        run = Run(
            token="mcp",
            principal=self.keys.principal(key, games),
            game_id=game_id,
            workspace_id=self.accounts.workspace_of_game(game_id),
            can_write=False,
            defaults=self.nutbot._defaults({}),
        )
        result = self.nutbot._answer_tool(run, name, {**arguments, "game_id": game_id})
        if name in EXPERIMENT_WRITES and not result[1] and self.invalidate_reads:
            self.invalidate_reads(game_id)
        return result

    def _write(self, key, game_id, name, arguments):
        actor = self.keys.principal(key).email
        try:
            result = mcp_write.run(self.nutbot.storage, game_id, name, arguments, actor)
        except ToolError as error:
            return str(error), True
        except HTTPException as error:
            return str(error.detail), True
        if self.invalidate_reads:
            self.invalidate_reads(game_id)
        return json.dumps(result, ensure_ascii=False, default=str), False

    def _manage(self, key, game_id, name, arguments):
        actor = self.keys.principal(key).email
        try:
            result = mcp_manage.run(self.nutbot.storage, game_id, name, arguments, actor, key)
        except ToolError as error:
            return str(error), True
        except HTTPException as error:
            return str(error.detail), True
        if self.invalidate_reads:
            self.invalidate_reads(game_id)
        return mcp_manage.answer(result), False

    def _list_games(self, games):
        names = self.accounts.workspace_names()
        listed = [
            {
                "id": game["id"],
                "name": game["name"],
                "platform": game["platform"],
                "bundle_id": game["bundle_id"],
                "workspace": names.get(game.get("workspace_id"), ""),
                "archived": bool(game.get("archived_at")),
            }
            for game in games
        ]
        return json.dumps({"games": listed}, ensure_ascii=False), False
