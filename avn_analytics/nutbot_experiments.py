"""NutBot's Remote Config, audience and A/B test tools.

Reading tools describe the config, audiences, tests, goals and learnings. Writing tools only
save drafts or put proposals in the team's inbox: nothing an AI does here reaches players until
a lead approves it on the website. Every tool refuses while the game's AI setting is "off".
"""

from pydantic import ValidationError

from . import (
    agent_story,
    audiences,
    experiment_ai,
    experiment_queue,
    experiments,
    features,
    remote_config,
    remote_config_stats,
)
from .experiment_models import (
    AudienceIn,
    ExperimentIn,
    LearningIn,
    PlanQuery,
    VariableRequestIn,
    VariableSpec,
)
from .nutbot_base import ToolError, _tool

METRIC = {"type": "string", "enum": list(experiments.METRICS)}
RULES = {
    "type": "object",
    "description": (
        "Audience rules. Static (checked when the game asks): platforms, countries (ISO codes), "
        "min_version, max_version, device_tiers (low/mid/high), ram_mb {min,max}, "
        "days_since_install {min,max}, random_percent. Behaviour (from history): payer (bool), "
        "lifetime_revenue {min,max} USD, level_completed {min,max}, active_days {min,max} in "
        "the last 30 days, days_since_seen {min,max}, media_sources, campaigns, organic (bool), "
        "events [{event, param, op, values or value, min_count, days, missing}]. Event rules "
        "count matching events in the last 1-30 days; min_count defaults to 1. missing=true "
        "matches players with fewer than min_count matching events. Parameter ops are eq/neq "
        "(values list), contains, gt, gte, lt and lte (one value; numeric ops compare numbers)."
    ),
}
VARIANTS = {
    "type": "array",
    "minItems": 2,
    "maxItems": 5,
    "description": "The first variant is the control (usually the current values, values {}).",
    "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Short id such as A, B."},
            "name": {"type": "string"},
            "weight": {"type": "number"},
            "values": {"type": "object", "description": "variable key -> value"},
        },
        "required": ["id", "name"],
        "additionalProperties": False,
    },
}
WHY = {
    "type": "string",
    "description": "Why: the evidence (with numbers from tools) and what you expect to happen.",
}
EVIDENCE = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Short lines naming the figures and learnings this rests on.",
}

EXPERIMENT_TOOLS = [
    _tool(
        "get_config",
        "The game's Remote Config: variables (type, default, bounds, live or launch-only), "
        "overrides (who gets which value), the published version and unpublished changes, the "
        "builds that report which variables, protection settings and variable requests.",
        {},
    ),
    _tool(
        "get_config_health",
        "Is config reaching players: launches on fresh / cached / default values, fetch failures "
        "by reason and app version, and builds that can't read a running test's variables.",
        {"days": {"type": "integer", "minimum": 1, "maximum": 30}},
    ),
    _tool(
        "get_config_stats",
        "Remote Config delivery totals, unique players, per-variable value sources, client "
        "failures, server refusals, latency and app-version/platform breakdowns.",
        {"days": {"type": "integer", "minimum": 1, "maximum": 90}},
    ),
    _tool(
        "list_audiences",
        "Saved audiences with their rules, how many players match now, and which overrides or "
        "tests use them; plus how many players are kept out of tests. Players who buy have "
        "their own ready audience and join a test only when it adds them.",
        {},
    ),
    _tool(
        "preview_audience",
        "How many players some audience rules would hold (seen in 30 and 7 days, new per day, "
        "payers) before saving it. Use it to check an audience is big enough to test on.",
        {"rules": RULES},
        ["rules"],
    ),
    _tool(
        "list_experiments",
        "Every A/B test: status (draft, running, paused, ended, decided), goal, variants, "
        "audience, players so far and the one-line state of its results; plus unread alerts and "
        "the queue: drafts that start one by one, in order, as running tests finish (reason says "
        "what holds one back).",
        {},
    ),
    _tool(
        "get_queue_plan",
        "The test queue in order with when each queued test should start and how many days it "
        "needs, how many tests run at once, and whether the queue is on.",
        {},
    ),
    _tool(
        "list_config_versions",
        "Published config versions, newest first: number, when, who and the note. Use it to "
        "pick a version to roll back to, or to see what changed lately.",
        {},
    ),
    _tool(
        "get_config_audit",
        "The game's change log for config and tests: who (a person, or an agent key) did what, "
        "when, the before and after, and the reason. Narrow with target (a variable key, a test "
        "id).",
        {"target": {"type": "string"}},
    ),
    _tool(
        "get_experiment_results",
        "One test in full: its setup and results per metric (each variant against the control: "
        "difference, 95% range, chance of being better, expected loss), the sample ratio check, "
        "the goal by platform and country, and the plain verdict.",
        {"experiment_id": {"type": "string"}},
        ["experiment_id"],
    ),
    _tool(
        "plan_experiment",
        "How long a test would take at this game's traffic: the goal metric's current value, "
        "players needed per variant to detect change_percent, days needed, the share let in on "
        "day one (ramp_percent), the players per variant with a complete goal by day max_days "
        "and at the final verdict, and the smallest change 6 weeks could detect. "
        "Call it before proposing any test.",
        {
            "goal": METRIC,
            "change_percent": {"type": "number", "description": "Relative change, e.g. 10."},
            "audience_id": {"type": "string"},
            "share_percent": {"type": "number"},
            "variants": {"type": "integer", "minimum": 2, "maximum": 5},
            "enrol": {"type": "string", "enum": ["new", "all"]},
            "include_buyers": {"type": "boolean", "description": "Count players who bought too."},
            "max_days": {"type": "integer", "description": "The longest length; default 42."},
        },
        ["goal"],
    ),
    _tool(
        "list_goals",
        "The goals the leads set for this game (metric, target, audience, deadline) with the "
        "metric's current value.",
        {},
    ),
    _tool(
        "get_learnings",
        "What earlier tests and the team learned, from this game and similar ones (each with its "
        "similarity 0-1 and evidence strength), including rejected proposals and their reasons. "
        "Read before proposing so you build on them and never repeat a rejected idea.",
        {
            "variable": {"type": "string"},
            "search": {"type": "string"},
            "min_similarity": {"type": "number", "minimum": 0, "maximum": 1},
        },
    ),
    _tool(
        "estimate_change",
        "A what-if estimate for changing a variable, from earlier results in similar games: "
        "expected relative effect on a metric with a range and confidence, and its full "
        "explanation (the learnings used, the arithmetic, assumptions, the cheapest test that "
        "would settle it). Always pass the explanation on; never present it as a result.",
        {
            "variable": {"type": "string"},
            "metric": METRIC,
            "change": {"type": "string", "description": "In words, e.g. 90 → 60 seconds."},
            "audience_id": {"type": "string"},
        },
        ["variable", "metric"],
    ),
    _tool(
        "get_inbox",
        "Proposals waiting for a lead and variable requests, so you don't propose twice. With "
        "include_decided it also lists what was approved, rejected or withdrawn, who decided, "
        "their note and what happened, so you can see what was already asked and answered.",
        {"include_decided": {"type": "boolean"}},
    ),
    _tool(
        "get_story",
        "The whole story of one variable (its key), test or audience (its id): what it is and "
        "why it exists, every change with who made it, when and for what reason, the tests, "
        "overrides, audiences and proposals that touch it, and what was learned. Read it before "
        "changing or building on anything, instead of guessing why it is the way it is.",
        {
            "kind": {"type": "string", "enum": list(agent_story.KINDS)},
            "item": {
                "type": "string",
                "description": "A variable's key, or a test's or audience's id.",
            },
        },
        ["kind", "item"],
    ),
    _tool(
        "add_variable",
        "Add a new Remote Config variable to the draft. Only a person or an agent adds variables; "
        "a build never does. The key and type must match what the game's code reads. Players get "
        "nothing until a lead publishes. It can't change a variable that exists: use "
        "propose_change kind config for that.",
        {
            "key": {
                "type": "string",
                "description": "Exactly as the code reads it, e.g. ad_interstitial_interval",
            },
            "type": {"type": "string", "enum": ["int", "float", "bool", "string", "json"]},
            "default": {"description": "The value the game uses today."},
            "min": {"type": "number"},
            "max": {"type": "number"},
            "allowed": {"type": "array"},
            "live": {"type": "boolean", "description": "May change during a session."},
            "description": {"type": "string", "description": "What it changes in the game."},
            "why": WHY,
        },
        ["key", "type", "default", "description", "why"],
    ),
    _tool(
        "request_variable",
        "Ask for a new Remote Config variable the game doesn't read yet (a developer adds it in a "
        "build). Give its type, default, bounds and where in the game it would be used.",
        {
            "key": {"type": "string", "description": "snake_case, e.g. ad_interstitial_interval"},
            "type": {"type": "string", "enum": ["int", "float", "bool", "string", "json"]},
            "default": {"description": "The value the game uses today."},
            "min": {"type": "number"},
            "max": {"type": "number"},
            "allowed": {"type": "array"},
            "live": {"type": "boolean", "description": "May change during a session."},
            "description": {"type": "string"},
            "where_used": {"type": "string"},
            "why": WHY,
        },
        ["key", "type", "default", "where_used", "why"],
    ),
    _tool(
        "save_audience",
        "Save a new audience (it changes nothing for players by itself). Preview it first.",
        {
            "name": {"type": "string"},
            "description": {
                "type": "string",
                "description": "Required: what the audience is for and why it is shaped this way.",
            },
            "rules": RULES,
        },
        ["name", "description", "rules"],
    ),
    _tool(
        "draft_experiment",
        "Save a draft A/B test (nothing runs). Then propose it with propose_change kind "
        "experiment so a lead can start it. A player is in one test at a time: running tests "
        "share 100% of players, and a lead can split them when starting this one.",
        {
            "name": {"type": "string"},
            "hypothesis": WHY,
            "audience_id": {"type": "string"},
            "share_percent": {"type": "number"},
            "variants": VARIANTS,
            "goal": METRIC,
            "guardrails": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"metric": METRIC, "max_drop": {"type": "number"}},
                    "required": ["metric"],
                    "additionalProperties": False,
                },
            },
            "enrol": {"type": "string", "enum": ["new", "all"]},
            "include_buyers": {
                "type": "boolean",
                "description": "Let players who have bought something join. They stay out unless "
                "the person asked for them; say so in the proposal when you set it.",
            },
            "kind": {"type": "string", "enum": ["ab", "bandit"]},
            "min_days": {"type": "integer"},
            "max_days": {"type": "integer"},
            "use_learnings": {"type": "boolean"},
        },
        ["name", "hypothesis", "variants", "goal"],
    ),
    _tool(
        "propose_change",
        "Put a proposal in the team's inbox for a lead to approve: kind experiment (start a "
        "draft test, or queue it while others run: experiment_id), decision (ship a test's "
        "variant: experiment_id, variant, "
        "optional audience_id to ship to that audience only, or the control to keep things as "
        "they are), config (set a variable's value for everyone or one audience without a test: "
        "key, value, audience_id) or profile (the game's profile). Nothing changes until a lead "
        "approves; never say it was applied.",
        {
            "kind": {"type": "string", "enum": ["experiment", "decision", "config", "profile"]},
            "title": {"type": "string"},
            "reasoning": WHY,
            "evidence": EVIDENCE,
            "experiment_id": {"type": "string"},
            "variant": {"type": "string"},
            "audience_id": {"type": "string"},
            "key": {"type": "string"},
            "value": {},
            "profile": {"type": "object"},
        },
        ["kind", "title", "reasoning"],
    ),
    _tool(
        "record_learning",
        "Write down something learned (an observation, or why an idea should not be tried) so "
        "later planning uses it. Results of decided tests are recorded automatically.",
        {
            "summary": {"type": "string"},
            "variable": {"type": "string"},
            "change": {"type": "string"},
            "audience": {"type": "string"},
            "effects": {"type": "object", "description": "metric -> relative change, e.g. 0.05"},
            "evidence": {"type": "string", "enum": ["weak", "medium", "strong"]},
            "notes": {"type": "string"},
        },
        ["summary"],
    ),
]
EXPERIMENT_LABELS = {
    "get_config": "Reading the remote config",
    "get_config_health": "Checking config delivery",
    "get_config_stats": "Reading config fetch stats",
    "list_audiences": "Reading audiences",
    "preview_audience": "Sizing an audience",
    "list_experiments": "Reading the tests",
    "get_experiment_results": "Reading a test's results",
    "get_queue_plan": "Reading the test queue",
    "list_config_versions": "Reading the published versions",
    "get_config_audit": "Reading the change log",
    "plan_experiment": "Planning a test",
    "list_goals": "Reading the goals",
    "get_learnings": "Reading what was learned",
    "estimate_change": "Estimating a change",
    "get_inbox": "Reading the inbox",
    "get_story": "Reading the full story",
    "add_variable": "Adding a variable",
    "request_variable": "Requesting a variable",
    "save_audience": "Saving an audience",
    "draft_experiment": "Drafting a test",
    "propose_change": "Proposing a change",
    "record_learning": "Writing down a learning",
}
EXPERIMENT_WRITES = frozenset(
    (
        "add_variable",
        "request_variable",
        "save_audience",
        "draft_experiment",
        "propose_change",
        "record_learning",
    )
)
EXPERIMENT_READ_ONLY = tuple(
    tool["name"] for tool in EXPERIMENT_TOOLS if tool["name"] not in EXPERIMENT_WRITES
)


def _model(model, data):
    try:
        return model(**data)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ToolError(f"{where}: {first['msg']}".strip(": ")) from None


class ExperimentTools:
    """Handlers of EXPERIMENT_TOOLS; NutBot supplies storage and accounts."""

    def _ai_mode(self, game_id, *, write=False, run=None):
        if not features.enabled(self.storage, game_id, fresh=True):
            raise ToolError("Remote Config is turned off for this game.")
        if getattr(getattr(run, "principal", None), "source", "") == "mcp":
            # An outside agent's key is its own permission (set per key under Agent access), so
            # the game's NutBot/planner setting doesn't apply to it.
            return "propose"
        mode = remote_config.settings(self.storage, game_id)["ai_mode"]
        if mode == "off":
            raise ToolError(
                "NutBot's access to Remote Config and tests is off for this game. An admin can "
                "turn it on in Tests → AI."
            )
        if write and mode != "propose":
            raise ToolError("Set this game’s AI to Propose before saving drafts or proposals.")
        return mode

    def _sees(self, run):
        principal = run.principal
        if getattr(principal, "source", "") == "mcp":
            return lambda game_id: str(game_id) in principal.games
        if principal.email == experiment_ai.AGENT_PRINCIPAL:
            workspace = run.workspace_id
            return lambda game_id: self.accounts.workspace_of_game(str(game_id)) == workspace
        return lambda game_id: self.accounts.can_see_game(principal, str(game_id))

    def tool_get_config(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return remote_config.overview(self.storage, game_id)

    def tool_get_config_health(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return remote_config.health(self.storage, game_id, int(args.get("days") or 7))

    def tool_get_config_stats(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return remote_config_stats.read(self.storage, game_id, int(args.get("days") or 7))

    def tool_list_audiences(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        protected = audiences.protected_summary(self.storage, game_id)
        return {
            "audiences": audiences.list_audiences(self.storage, game_id),
            "protected": protected,
        }

    def tool_preview_audience(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        from .experiment_models import AudienceRules

        return audiences.preview(
            self.storage, game_id, _model(AudienceRules, args.get("rules") or {})
        )

    def tool_list_experiments(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiments.list_experiments(self.storage, game_id)

    def tool_get_queue_plan(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiment_queue.plan(self.storage, game_id)

    def tool_list_config_versions(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return remote_config.versions(self.storage, game_id)

    def tool_get_config_audit(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return remote_config.audit_log(self.storage, game_id, target=args.get("target") or None)

    def tool_get_experiment_results(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiments.read(self.storage, game_id, str(args.get("experiment_id") or ""))

    def tool_plan_experiment(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        query = _model(PlanQuery, {key: value for key, value in args.items() if key != "game_id"})
        return experiments.plan(self.storage, game_id, query)

    def tool_list_goals(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiment_ai.goals(self.storage, game_id, progress=True)

    def tool_get_learnings(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiment_ai.learnings(
            self.storage,
            game_id,
            self._sees(run),
            variable=args.get("variable"),
            search=args.get("search"),
            min_similarity=float(args.get("min_similarity", 0.3)),
            limit=40,
        )

    def tool_estimate_change(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiment_ai.estimate(
            self.storage,
            game_id,
            self._sees(run),
            variable=str(args.get("variable") or ""),
            metric=str(args.get("metric") or ""),
            change=str(args.get("change") or ""),
            audience_id=args.get("audience_id"),
        )

    def tool_get_inbox(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return experiment_ai.inbox(
            self.storage, game_id, include_decided=bool(args.get("include_decided"))
        )

    def tool_get_story(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        return agent_story.story(
            self.storage, game_id, str(args.get("kind") or ""), args.get("item")
        )

    def tool_add_variable(self, run, game_id, args):
        self._ai_mode(game_id, write=True, run=run)
        why = str(args.get("why") or "").strip()
        if not why:
            raise ToolError("why: say why the game needs this variable")
        spec = _model(VariableSpec, {k: v for k, v in args.items() if k not in ("game_id", "why")})
        return remote_config.add_variable(
            self.storage, game_id, spec, run.principal.email, via="ai", reason=why
        )

    def tool_request_variable(self, run, game_id, args):
        self._ai_mode(game_id, run=run)
        body = _model(VariableRequestIn, {k: v for k, v in args.items() if k != "game_id"})
        return remote_config.request_variable(
            self.storage, game_id, body, run.principal.email, via="ai"
        )

    def tool_save_audience(self, run, game_id, args):
        self._ai_mode(game_id, write=True, run=run)
        body = _model(
            AudienceIn,
            {
                "name": args.get("name"),
                "description": args.get("description") or "",
                "rules": args.get("rules") or {},
            },
        )
        return audiences.save(
            self.storage, game_id, body, run.principal.email, manages=False, via="ai"
        )

    def tool_draft_experiment(self, run, game_id, args):
        self._ai_mode(game_id, write=True, run=run)
        body = _model(ExperimentIn, {k: v for k, v in args.items() if k != "game_id"})
        return experiments.save(self.storage, game_id, body, run.principal.email, via="ai")

    def tool_propose_change(self, run, game_id, args):
        self._ai_mode(game_id, write=True, run=run)
        kind = args.get("kind")
        if kind == "profile":
            payload = dict(args.get("profile") or {})
        elif kind == "config":
            payload = {
                "key": args.get("key"),
                "value": args.get("value"),
                "audience_id": args.get("audience_id"),
            }
        else:
            payload = {
                key: args.get(key)
                for key in ("experiment_id", "variant", "audience_id")
                if args.get(key) is not None
            }
        return experiment_ai.propose(
            self.storage,
            game_id,
            kind,
            str(args.get("title") or "")[:200] or "Proposal",
            payload,
            str(args.get("reasoning") or ""),
            [str(line)[:300] for line in (args.get("evidence") or [])][:20],
            run.principal.email,
            via="ai",
        )

    def tool_record_learning(self, run, game_id, args):
        self._ai_mode(game_id, write=True, run=run)
        body = _model(LearningIn, {k: v for k, v in args.items() if k != "game_id"})
        return experiment_ai.add_learning(
            self.storage, game_id, body, run.principal.email, via="ai"
        )
