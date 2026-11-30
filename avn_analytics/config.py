import os
from dataclasses import dataclass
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
    read_cache_seconds: int = 60  # how long a slow dashboard answer is reused; 0 turns it off
    # The longest a dashboard or external MCP read may run. Disconnects also stop reads; 0 means
    # no time limit. The website itself gives up after 60 s, so this is only a ceiling.
    read_deadline_seconds: int = 120
    # Processes a big Levels scan is spread over (see parallel_levels.py); 1 = no pool.
    scan_processes: int = 1
    # SQLite memory per connection (MiB): the page cache, at most this much for the game file and
    # as much again for temporary tables (they spill to SQLITE_TMPDIR beyond it); and how much of
    # a game's file is read memory-mapped, sharing the OS file cache instead of copying pages.
    sqlite_cache_mb: int = 32
    sqlite_mmap_mb: int = 256
    # Overview, the filter menus and Events read per-hour activity totals (activity.py) instead
    # of every event, when the answer is the same; false reads the events as before.
    activity_rollup: bool = True
    # Where dashboards read events (see analytics.py): legacy = the raw events' JSON; facts = the
    # analytics facts of games whose facts are complete (others stay on legacy); prepared = also
    # answers the analytics worker prepared in advance, when they are fresh.
    analytics_read_mode: str = "facts"
    # The analytics worker (materialize.py). Whether a new installation starts it (afterwards the
    # admin's Start/Stop on the website wins), how many events it copies per transaction, how
    # often it brings prepared answers up to date, and how old (in seconds of new events) a
    # prepared answer may be and still be served.
    analytics_worker_default_enabled: bool = True
    analytics_batch_rows: int = 5000
    analytics_refresh_seconds: int = 10
    # How long the worker may spend on one piece of a prepared answer (and hold its read snapshot).
    analytics_prepare_seconds: int = 30
    # Memory the worker may use to combine a prepared Levels answer; 0 = the built-in 64 MiB.
    analytics_summary_memory_bytes: int = 0
    analytics_freshness_seconds: int = 60
    analytics_active_views: int = 12
    analytics_storage_bytes: int = 1_073_741_824
    public_ingest_url: str = ""
    # Campaign cost (costs.py): the endpoint asked for what each campaign spent per day. Empty
    # leaves cost, cost per install and return out of the Acquisition page.
    cost_api_url: str = ""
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

    def __post_init__(self):
        if self.max_body_bytes < 1 or self.requests_per_minute < 1 or self.max_export_bytes < 1:
            raise ValueError("Invalid storage or request limits")
        if not 0 <= self.read_cache_seconds <= 3600:
            raise ValueError("AVN_READ_CACHE_SECONDS must be between 0 and 3600")
        if not 1 <= self.scan_processes <= 64:
            raise ValueError("AVN_SCAN_PROCESSES must be between 1 and 64")
        if not 2 <= self.sqlite_cache_mb <= 4096 or not 0 <= self.sqlite_mmap_mb <= 65536:
            raise ValueError("AVN_SQLITE_CACHE_MB must be 2-4096 and AVN_SQLITE_MMAP_MB 0-65536")
        if not 0 <= self.read_deadline_seconds <= 3600:
            raise ValueError("AVN_READ_DEADLINE_SECONDS must be between 0 and 3600")
        if self.analytics_read_mode not in ("legacy", "facts", "prepared"):
            raise ValueError("AVN_ANALYTICS_READ_MODE must be legacy, facts or prepared")
        for name, low, high in (
            ("analytics_batch_rows", 100, 100_000),
            ("analytics_active_views", 1, 100),
            ("analytics_storage_bytes", 1_048_576, 10_737_418_240),
            ("analytics_refresh_seconds", 1, 3600),
            ("analytics_prepare_seconds", 5, 3600),
            ("analytics_freshness_seconds", 5, 86_400),
        ):
            if not low <= getattr(self, name) <= high:
                raise ValueError(f"AVN_{name.upper()} must be between {low} and {high}")
        if self.analytics_summary_memory_bytes and not (
            16 * 1024**2 <= self.analytics_summary_memory_bytes <= 2 * 1024**3
        ):
            raise ValueError("AVN_ANALYTICS_SUMMARY_MEMORY_BYTES must be 0 or 16 MiB to 2 GiB")
        if not 1 <= self.mcp_calls_per_minute <= 6000:
            raise ValueError("AVN_MCP_CALLS_PER_MINUTE must be between 1 and 6000")
        if self.mcp_concurrent_queries < 1:
            raise ValueError("AVN_MCP_CONCURRENT_QUERIES must be at least 1")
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
            read_cache_seconds=int(os.environ.get("AVN_READ_CACHE_SECONDS", "60")),
            read_deadline_seconds=int(os.environ.get("AVN_READ_DEADLINE_SECONDS", "120")),
            scan_processes=int(_text("AVN_SCAN_PROCESSES", "1")),
            sqlite_cache_mb=int(_text("AVN_SQLITE_CACHE_MB", "32")),
            sqlite_mmap_mb=int(_text("AVN_SQLITE_MMAP_MB", "256")),
            activity_rollup=_flag("AVN_ACTIVITY_ROLLUP", True),
            analytics_read_mode=_text("AVN_ANALYTICS_READ_MODE", "facts").lower(),
            analytics_worker_default_enabled=_flag("AVN_ANALYTICS_WORKER_DEFAULT_ENABLED", True),
            analytics_batch_rows=int(_text("AVN_ANALYTICS_BATCH_ROWS", "5000")),
            analytics_refresh_seconds=int(_text("AVN_ANALYTICS_REFRESH_SECONDS", "10")),
            analytics_prepare_seconds=int(_text("AVN_ANALYTICS_PREPARE_SECONDS", "30")),
            analytics_summary_memory_bytes=int(_text("AVN_ANALYTICS_SUMMARY_MEMORY_BYTES", "0")),
            analytics_freshness_seconds=int(_text("AVN_ANALYTICS_FRESHNESS_SECONDS", "60")),
            analytics_active_views=int(_text("AVN_ANALYTICS_ACTIVE_VIEWS", "12")),
            analytics_storage_bytes=int(_text("AVN_ANALYTICS_STORAGE_BYTES", "1073741824")),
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
        )
