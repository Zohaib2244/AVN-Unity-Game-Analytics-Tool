import hashlib
import json
import secrets
import sqlite3
import struct
import time
from collections import defaultdict
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from . import (
    analytics,
    avn_events_standard,
    db_health,
    event_stats,
    insights,
    longreads,
    materialize,
    readbudget,
    retention,
    summaries,
)
from .ch import per_game_records
from .ch.game_records import GameRecords
from .ch.records import Records
from .config import Settings
from .models import Batch, EventDefinition, GameCreate, GameUpdate, timestamp
from .readcache import ReadCache
from .usage import UsageLog

# Normalizes a stored environment string (production, Editor, DEVELOPMENT...) to lower case.
ENVIRONMENT_VALUE = "lower(substr(trim({column}), 1, 64))"


MAX_ICON_BYTES = 512 * 1024
# Envelope fields kept as columns of `events` and not repeated in its JSON `payload` (events
# stored before November 2026 still repeat them; full_event() reads both).
ENVELOPE_COLUMNS = ("event_id", "name", "client_ts", "server_ts")
WAL_SIZE_LIMIT = 64 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def full_event(row):
    """The whole stored event (the envelope as the SDK and server made it) from an `events` row.

    `row` has the event_id, name, client_ts, server_ts and payload columns. Older rows carry those
    four inside the JSON as well; newer ones only as columns, and they are put back here in the
    envelope's usual order (event_id, name, params, client_ts, ..., server_ts, country)."""
    event = json.loads(row["payload"])
    if "event_id" in event:
        return event
    whole = {"event_id": row["event_id"], "name": row["name"]}
    for key, value in event.items():
        if key == "country" and "server_ts" not in whole:
            whole["server_ts"] = row["server_ts"]
        whole[key] = value
        if key == "params":
            whole["client_ts"] = row["client_ts"]
    whole.setdefault("client_ts", row["client_ts"])
    whole.setdefault("server_ts", row["server_ts"])
    return whole


def received_event(event, server_ts, country, delivery):
    """Build the stored envelope once for both event stores."""
    envelope = event.model_dump(mode="json")
    envelope["client_ts"] = timestamp(event.client_ts)
    envelope["server_ts"] = server_ts
    envelope["country"] = country
    if delivery:
        envelope["delivery"] = delivery
    return envelope


class Storage:
    def __init__(self, settings: Settings, *, clickhouse=None):
        self.settings = settings
        self.root = settings.data_dir
        self.clickhouse = clickhouse
        self.records = None
        self.game_records = None
        if clickhouse is not None:
            self.bind_records(clickhouse)
        # Slow dashboard reads, and the larger scans behind the level pages (see readcache.py).
        self.reads = ReadCache(settings.read_cache_seconds, 300)
        self.usage = UsageLog(self)  # who read what (usage.py)
        self._levels_mapped = set()  # games whose standard level mappings were already looked at
        self.scans = ReadCache(settings.read_cache_seconds, 12)

    def bind_records(self, clickhouse):
        self.clickhouse = clickhouse
        if self.settings.records_store == "clickhouse":
            self.records = Records(clickhouse)
            self.game_records = GameRecords(self, self.records)

    @contextmanager
    def connect(self, path, *, timeout=5, record_views=True, foreign_keys=True):
        connection = sqlite3.connect(path, timeout=timeout)
        connection.row_factory = sqlite3.Row
        connection.create_function("avn_unpack_session", 1, retention.unpack, deterministic=True)
        budget = readbudget.watch(connection)
        watched = longreads.opened(path, self.settings.long_read_seconds)
        try:
            if foreign_keys:
                connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            # After a checkpoint, shrink the write-ahead log back to this size instead of keeping
            # it as large as it ever grew (a big import or backfill can leave hundreds of MB).
            connection.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT}")
            # A bigger page cache than SQLite's 2 MB default keeps a page's temporary tables in
            # memory, and memory-mapped reads share the OS file cache between connections.
            cache = -self.settings.sqlite_cache_mb * 1024  # negative: KiB
            connection.execute(f"PRAGMA cache_size={cache}")
            connection.execute(f"PRAGMA temp.cache_size={cache}")
            connection.execute(f"PRAGMA mmap_size={self.settings.sqlite_mmap_mb * 1024 * 1024}")
            if self.records and record_views and path.parent == self.root / "games":
                per_game_records.install_sqlite_views(self.records, connection, path.stem)
            with connection:
                yield connection
        except sqlite3.OperationalError as error:
            if budget is not None and budget.spent() and "interrupted" in str(error):
                raise HTTPException(504, readbudget.TIMEOUT) from None
            raise
        finally:
            try:
                connection.close()
            finally:
                longreads.closed(watched)

    def connect_event_database(self, path):
        """Open the SQLite event database for ingest or schema maintenance."""
        if self.records:
            return self.connect(path, record_views=False)
        return self.connect(path)

    def initialize(self):
        if self.settings.records_store == "clickhouse" and self.records is None:
            raise RuntimeError("ClickHouse records connection is missing")
        version = sqlite3.sqlite_version_info
        if not (
            version >= (3, 51, 3)
            or (3, 44, 6) <= version < (3, 45, 0)
            or (3, 50, 7) <= version < (3, 51, 0)
        ):
            raise RuntimeError(
                "Use SQLite 3.51.3+ (or 3.44.6/3.50.7 backport) for the WAL-reset fix"
            )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.root / "games").mkdir(exist_ok=True, mode=0o700)
        (self.root / "exports").mkdir(exist_ok=True, mode=0o700)
        (self.root / "icons").mkdir(exist_ok=True, mode=0o700)
        if self.records:
            with self.connect(self.root / "registry.sqlite3") as connection:
                retention.install_registry(connection)
            game_ids = [row["id"] for row in self.list_games()]
        else:
            game_ids = self._initialize_sqlite_registry()
        for game_id in game_ids:
            if self.game_path(game_id).exists():
                with self.connect_event_database(self.game_path(game_id)) as database:
                    try:
                        issue = self.upgrade_game_database(database)
                    except analytics.RestoreRequired as error:
                        issue = str(error)
                retention.record_problem(self, game_id, "facts_layout", issue)

    def _initialize_sqlite_registry(self):
        with self.connect(self.root / "registry.sqlite3") as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError("Database schema is newer than this application")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS games (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    bundle_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(bundle_id, platform)
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL REFERENCES games(id),
                    key_hash TEXT NOT NULL UNIQUE,
                    prefix TEXT NOT NULL,
                    label TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    window INTEGER NOT NULL DEFAULT 0,
                    requests INTEGER NOT NULL DEFAULT 0
                );
            """)
            if version < 2:
                # v2: game notes and archiving (archived games stop accepting events).
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(games)")}
                if "notes" not in columns:
                    connection.execute(
                        "ALTER TABLE games ADD COLUMN notes TEXT NOT NULL DEFAULT ''"
                    )
                if "archived_at" not in columns:
                    connection.execute("ALTER TABLE games ADD COLUMN archived_at TEXT")
                connection.execute("PRAGMA user_version=2")
            # Keys created from here on keep their full value so the dashboard can copy them again.
            # Older keys only have a hash and stay uncopyable. Added without bumping user_version.
            key_columns = {row["name"] for row in connection.execute("PRAGMA table_info(api_keys)")}
            if "api_key" not in key_columns:
                connection.execute("ALTER TABLE api_keys ADD COLUMN api_key TEXT")
            game_columns = {row["name"] for row in connection.execute("PRAGMA table_info(games)")}
            if "workspace_id" not in game_columns:  # filled in by the first start with workspaces
                connection.execute("ALTER TABLE games ADD COLUMN workspace_id TEXT")
            if "icon_updated_at" not in game_columns:  # set when the game has an uploaded icon
                connection.execute("ALTER TABLE games ADD COLUMN icon_updated_at TEXT")
            for column in (
                "retention_min_users",
                "levels_min_players",
                "funnels_min_players",
            ):
                if column not in game_columns:
                    connection.execute(f"ALTER TABLE games ADD COLUMN {column} INTEGER")
            materialize.install_control(connection, self.settings.analytics_worker_default_enabled)
            db_health.install(connection)
            retention.install_registry(connection)
            return [row["id"] for row in connection.execute("SELECT id FROM games")]

    def upgrade_game_database(self, connection):
        """Tables added after v1, created on demand so existing game databases keep working.

        sessions: the environment (production, editor, development...) of each session, taken
        from the batch's `environment` or from session_start's `environment` param, so every event
        of a session can be filtered without the SDK repeating it. funnels: saved funnel steps.
        flows: saved first-session flow settings.
        environment_fixes: "count what this build sent as development as production" rules for a
        build that shipped in the wrong mode; applied when events are read, never to the events.
        dictionary_drafts: description texts written by an agent import that nobody has confirmed
        yet (field is "description" or "param:<key>"). dictionary_imports: one row per import,
        with every change it made, so it can be undone. ingest_tally: per day, how many events
        were stored or already known and how many batches were refused, which the events
        themselves can't say.
        """
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                environment TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS funnels (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                definition TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS flows (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                definition TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dictionary_drafts (
                name TEXT NOT NULL,
                field TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                confidence TEXT,
                source TEXT,
                PRIMARY KEY (name, field)
            );
            CREATE TABLE IF NOT EXISTS dictionary_imports (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                actor TEXT NOT NULL,
                options TEXT NOT NULL,
                summary TEXT NOT NULL,
                changes TEXT NOT NULL,
                undone_at TEXT
            );
            CREATE TABLE IF NOT EXISTS environment_fixes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_environment TEXT NOT NULL,
                to_environment TEXT NOT NULL,
                app_version TEXT,
                build TEXT,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS player_group_library (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                definition TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS player_group_library_name
                ON player_group_library(kind, name) WHERE deleted_at IS NULL;
            CREATE TABLE IF NOT EXISTS highlight_rules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                definition TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS standard_setup (
                step TEXT PRIMARY KEY,
                done_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ingest_tally (
                day TEXT NOT NULL,
                platform TEXT NOT NULL,
                app_version TEXT NOT NULL,
                delivery TEXT NOT NULL,
                accepted INTEGER NOT NULL DEFAULT 0,
                duplicates INTEGER NOT NULL DEFAULT 0,
                rejected INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, platform, app_version, delivery)
            ) WITHOUT ROWID;
        """)
        if connection.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0:
            declared = ENVIRONMENT_VALUE.format(
                column="json_extract(payload, '$.params.environment')"
            )
            connection.execute(f"""
                INSERT OR IGNORE INTO sessions
                SELECT json_extract(payload, '$.session_id'),
                       {declared}
                FROM events
                WHERE name='session_start' AND json_extract(payload, '$.session_id') IS NOT NULL
                  AND json_type(payload, '$.params.environment')='text'
                ORDER BY client_ts
            """)
        retention.install_game(connection)
        issue = analytics.install(connection)
        summaries.install(connection)
        return issue

    def game_path(self, game_id):
        return self.root / "games" / f"{game_id}.sqlite3"

    def create_game_database(self, game_id):
        with self.connect_event_database(self.game_path(game_id)) as database:
            database.execute("PRAGMA journal_mode=WAL")
            database.executescript("""
                CREATE TABLE events (
                    event_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    client_ts TEXT NOT NULL,
                    server_ts TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX events_server_ts ON events(server_ts, event_id);
                CREATE INDEX events_client_ts ON events(client_ts, event_id);
                CREATE TABLE dictionary (
                    name TEXT PRIMARY KEY,
                    definition TEXT NOT NULL
                );
                PRAGMA user_version=1;
            """)
            self.upgrade_game_database(database)

    def register_game(self, game: GameCreate, workspace_id=None):
        if self.game_records:
            return self.game_records.register_game(game, workspace_id)
        game_id = str(uuid4())
        created_at = timestamp()
        with self.connect(self.root / "registry.sqlite3") as registry:
            registry.execute("BEGIN IMMEDIATE")
            if registry.execute(
                "SELECT 1 FROM games WHERE bundle_id=? AND platform=?",
                (game.bundle_id, game.platform),
            ).fetchone():
                raise HTTPException(409, "Bundle ID and platform already registered")
            self.create_game_database(game_id)
            registry.execute(
                "INSERT INTO games "
                "(id, name, bundle_id, platform, notes, created_at, workspace_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    game_id,
                    game.name,
                    game.bundle_id,
                    game.platform,
                    game.notes,
                    created_at,
                    workspace_id,
                ),
            )
            key = self._new_key(registry, game_id, "initial")
        return {
            "id": game_id,
            **game.model_dump(mode="json", exclude={"workspace_id"}),
            "workspace_id": workspace_id,
            "created_at": created_at,
            "archived_at": None,
            "key": key,
        }

    def list_games(self, workspace_id=None):
        if self.game_records:
            return self.game_records.list_games(workspace_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            if workspace_id:
                rows = connection.execute(
                    "SELECT * FROM games WHERE workspace_id=? ORDER BY created_at", (workspace_id,)
                )
            else:
                rows = connection.execute("SELECT * FROM games ORDER BY created_at")
            return [dict(row) for row in rows]

    def get_game(self, game_id):
        if self.game_records:
            return self.game_records.get_game(game_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            row = connection.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Game not found")
        return dict(row)

    def analytics_thresholds(self, game_id):
        """Effective workspace defaults plus any overrides saved for this game."""
        if self.game_records:
            return self.game_records.thresholds(game_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            row = connection.execute(
                """SELECT
                       coalesce(g.retention_min_users, w.retention_min_users, 100)
                           AS retention_min_users,
                       coalesce(g.levels_min_players, w.levels_min_players, 30)
                           AS levels_min_players,
                       coalesce(g.funnels_min_players, w.funnels_min_players, 30)
                           AS funnels_min_players,
                       g.retention_min_users AS retention_override,
                       g.levels_min_players AS levels_override,
                       g.funnels_min_players AS funnels_override
                   FROM games g LEFT JOIN workspaces w ON w.id=g.workspace_id
                   WHERE g.id=?""",
                (game_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Game not found")
        return dict(row)

    def set_analytics_thresholds(self, game_id, values):
        if self.game_records:
            self.game_records.modify_game(game_id, **values.model_dump())
            return self.analytics_thresholds(game_id)
        self.get_game(game_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            connection.execute(
                """UPDATE games SET retention_min_users=?, levels_min_players=?,
                       funnels_min_players=? WHERE id=?""",
                (
                    values.retention_min_users,
                    values.levels_min_players,
                    values.funnels_min_players,
                    game_id,
                ),
            )
        return self.analytics_thresholds(game_id)

    def icon_path(self, game_id):
        return self.root / "icons" / f"{game_id}.png"

    def set_icon(self, game_id, data: bytes):
        """Stores a game's icon. The dashboard sends a square PNG; anything else is refused."""
        self.get_game(game_id)
        if len(data) > MAX_ICON_BYTES:
            raise HTTPException(413, "Icon too large; use an image under 512 KB")
        if data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR" or len(data) < 24:
            raise HTTPException(415, "Icon must be a PNG image")
        width, height = struct.unpack(">II", data[16:24])
        if not (16 <= width <= 1024 and 16 <= height <= 1024):
            raise HTTPException(400, "Icon must be between 16 and 1024 pixels on each side")
        path = self.icon_path(game_id)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
        stamp = timestamp()
        if self.game_records:
            self.game_records.modify_game(game_id, icon_updated_at=stamp)
            return {"icon_updated_at": stamp}
        with self.connect(self.root / "registry.sqlite3") as connection:
            connection.execute("UPDATE games SET icon_updated_at=? WHERE id=?", (stamp, game_id))
        return {"icon_updated_at": stamp}

    def clear_icon(self, game_id):
        self.get_game(game_id)
        self.icon_path(game_id).unlink(missing_ok=True)
        if self.game_records:
            self.game_records.modify_game(game_id, icon_updated_at=None)
            return
        with self.connect(self.root / "registry.sqlite3") as connection:
            connection.execute("UPDATE games SET icon_updated_at=NULL WHERE id=?", (game_id,))

    def game_files(self, game_id):
        path = self.game_path(game_id)
        return [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]

    def game_details(self, game_id):
        game = self.get_game(game_id)
        today = timestamp()[:10] + "T00:00:00.000000+00:00"
        if self.records and self.settings.events_store == "clickhouse":
            stats = self.records.query(
                """SELECT count() AS events, minOrNull(server_time) AS first_event,
                          maxOrNull(server_time) AS last_event, uniqExact(name) AS event_names,
                          countIf(server_time >= toDateTime64(%s, 6, 'UTC')) AS today
                   FROM events FINAL WHERE game_id = %s""",
                [today[:10], game_id],
            )[0]
            size = self.records.query(
                """SELECT sum(bytes_on_disk) AS size FROM system.parts
                   WHERE active AND database = currentDatabase() AND table = 'events'
                     AND partition_id IN (
                       SELECT DISTINCT _partition_id FROM events WHERE game_id = %s
                     )""",
                [game_id],
            )[0]["size"]
        else:
            stats = self._sqlite_game_stats(game_id, today)
            size = sum(path.stat().st_size for path in self.game_files(game_id) if path.exists())
        if self.records:
            definitions = len(self.records.rows("dictionary", game_id=game_id))
            rows = self.list_keys(game_id)
            keys = {"total": len(rows), "active": sum(row["revoked_at"] is None for row in rows)}
        else:
            with self.connect(self.game_path(game_id)) as connection:
                definitions = connection.execute("SELECT count(*) FROM dictionary").fetchone()[0]
            with self.connect(self.root / "registry.sqlite3") as connection:
                keys = connection.execute(
                    "SELECT count(*) AS total, "
                    "count(*) FILTER (WHERE revoked_at IS NULL) AS active "
                    "FROM api_keys WHERE game_id=?",
                    (game_id,),
                ).fetchone()
        return {
            **game,
            **stats,
            "definitions": definitions,
            "keys_total": keys["total"],
            "keys_active": keys["active"],
            "storage_bytes": size,
            "analytics_thresholds": self.analytics_thresholds(game_id),
        }

    def _sqlite_game_stats(self, game_id, today):
        with self.connect(self.game_path(game_id)) as connection:
            connection.execute("BEGIN")
            archived = analytics.archived_fact_id(connection)
            totals = event_stats.name_totals(connection) if archived else None
            if totals is not None:
                stats = {
                    "events": sum(row["events"] for row in totals.values()),
                    "first_event": min(row["first_server"] for row in totals.values()),
                    "last_event": max(row["last_server"] for row in totals.values()),
                    "event_names": len(totals),
                    "today": connection.execute(
                        "SELECT count(*) FROM events WHERE server_ts>=?", (today,)
                    ).fetchone()[0],
                }
            else:
                stats = dict(
                    connection.execute(
                        """SELECT count(*) AS events, min(server_ts) AS first_event,
                              max(server_ts) AS last_event,
                              count(*) FILTER (WHERE server_ts>=?) AS today,
                              count(DISTINCT name) AS event_names
                       FROM events""",
                        (today,),
                    ).fetchone()
                )
                if archived:
                    first, last = connection.execute(
                        "SELECT min(min_server), max(max_server)"
                        " FROM retention_parts WHERE deleted>0"
                    ).fetchone()
                    stats["events"] += int(retention._stat(connection, "archive_rows_deleted") or 0)
                    stats["first_event"] = min(t for t in (stats["first_event"], first) if t)
                    stats["last_event"] = max(t for t in (stats["last_event"], last) if t)
                    stats["event_names"] = None
        return stats

    def update_game(self, game_id, update: GameUpdate):
        if self.game_records:
            self.game_records.modify_game(game_id, **update.model_dump(exclude_none=True))
            return self.game_details(game_id)
        changes = update.model_dump(exclude_none=True)
        with self.connect(self.root / "registry.sqlite3") as registry:
            registry.execute("BEGIN IMMEDIATE")
            game = registry.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
            if game is None:
                raise HTTPException(404, "Game not found")
            if (
                "bundle_id" in changes
                and registry.execute(
                    "SELECT 1 FROM games WHERE bundle_id=? AND platform=? AND id<>?",
                    (changes["bundle_id"], game["platform"], game_id),
                ).fetchone()
            ):
                raise HTTPException(409, "Bundle ID and platform already registered")
            if "archived" in changes:
                archived = changes.pop("archived")
                if archived and game["archived_at"] is None:
                    changes["archived_at"] = timestamp()
                elif not archived:
                    changes["archived_at"] = None
            for column, value in changes.items():
                registry.execute(f"UPDATE games SET {column}=? WHERE id=?", (value, game_id))
        return self.game_details(game_id)

    def delete_game(self, game_id, confirm):
        """Removes the game and its keys; its database is moved to data/deleted/, not erased."""
        game = self.get_game(game_id)
        if confirm != game["bundle_id"]:
            raise HTTPException(400, "Type the game's bundle ID to confirm deletion")
        self.delete_games([game])
        return {"status": "deleted", "moved_to": "deleted"}

    def delete_games(self, games):
        """Removes games and their keys together; files go to data/deleted/. All or nothing."""
        if self.game_records:
            return self.game_records.delete_games(games)
        for game in games:
            with self.connect(self.game_path(game["id"])) as database:
                database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        trash = self.root / "deleted"
        trash.mkdir(exist_ok=True, mode=0o700)
        stamp = timestamp().replace(":", "").replace("+", "_")
        moved = []
        try:
            with self.connect(self.root / "registry.sqlite3") as registry:
                registry.execute("BEGIN IMMEDIATE")
                for game in games:
                    game_id = game["id"]
                    registry.execute("DELETE FROM api_keys WHERE game_id=?", (game_id,))
                    registry.execute("DELETE FROM games WHERE id=?", (game_id,))
                    for path in [*self.game_files(game_id), self.icon_path(game_id)]:
                        if path.exists():
                            target = trash / f"{stamp}-{game['bundle_id']}-{path.name}"
                            path.rename(target)
                            moved.append((target, path))
        except Exception:
            for target, original in reversed(moved):  # put the files back; the rows roll back
                target.rename(original)
            raise

    def move_game_files(self, games):
        """Move remaining local event files and icons after the game is hidden."""
        trash = self.root / "deleted"
        stamp = timestamp().replace(":", "").replace("+", "_")
        for game in games:
            paths = (
                self.game_files(game["id"]) if self.settings.events_store != "clickhouse" else []
            )
            for path in [*paths, self.icon_path(game["id"])]:
                if path.exists():
                    trash.mkdir(exist_ok=True, mode=0o700)
                    path.rename(trash / f"{stamp}-{game['bundle_id']}-{path.name}")

    def _new_key(self, connection, game_id, label):
        raw_key = "avn_" + secrets.token_urlsafe(32)
        key_id = str(uuid4())
        created_at = timestamp()
        connection.execute(
            """INSERT INTO api_keys (id, game_id, key_hash, prefix, label, created_at, api_key)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                key_id,
                game_id,
                hashlib.sha256(raw_key.encode()).hexdigest(),
                raw_key[:12],
                label,
                created_at,
                raw_key,
            ),
        )
        return {"id": key_id, "api_key": raw_key, "label": label, "created_at": created_at}

    def create_key(self, game_id, label):
        if self.game_records:
            return self.game_records.create_key(game_id, label)
        self.get_game(game_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            return self._new_key(connection, game_id, label)

    def list_keys(self, game_id):
        if self.game_records:
            return self.game_records.list_keys(game_id)
        self.get_game(game_id)
        with self.connect(self.root / "registry.sqlite3") as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT id, prefix, label, created_at, revoked_at, api_key "
                    "FROM api_keys WHERE game_id=?",
                    (game_id,),
                )
            ]

    def delete_key(self, game_id, key_id):
        if self.game_records:
            return self.game_records.delete_key(game_id, key_id)
        # Events are stored per game, not per key, so deleting a key never touches collected data.
        with self.connect(self.root / "registry.sqlite3") as connection:
            result = connection.execute(
                "DELETE FROM api_keys WHERE id=? AND game_id=?", (key_id, game_id)
            )
            if result.rowcount == 0:
                raise HTTPException(404, "Key not found")

    def authorize_ingest(self, raw_key):
        if self.game_records:
            return self.game_records.authorize_ingest(raw_key)
        if not raw_key or len(raw_key) > 128:
            raise HTTPException(401, "Invalid API key")
        digest = hashlib.sha256(raw_key.encode()).hexdigest()
        current_time = time.time()
        window = int(current_time // 60)
        with self.connect(self.root / "registry.sqlite3") as connection:
            connection.execute("BEGIN IMMEDIATE")
            key = connection.execute(
                "SELECT api_keys.*, games.archived_at FROM api_keys "
                "JOIN games ON games.id=api_keys.game_id WHERE key_hash=?",
                (digest,),
            ).fetchone()
            if key is None or key["revoked_at"] is not None:
                raise HTTPException(401, "Invalid API key")
            if key["archived_at"] is not None:
                # The Unity SDK keeps events queued on 403 and retries later, so nothing is lost.
                raise HTTPException(403, "Game is archived; collection is paused")
            count = key["requests"] if key["window"] == window else 0
            if count >= self.settings.requests_per_minute:
                raise HTTPException(
                    429,
                    "Rate limit exceeded",
                    headers={
                        "Retry-After": str(max(1, 60 - int(current_time % 60))),
                    },
                )
            connection.execute(
                "UPDATE api_keys SET window=?, requests=? WHERE id=?",
                (window, count + 1, key["id"]),
            )
            return key["game_id"]

    def ingest(
        self, game_id, batch: Batch, country: str | None = None, delivery=None, *, mirror_rows=None
    ):
        server_ts = timestamp()
        rows = defaultdict(list)  # the app that sent them -> events, to tally each app's own
        for event in batch.resolved:
            envelope = received_event(event, server_ts, country, delivery)
            # full_event() puts these four columns back for whoever needs the whole envelope.
            payload = {key: value for key, value in envelope.items() if key not in ENVELOPE_COLUMNS}
            rows[(event.platform or "unknown", event.app_version or "unknown")].append(
                (
                    *(envelope[column] for column in ENVELOPE_COLUMNS),
                    # Compact JSON saves about 7% on the stored events.
                    json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")),
                )
            )
        environments = {}
        for event in batch.resolved:
            declared = event.environment
            if event.name == "session_start" and isinstance(event.params.get("environment"), str):
                declared = declared or event.params["environment"]
            if declared and event.session_id:
                environments[event.session_id] = declared.strip().lower()[:64]
        with self.connect_event_database(self.game_path(game_id)) as connection:
            accepted = 0
            for (platform, app_version), part in rows.items():
                # rowcount counts only the events this statement stored: not duplicates, and not
                # the facts rows its trigger writes alongside them (see analytics.py).
                stored = connection.executemany(
                    "INSERT INTO events (event_id, name, client_ts, server_ts, payload)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING",
                    part,
                ).rowcount
                accepted += stored
                self._tally(
                    connection,
                    server_ts,
                    platform,
                    app_version,
                    delivery,
                    accepted=stored,
                    duplicates=len(part) - stored,
                )
            connection.executemany(
                "INSERT INTO sessions VALUES (?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET environment=excluded.environment",
                environments.items(),
            )
            if (
                not self.records
                and game_id not in self._levels_mapped
                and any(avn_events_standard.follows_level_shape(event) for event in batch.resolved)
            ):
                self.map_standard_levels(connection)
                self._levels_mapped.add(game_id)
            if mirror_rows is not None:
                # Reuse the original receipt even when an SDK retry follows a failed mirror write.
                ids = [str(event.event_id) for event in batch.resolved]
                placeholders = ",".join("?" for _ in ids)
                mirror_rows.extend(
                    connection.execute(
                        f"SELECT * FROM events WHERE event_id IN ({placeholders})", ids
                    )
                )
        return {
            "accepted": accepted,
            "duplicates": len(batch.resolved) - accepted,
            "server_ts": server_ts,
        }

    @staticmethod
    def _tally(connection, moment, platform, app_version, delivery, **counts):
        accepted, duplicates, rejected = (
            counts.get(name, 0) for name in ("accepted", "duplicates", "rejected")
        )
        connection.execute(
            """INSERT INTO ingest_tally VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(day, platform, app_version, delivery) DO UPDATE SET
                   accepted=accepted+excluded.accepted,
                   duplicates=duplicates+excluded.duplicates,
                   rejected=rejected+excluded.rejected""",
            (
                moment[:10],
                platform,
                app_version,
                delivery or "",
                accepted,
                duplicates,
                rejected,
            ),
        )

    def record_rejected(self, game_id, platform, app_version, delivery=None):
        """Remember a refused batch: nothing else keeps a trace of it."""
        with self.connect_event_database(self.game_path(game_id)) as connection:
            self._tally(
                connection,
                timestamp(),
                platform or "unknown",
                app_version or "unknown",
                delivery,
                rejected=1,
            )

    def map_standard_levels(self, connection):
        """Once per game: map LEVEL_ANALYSIS to the level moments, as the standard defines them.

        Only when no event is mapped to a level moment yet, so a game the team mapped by hand is
        left alone, and only once, so mappings the team later removes stay removed.
        """
        step = "level_mappings"
        if connection.execute("SELECT 1 FROM standard_setup WHERE step=?", (step,)).fetchone():
            return
        definitions = {
            row["name"]: json.loads(row["definition"])
            for row in connection.execute("SELECT * FROM dictionary")
        }
        mapped = any(
            rule.get("action", "").startswith("level_")
            for definition in definitions.values()
            for rule in definition.get("canonical", [])
        )
        if not mapped:
            existing = definitions.get(avn_events_standard.LEVEL_EVENT, {})
            definition = EventDefinition(
                **{**existing, "canonical": avn_events_standard.LEVEL_MAPPINGS}
            )
            self.write_definition(connection, avn_events_standard.LEVEL_EVENT, definition)
        connection.execute("INSERT INTO standard_setup VALUES (?, ?)", (step, timestamp()))

    @staticmethod
    def write_definition(connection, name, definition: EventDefinition):
        """Store a definition. Text that changes is no longer an unconfirmed agent draft."""
        row = connection.execute(
            "SELECT definition FROM dictionary WHERE name=?", (name,)
        ).fetchone()
        previous = json.loads(row["definition"]) if row else {}
        connection.execute(
            """INSERT INTO dictionary VALUES (?, ?) ON CONFLICT(name)
               DO UPDATE SET definition=excluded.definition""",
            (name, definition.model_dump_json()),
        )
        changed = []
        if (previous.get("description") or "") != definition.description:
            changed.append("description")
        changed += [
            f"param:{key}"
            for key, text in previous.get("params", {}).items()
            if definition.params.get(key) != text
        ]
        for field in changed:
            connection.execute(
                "DELETE FROM dictionary_drafts WHERE name=? AND field=?", (name, field)
            )

    def set_definition(self, game_id, name, definition: EventDefinition):
        self.get_game(game_id)
        if self.records:
            return per_game_records.write_definition(self, game_id, name, definition)
        with self.connect(self.game_path(game_id)) as connection:
            self.write_definition(connection, name, definition)

    def delete_definition(self, game_id, name):
        self.get_game(game_id)
        if self.records:
            return per_game_records.tombstone(
                self, "dictionary", game_id, name=name, detail="Definition not found"
            )
        with self.connect(self.game_path(game_id)) as connection:
            if connection.execute("DELETE FROM dictionary WHERE name=?", (name,)).rowcount == 0:
                raise HTTPException(404, "Definition not found")
            connection.execute("DELETE FROM dictionary_drafts WHERE name=?", (name,))

    def get_drafts(self, game_id):
        """name -> field -> where the unconfirmed text came from."""
        self.get_game(game_id)
        if self.records:
            return {
                row["name"]: drafts
                for row in self.records.rows("dictionary", game_id=game_id)
                if (drafts := json.loads(row["drafts"]))
            }
        drafts = {}
        with self.connect(self.game_path(game_id)) as connection:
            for row in connection.execute("SELECT * FROM dictionary_drafts ORDER BY name, field"):
                drafts.setdefault(row["name"], {})[row["field"]] = {
                    "batch_id": row["batch_id"],
                    "confidence": row["confidence"],
                    "source": row["source"],
                }
        return drafts

    def confirm_definition(self, game_id, name):
        """A person has read the event's agent-written text and accepts it as it is."""
        self.get_game(game_id)
        if self.records:
            return per_game_records.confirm_definition(self, game_id, name)
        with self.connect(self.game_path(game_id)) as connection:
            return connection.execute(
                "DELETE FROM dictionary_drafts WHERE name=?", (name,)
            ).rowcount

    def get_dictionary(self, game_id):
        self.get_game(game_id)
        if self.records:
            per_game_records.map_standard_levels(self, game_id)
            return {
                row["name"]: json.loads(row["definition"])
                for row in self.records.rows("dictionary", game_id=game_id)
            }
        with self.connect(self.game_path(game_id)) as connection:
            return {
                row["name"]: json.loads(row["definition"])
                for row in connection.execute("SELECT * FROM dictionary ORDER BY name")
            }

    def health(self, game_id, start, end, basis="server_ts", filters=None):
        if basis not in ("server_ts", "client_ts"):
            raise ValueError("Invalid timestamp basis")
        self.get_game(game_id)
        with self.connect(self.game_path(game_id)) as connection:
            source = insights.read_source(self, connection)
            table = source.table
            # Received days through the raw events' server_ts index, the filters from the facts.
            span = insights.RECEIVED if source.facts and basis == "server_ts" else None
            condition, args = insights.where(
                start, end, filters, column=basis, source=source, span=span
            )
            days = [
                dict(row)
                for row in connection.execute(
                    f"""SELECT substr({basis}, 1, 10) AS day, count(*) AS events
                   FROM {table} WHERE {condition} GROUP BY day ORDER BY day""",
                    args,
                )
            ]
        return {
            "game_id": game_id,
            "basis": basis,
            "total": sum(day["events"] for day in days),
            "days": days,
        }
