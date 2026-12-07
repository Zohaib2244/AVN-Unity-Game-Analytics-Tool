import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _warn_prepared_mode():
    logging.getLogger(__name__).warning(
        "AVN_ANALYTICS_READ_MODE=prepared was retired. Using facts. "
        "Set AVN_ANALYTICS_READ_MODE=facts in .env before deploying this release."
    )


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
    # Time limit for a dashboard read or an MCP/NutBot tool call (0 means no time limit).
    # Dashboard and external MCP reads stop on disconnect. NutBot tools stop with the answer.
    read_deadline_seconds: int = 120
    # The most days a NutBot / MCP question that needs ordered raw facts across many players (a
    # funnel, journeys, behaviour, free-form player conditions) reads; a longer range is cut to
    # its last this many days and the answer says so (see bounded.py).
    freeform_max_days: int = 90
    # Days of detailed usage rows (who read what, how fast); older days keep only totals.
    usage_days: int = 45
    raw_retention_days: int = 0
    archive_dir: str = ""
    # Keeping the write-ahead log small (walguard.py): the worker checkpoints each database
    # every this many seconds, or sooner when its -wal file is over this many MiB, and rests this
    # many milliseconds after each piece of work so readers can drain. A connection that stays
    # open longer than long_read_seconds is logged once (0 turns that off).
    wal_checkpoint_seconds: int = 300
    wal_checkpoint_mb: int = 256
    worker_rest_ms: int = 100
    worker_snapshot_seconds: int = 30  # per worker snapshot, independent of the prepare-turn budget
    long_read_seconds: int = 60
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
    level_rollup: bool = True
    event_stats_rollup: bool = True  # use the kept all-time event and parameter totals
    event_day_rollup: bool = True  # answer event-name range reads from the kept player-day rows
    # Retention, churn risk, Acquisition, Who stays, install-source segments and the Players chips
    # read kept per-player and per-player-day rows (player_lifetime.py) instead of every event.
    player_rollup: bool = True
    # Read verified facts when available. Legacy reads the original JSON events.
    analytics_read_mode: str = "facts"
    analytics_worker_default_enabled: bool = True
    analytics_batch_rows: int = 5000
    warn_wal_mb: int = 1024
    warn_disk_percent: int = 15
    warn_lag_minutes: int = 30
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

    events_store: str = "sqlite"
    reads: str = "sqlite"  # where dashboard/tool reads go: sqlite | clickhouse (per ported page)
    records_store: str = "sqlite"
    clickhouse_url: str = ""
    clickhouse_user: str = "avn_app"
    clickhouse_password: str = field(default="", repr=False)
    clickhouse_read_user: str = "avn_read"
    clickhouse_read_password: str = field(default="", repr=False)
    clickhouse_database: str = "avn_analytics"
    query_seconds: int = 120
    query_memory: int = 1_073_741_824

    def __post_init__(self):
        if self.events_store not in ("sqlite", "both", "clickhouse"):
            raise ValueError("AVN_EVENTS_STORE must be sqlite, both or clickhouse")
        if self.reads not in ("sqlite", "clickhouse"):
            raise ValueError("AVN_READS must be sqlite or clickhouse")
        if self.records_store not in ("sqlite", "clickhouse"):
            raise ValueError("AVN_RECORDS_STORE must be sqlite or clickhouse")
        if self.records_store == "clickhouse" and not self.clickhouse_url:
            raise ValueError("Set AVN_CLICKHOUSE_URL when AVN_RECORDS_STORE=clickhouse")
        if self.query_seconds < 1 or self.query_memory < 1:
            raise ValueError("AVN_QUERY_SECONDS and AVN_QUERY_MEMORY must be positive")

        if self.max_body_bytes < 1 or self.requests_per_minute < 1 or self.max_export_bytes < 1:
            raise ValueError("Invalid storage or request limits")
        if not 0 <= self.read_cache_seconds <= 3600:
            raise ValueError("AVN_READ_CACHE_SECONDS must be between 0 and 3600")
        if not 1 <= self.usage_days <= 3650:
            raise ValueError("AVN_USAGE_DAYS must be between 1 and 3650")
        if not 0 <= self.raw_retention_days <= 36500:
            raise ValueError("AVN_RAW_RETENTION_DAYS must be between 0 and 36500")
        if not 1 <= self.scan_processes <= 64:
            raise ValueError("AVN_SCAN_PROCESSES must be between 1 and 64")
        if not 2 <= self.sqlite_cache_mb <= 4096 or not 0 <= self.sqlite_mmap_mb <= 65536:
            raise ValueError("AVN_SQLITE_CACHE_MB must be 2-4096 and AVN_SQLITE_MMAP_MB 0-65536")
        if not 0 <= self.read_deadline_seconds <= 3600:
            raise ValueError("AVN_READ_DEADLINE_SECONDS must be between 0 and 3600")
        if not 1 <= self.freeform_max_days <= 366:
            raise ValueError("AVN_FREEFORM_MAX_DAYS must be between 1 and 366")
        if not (
            1 <= self.wal_checkpoint_seconds <= 86_400 and 1 <= self.wal_checkpoint_mb <= 65_536
        ):
            raise ValueError(
                "AVN_WAL_CHECKPOINT_SECONDS must be 1-86400 and AVN_WAL_CHECKPOINT_MB 1-65536"
            )
        if not 0 <= self.worker_rest_ms <= 5000 or not 0 <= self.long_read_seconds <= 86_400:
            raise ValueError("AVN_WORKER_REST_MS must be 0-5000 and AVN_LONG_READ_SECONDS 0-86400")
        if self.analytics_read_mode == "prepared":
            _warn_prepared_mode()
            object.__setattr__(self, "analytics_read_mode", "facts")
        if self.analytics_read_mode not in ("legacy", "facts"):
            raise ValueError("AVN_ANALYTICS_READ_MODE must be legacy or facts")
        if self.warn_wal_mb < 0 or self.warn_lag_minutes < 0:
            raise ValueError("AVN_WARN_WAL_MB and AVN_WARN_LAG_MINUTES must be nonnegative")
        if not 0 <= self.warn_disk_percent <= 100:
            raise ValueError("AVN_WARN_DISK_PERCENT must be between 0 and 100")
        for name, low, high in (
            ("worker_snapshot_seconds", 1, 3600),
            ("analytics_batch_rows", 100, 100_000),
        ):
            if not low <= getattr(self, name) <= high:
                raise ValueError(f"AVN_{name.upper()} must be between {low} and {high}")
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
            freeform_max_days=int(_text("AVN_FREEFORM_MAX_DAYS", "90")),
            usage_days=int(_text("AVN_USAGE_DAYS", "45")),
            raw_retention_days=int(_text("AVN_RAW_RETENTION_DAYS", "0")),
            archive_dir=_text("AVN_ARCHIVE_DIR"),
            wal_checkpoint_seconds=int(_text("AVN_WAL_CHECKPOINT_SECONDS", "300")),
            wal_checkpoint_mb=int(_text("AVN_WAL_CHECKPOINT_MB", "256")),
            worker_rest_ms=int(_text("AVN_WORKER_REST_MS", "100")),
            worker_snapshot_seconds=int(_text("AVN_WORKER_SNAPSHOT_SECONDS", "30")),
            long_read_seconds=int(_text("AVN_LONG_READ_SECONDS", "60")),
            scan_processes=int(_text("AVN_SCAN_PROCESSES", "1")),
            sqlite_cache_mb=int(_text("AVN_SQLITE_CACHE_MB", "32")),
            sqlite_mmap_mb=int(_text("AVN_SQLITE_MMAP_MB", "256")),
            activity_rollup=_flag("AVN_ACTIVITY_ROLLUP", True),
            level_rollup=_flag("AVN_LEVEL_ROLLUP", True),
            event_stats_rollup=_flag("AVN_EVENT_STATS_ROLLUP", True),
            event_day_rollup=_flag("AVN_EVENT_DAY_ROLLUP", True),
            player_rollup=_flag("AVN_PLAYER_ROLLUP", True),
            analytics_read_mode=_text("AVN_ANALYTICS_READ_MODE", "facts").lower(),
            analytics_worker_default_enabled=_flag("AVN_ANALYTICS_WORKER_DEFAULT_ENABLED", True),
            analytics_batch_rows=int(_text("AVN_ANALYTICS_BATCH_ROWS", "5000")),
            warn_wal_mb=int(_text("AVN_WARN_WAL_MB", "1024")),
            warn_disk_percent=int(_text("AVN_WARN_DISK_PERCENT", "15")),
            warn_lag_minutes=int(_text("AVN_WARN_LAG_MINUTES", "30")),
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
            events_store=_text("AVN_EVENTS_STORE", "sqlite").lower(),
            reads=_text("AVN_READS", "sqlite").lower(),
            records_store=_text("AVN_RECORDS_STORE", "sqlite").lower(),
            clickhouse_url=_text("AVN_CLICKHOUSE_URL"),
            clickhouse_user=_text("AVN_CLICKHOUSE_USER", "avn_app"),
            clickhouse_password=os.environ.get("AVN_CLICKHOUSE_PASSWORD", ""),
            clickhouse_read_user=_text("AVN_CLICKHOUSE_READ_USER", "avn_read"),
            clickhouse_read_password=os.environ.get("AVN_CLICKHOUSE_READ_PASSWORD", ""),
            clickhouse_database=_text("AVN_CLICKHOUSE_DATABASE", "avn_analytics"),
            query_seconds=int(_text("AVN_QUERY_SECONDS", "120")),
            query_memory=int(_text("AVN_QUERY_MEMORY", "1073741824")),
        )
