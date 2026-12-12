import os
from dataclasses import dataclass, field
from pathlib import Path


def _text(name, default=""):
    return os.environ.get(name, "").strip() or default


def _flag(name, default):
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    admin_token: str = ""
    max_body_bytes: int = 1_048_576
    requests_per_minute: int = 120
    max_export_bytes: int = 268_435_456
    # Days of detailed usage rows (who read what, how fast); older days keep only totals.
    usage_days: int = 45
    warn_disk_percent: int = 15
    read_cache_seconds: int = 60
    read_cache_bytes: int = 33_554_432
    # How long the website's Levels views reuse the plan that groups a long game's rarely
    # reached levels (level_tail.PlanCache). 0 keeps none.
    level_plan_seconds: int = 1800
    public_ingest_url: str = ""
    # Campaign cost (costs.py): the endpoint asked for what each campaign spent per day. Empty
    # leaves cost, cost per install and return out of the Acquisition page.
    cost_api_url: str = ""
    # Remote Config for every game (otherwise it is switched on per game on the Experimental
    # features page).
    remote_config: bool = False
    # Team access. Enabled when both the Cloudflare Access team domain and the application's
    # audience tag are set; otherwise every request is an admin (the original single-user mode).
    access_team_domain: str = ""  # e.g. example.cloudflareaccess.com
    access_audience: str = ""  # the Access application's "Application Audience (AUD) Tag"
    admin_email: str = ""  # always an admin; can't be removed or demoted from the website
    lan_admin: bool = True  # requests from the private network (no Cloudflare) count as admin
    # NutBot: an assistant that drives the dashboard through a local AI agent (claude, codex,
    # opencode) over the Agent Client Protocol. Which people may use it is set per workspace.
    mcp_enabled: bool = True  # the read-only MCP server for outside agents (see mcp_server.py)
    mcp_public_url: str = ""  # where /mcp is reachable from outside, shown with each key
    mcp_calls_per_minute: int = 60  # per key
    mcp_concurrent_queries: int = 1  # across all keys; metadata does not need a slot
    nutbot_enabled: bool = True
    nutbot_internal_url: str = "http://127.0.0.1:8000"  # how the agent reaches this app
    nutbot_daily_limit: int = 100  # messages per person per day
    nutbot_run_seconds: int = 300  # longest a single answer may take
    nutbot_default_harness: str = "claude"
    nutbot_keep_days: int = 0  # chats older than this are removed; 0 keeps them
    # Skip the "is it signed in?" check (sign-ins kept elsewhere, e.g. the macOS keychain in dev).
    nutbot_trust_logins: bool = False
    # Where the agents keep their sign-ins and transcripts (HOME for the adapters); empty = in data.
    nutbot_home_dir: str = ""
    nutbot_limit_warn: int = 80  # warn when an agent's allowance window is this % used
    nutbot_hide_models: tuple[str, ...] = ()  # lowercase shell-style patterns never offered
    # The ACP adapters (path or glob; empty = look on PATH) and, for Claude and Codex, the CLI
    # the adapter should run (empty = the one the adapter bundles or finds).
    nutbot_claude_acp: str = ""
    nutbot_claude_bin: str = ""
    nutbot_claude_model: str = "sonnet"
    nutbot_claude_cheap_model: str = "haiku"
    nutbot_codex_acp: str = ""
    nutbot_codex_bin: str = ""
    nutbot_codex_model: str = ""  # empty = the agent's default
    nutbot_codex_cheap_model: str = ""
    nutbot_opencode_bin: str = ""  # opencode itself is the adapter (`opencode acp`)
    nutbot_opencode_model: str = ""  # e.g. anthropic/claude-sonnet-5-5
    nutbot_opencode_cheap_model: str = ""

    # Connect to AVN Analytics (connect.py, docs/connect.md): the editor plugin asks for a game's
    # keys with the one provisioning token. New games land in `connect_workspace` (a name or ID;
    # empty = the first workspace) and wait for approval. A push to `connect_ntfy_url` (a full
    # ntfy topic URL) announces each request; its Approve/Deny buttons call the public ingest
    # URL. Both off when unset. The admin website's address is for the push's "Open" button.
    connect_workspace: str = ""
    connect_ntfy_url: str = ""
    connect_ntfy_token_file: str = ""
    connect_admin_url: str = ""
    connect_rate_per_minute: int = 30  # per token
    connect_ip_rate_per_minute: int = 20  # per address, wrong tokens only
    connect_max_pending: int = 20  # open requests; beyond it a new game is refused (429)
    connect_action_days: int = 7  # how long a push's Approve/Deny link works

    clickhouse_url: str = ""
    clickhouse_user: str = "avn_app"
    clickhouse_password: str = field(default="", repr=False)
    clickhouse_read_user: str = "avn_read"
    clickhouse_read_password: str = field(default="", repr=False)
    clickhouse_database: str = "avn_analytics"
    query_seconds: int = 120
    query_memory: int = 1_073_741_824

    def __post_init__(self):
        if self.query_seconds < 1 or self.query_memory < 1:
            raise ValueError("AVN_QUERY_SECONDS and AVN_QUERY_MEMORY must be positive")
        if self.max_body_bytes < 1 or self.requests_per_minute < 1 or self.max_export_bytes < 1:
            raise ValueError("Invalid storage or request limits")
        if not 1 <= self.usage_days <= 3650:
            raise ValueError("AVN_USAGE_DAYS must be between 1 and 3650")
        if not 0 <= self.warn_disk_percent <= 100:
            raise ValueError("AVN_WARN_DISK_PERCENT must be between 0 and 100")
        if not 0 <= self.read_cache_seconds <= 3600:
            raise ValueError("AVN_READ_CACHE_SECONDS must be between 0 and 3600")
        if self.read_cache_bytes < 1:
            raise ValueError("AVN_READ_CACHE_BYTES must be positive")
        if not 0 <= self.level_plan_seconds <= 86400:
            raise ValueError("AVN_LEVEL_PLAN_SECONDS must be between 0 and 86400")
        if not 1 <= self.mcp_calls_per_minute <= 6000:
            raise ValueError("AVN_MCP_CALLS_PER_MINUTE must be between 1 and 6000")
        if self.mcp_concurrent_queries < 1:
            raise ValueError("AVN_MCP_CONCURRENT_QUERIES must be at least 1")
        if self.connect_rate_per_minute < 1 or self.connect_ip_rate_per_minute < 1:
            raise ValueError("AVN_CONNECT_RATE_PER_MINUTE and AVN_CONNECT_IP_RATE_PER_MINUTE: 1+")
        if self.connect_max_pending < 1:
            raise ValueError("AVN_CONNECT_MAX_PENDING must be at least 1")
        if not 1 <= self.connect_action_days <= 30:
            raise ValueError("AVN_CONNECT_ACTION_DAYS must be between 1 and 30")
        if self.nutbot_keep_days < 0 or not 1 <= self.nutbot_limit_warn <= 100:
            raise ValueError("AVN_NUTBOT_KEEP_DAYS must be 0 or more; AVN_NUTBOT_LIMIT_WARN 1-100")

    @property
    def nutbot_home(self):
        if self.nutbot_home_dir:
            return Path(self.nutbot_home_dir).expanduser().resolve()
        return self.data_dir / "nutbot" / "home"

    @property
    def nutbot_dir(self):
        """Working files of the agents (their work directories and temporary files)."""
        return self.data_dir / "nutbot"

    @property
    def access_enabled(self):
        return bool(self.access_team_domain and self.access_audience)

    @classmethod
    def from_env(cls):
        return cls(
            data_dir=Path(os.environ.get("AVN_DATA_DIR", "./data")).resolve(),
            admin_token=os.environ.get("AVN_ADMIN_TOKEN", ""),
            max_body_bytes=int(os.environ.get("AVN_MAX_BODY_BYTES", "1048576")),
            requests_per_minute=int(os.environ.get("AVN_REQUESTS_PER_MINUTE", "120")),
            max_export_bytes=int(os.environ.get("AVN_MAX_EXPORT_BYTES", "268435456")),
            usage_days=int(_text("AVN_USAGE_DAYS", "45")),
            warn_disk_percent=int(_text("AVN_WARN_DISK_PERCENT", "15")),
            read_cache_seconds=int(_text("AVN_READ_CACHE_SECONDS", "60")),
            read_cache_bytes=int(_text("AVN_READ_CACHE_BYTES", "33554432")),
            level_plan_seconds=int(_text("AVN_LEVEL_PLAN_SECONDS", "1800")),
            public_ingest_url=os.environ.get("AVN_PUBLIC_INGEST_URL", "").rstrip("/"),
            access_team_domain=os.environ.get("AVN_ACCESS_TEAM_DOMAIN", "")
            .strip()
            .removeprefix("https://")
            .rstrip("/"),
            access_audience=os.environ.get("AVN_ACCESS_AUDIENCE", "").strip(),
            admin_email=os.environ.get("AVN_ADMIN_EMAIL", "").strip().lower(),
            lan_admin=os.environ.get("AVN_LAN_ADMIN", "true").strip().lower()
            not in ("0", "false", "no", "off"),
            cost_api_url=os.environ.get("AVN_COST_API_URL", "").strip(),
            remote_config=_flag("AVN_REMOTE_CONFIG", False),
            mcp_enabled=_flag("AVN_MCP", True),
            mcp_public_url=os.environ.get("AVN_PUBLIC_MCP_URL", "").strip().rstrip("/"),
            mcp_calls_per_minute=int(_text("AVN_MCP_CALLS_PER_MINUTE", "60")),
            mcp_concurrent_queries=int(_text("AVN_MCP_CONCURRENT_QUERIES", "1")),
            nutbot_enabled=_flag("AVN_NUTBOT", True),
            nutbot_internal_url=os.environ.get("AVN_NUTBOT_INTERNAL_URL", "http://127.0.0.1:8000")
            .strip()
            .rstrip("/"),
            nutbot_daily_limit=int(os.environ.get("AVN_NUTBOT_DAILY_LIMIT", "100")),
            nutbot_run_seconds=int(os.environ.get("AVN_NUTBOT_RUN_SECONDS", "300")),
            nutbot_default_harness=os.environ.get("AVN_NUTBOT_DEFAULT_HARNESS", "claude").strip(),
            nutbot_keep_days=int(_text("AVN_NUTBOT_KEEP_DAYS", "0")),
            nutbot_trust_logins=_flag("AVN_NUTBOT_TRUST_LOGINS", False),
            nutbot_home_dir=_text("AVN_NUTBOT_HOME"),
            nutbot_limit_warn=int(_text("AVN_NUTBOT_LIMIT_WARN", "80")),
            nutbot_hide_models=tuple(
                item.strip().lower()
                for item in _text("AVN_NUTBOT_HIDE_MODELS").split(",")
                if item.strip()
            ),
            nutbot_claude_acp=_text("AVN_NUTBOT_CLAUDE_ACP"),
            nutbot_claude_bin=_text("AVN_NUTBOT_CLAUDE_BIN"),
            nutbot_claude_model=_text("AVN_NUTBOT_CLAUDE_MODEL", "sonnet"),
            nutbot_claude_cheap_model=_text("AVN_NUTBOT_CLAUDE_CHEAP_MODEL", "haiku"),
            nutbot_codex_acp=_text("AVN_NUTBOT_CODEX_ACP"),
            nutbot_codex_bin=_text("AVN_NUTBOT_CODEX_BIN"),
            nutbot_codex_model=_text("AVN_NUTBOT_CODEX_MODEL"),
            nutbot_codex_cheap_model=_text("AVN_NUTBOT_CODEX_CHEAP_MODEL"),
            nutbot_opencode_bin=_text("AVN_NUTBOT_OPENCODE_BIN"),
            nutbot_opencode_model=_text("AVN_NUTBOT_OPENCODE_MODEL"),
            nutbot_opencode_cheap_model=_text("AVN_NUTBOT_OPENCODE_CHEAP_MODEL"),
            connect_workspace=_text("AVN_CONNECT_WORKSPACE"),
            connect_ntfy_url=_text("AVN_CONNECT_NTFY_URL"),
            connect_ntfy_token_file=_text("AVN_CONNECT_NTFY_TOKEN_FILE"),
            connect_admin_url=_text("AVN_CONNECT_ADMIN_URL").rstrip("/"),
            connect_rate_per_minute=int(_text("AVN_CONNECT_RATE_PER_MINUTE", "30")),
            connect_ip_rate_per_minute=int(_text("AVN_CONNECT_IP_RATE_PER_MINUTE", "20")),
            connect_max_pending=int(_text("AVN_CONNECT_MAX_PENDING", "20")),
            connect_action_days=int(_text("AVN_CONNECT_ACTION_DAYS", "7")),
            clickhouse_url=_text("AVN_CLICKHOUSE_URL"),
            clickhouse_user=_text("AVN_CLICKHOUSE_USER", "avn_app"),
            clickhouse_password=os.environ.get("AVN_CLICKHOUSE_PASSWORD", ""),
            clickhouse_read_user=_text("AVN_CLICKHOUSE_READ_USER", "avn_read"),
            clickhouse_read_password=os.environ.get("AVN_CLICKHOUSE_READ_PASSWORD", ""),
            clickhouse_database=_text("AVN_CLICKHOUSE_DATABASE", "avn_analytics"),
            query_seconds=int(_text("AVN_QUERY_SECONDS", "120")),
            query_memory=int(_text("AVN_QUERY_MEMORY", "1073741824")),
        )
