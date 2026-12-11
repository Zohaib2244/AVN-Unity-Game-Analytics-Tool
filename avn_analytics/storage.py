"""The app's storage: games, keys, the event dictionary and the events, all in ClickHouse.

Events are written by `ingest` (the ingest app) into `events` (ch/schema/010_events.sql), with the
per-day tally and each session's declared environment beside them. The app's records (games, API
keys, per-game settings) live in versioned ClickHouse tables (ch/records.py, RECORDS.md). Only
game icons are files, in the data directory.
"""

import json
import logging
import struct
import threading
import time
import zlib
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException

from .ch import event_parts, per_game_records
from .ch.events import ASYNC_INSERT, insert_events
from .ch.game_records import GameRecords
from .ch.records import Records
from .config import Settings
from .models import Batch, EventDefinition, GameCreate, GameUpdate, timestamp
from .usage import UsageLog

logger = logging.getLogger(__name__)

MAX_ICON_BYTES = 512 * 1024
SDK_WRITE_SECONDS = 60
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TALLY_COLUMNS = (
    "game_id",
    "day",
    "platform",
    "app_version",
    "delivery",
    "accepted",
    "duplicates",
    "rejected",
)
_TALLY_TYPES = (
    "UUID",
    "Date",
    "LowCardinality(String)",
    "LowCardinality(String)",
    "LowCardinality(String)",
    "UInt64",
    "UInt64",
    "UInt64",
)


def png_problem(data: bytes):
    """Why these bytes are not a whole, uncorrupted PNG (every chunk's CRC, IHDR first, IEND
    last, nothing after it), or None. Nothing is decoded."""
    if data[:8] != PNG_SIGNATURE:
        return "Icon must be a PNG image"
    position, first = 8, True
    while position + 12 <= len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        kind = data[position + 4 : position + 8]
        end = position + 12 + length
        if end > len(data):
            return "The PNG is cut off"
        (crc,) = struct.unpack(">I", data[end - 4 : end])
        if zlib.crc32(data[position + 4 : end - 4]) != crc:
            return "The PNG is damaged"
        if first and (kind != b"IHDR" or length != 13):
            return "Icon must be a PNG image"
        first = False
        if kind == b"IEND":
            return None if end == len(data) else "The PNG has extra bytes after its end"
        position = end
    return "The PNG is cut off"


def received_event(event, server_ts, country, delivery):
    """The stored envelope: the event as the SDK sent it plus what the server adds."""
    envelope = event.model_dump(mode="json")
    envelope["client_ts"] = timestamp(event.client_ts)
    envelope["server_ts"] = server_ts
    envelope["country"] = country
    if delivery:
        envelope["delivery"] = delivery
    return envelope


def declared_environments(batch: Batch):
    """session ID -> the environment the batch declares for it (the event's own, or
    session_start's `environment` parameter), lower-cased and cut to 64 characters."""
    environments = {}
    for event in batch.resolved:
        declared = event.environment
        if event.name == "session_start" and isinstance(event.params.get("environment"), str):
            declared = declared or event.params["environment"]
        if declared and event.session_id:
            environments[event.session_id] = declared.strip().lower()[:64]
    return environments


STATUS_DAYS = 7  # events_status looks back this far for the newest event
STATUS_CACHE_SECONDS = 5


class Storage:
    def __init__(self, settings: Settings, *, clickhouse=None):
        self.settings = settings
        self.root = settings.data_dir
        self.clickhouse = None
        self.records = None
        self.game_records = None
        self.usage = UsageLog(self)  # who read what (usage.py)
        self._levels_mapped = set()  # games whose standard level mappings were already looked at
        self._sdk_seen = {}  # game ID -> (sdk, plugin, when written) for note_sdk
        self._sdk_lock = threading.Lock()
        self._status = {}  # game ID -> (monotonic time, answer) for events_status
        self._status_lock = threading.Lock()
        if clickhouse is not None:
            self.bind(clickhouse)

    def bind(self, clickhouse):
        """Use this ClickHouse connection (the apps connect when they start)."""
        if clickhouse is None:
            raise RuntimeError("Set AVN_CLICKHOUSE_URL: ClickHouse holds every event and record")
        self.clickhouse = clickhouse
        self.records = Records(clickhouse)
        self.game_records = GameRecords(self, self.records)

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.root / "exports").mkdir(exist_ok=True, mode=0o700)
        (self.root / "icons").mkdir(exist_ok=True, mode=0o700)

    # ---- games

    def register_game(self, game: GameCreate, workspace_id=None, **options):
        return self.game_records.register_game(game, workspace_id, **options)

    def list_games(self, workspace_id=None, **options):
        return self.game_records.list_games(workspace_id, **options)

    def get_game(self, game_id):
        return self.game_records.get_game(game_id)

    def analytics_thresholds(self, game_id):
        """Effective workspace defaults plus any overrides saved for this game."""
        return self.game_records.thresholds(game_id)

    def set_analytics_thresholds(self, game_id, values):
        self.game_records.modify_game(game_id, **values.model_dump())
        return self.analytics_thresholds(game_id)

    def icon_path(self, game_id):
        return self.root / "icons" / f"{game_id}.png"

    def set_icon(self, game_id, data: bytes, *, expect=None):
        """Stores a game's icon. The dashboard sends a square PNG; anything else is refused.
        `expect` (values of the game's record, e.g. its approval) makes the write give up with a
        409 if another process changed the game meanwhile, instead of writing the old state back."""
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
        self.game_records.modify_game(game_id, expect=expect, icon_updated_at=stamp)
        return {"icon_updated_at": stamp}

    def clear_icon(self, game_id):
        self.get_game(game_id)
        self.icon_path(game_id).unlink(missing_ok=True)
        self.game_records.modify_game(game_id, icon_updated_at=None)

    def note_sdk(self, game_id, context):
        """Keep the SDK and plugin versions a batch reports (the latest per game). At most one
        write per game per minute, and only when they changed or an hour has passed; a failure
        here never fails the batch."""
        sdk = getattr(context, "sdk_version", None) or ""
        plugin = getattr(context, "plugin_version", None) or ""
        if not (sdk or plugin):
            return
        now = time.monotonic()
        with self._sdk_lock:
            seen = self._sdk_seen.get(game_id)
            if seen:
                changed = (sdk, plugin) != seen[:2]
                if now - seen[2] < SDK_WRITE_SECONDS or not (changed or now - seen[2] > 3600):
                    return
            self._sdk_seen[game_id] = (sdk, plugin, now)
            if len(self._sdk_seen) > 10_000:
                self._sdk_seen.clear()
        try:
            self.records.write(
                "game_sdk",
                [
                    {
                        "game_id": game_id,
                        "sdk_version": sdk,
                        "plugin_version": plugin,
                        "seen_at": timestamp(),
                    }
                ],
            )
        except Exception as error:
            logger.warning("Could not keep a game's SDK version (%s)", type(error).__name__)

    def events_bytes(self, game_id):
        """Estimate the game's share of the active events parts by its row count."""
        count = self.records.query(
            "SELECT count() AS rows FROM events WHERE game_id = %s",
            [game_id],
        )[0]["rows"]
        parts = event_parts.totals(self.records)
        return event_parts.share(parts["bytes_on_disk"], count, parts["rows"])

    def game_details(self, game_id):
        game = self.get_game(game_id)
        today = timestamp()[:10]
        stats = self.records.query(
            """SELECT count() AS events, minOrNull(server_time) AS first_event,
                      maxOrNull(server_time) AS last_event, uniqExact(name) AS event_names,
                      countIf(server_time >= toDateTime64(%s, 6, 'UTC')) AS today
               FROM events FINAL WHERE game_id = %s""",
            [today, game_id],
        )[0]
        size = self.events_bytes(game_id)
        definitions = len(self.records.rows("dictionary", game_id=game_id))
        rows = self.list_keys(game_id)
        sdk = self.records.one("game_sdk", game_id=game_id) or {}
        return {
            **game,
            **stats,
            "sdk_version": sdk.get("sdk_version") or None,
            "plugin_version": sdk.get("plugin_version") or None,
            "sdk_seen_at": sdk.get("seen_at"),
            "definitions": definitions,
            "keys_total": len(rows),
            "keys_active": sum(row["revoked_at"] is None for row in rows),
            "storage_bytes": size,
            "analytics_thresholds": self.analytics_thresholds(game_id),
        }

    def update_game(self, game_id, update: GameUpdate):
        self.game_records.modify_game(game_id, **update.model_dump(exclude_none=True))
        return self.game_details(game_id)

    def delete_game(self, game_id, confirm):
        """Remove the game and its keys, retaining its events in ClickHouse and icon on disk."""
        game = self.get_game(game_id)
        if confirm != game["bundle_id"]:
            raise HTTPException(400, "Type the game's bundle ID to confirm deletion")
        self.delete_games([game])
        return {"status": "deleted", "moved_to": "deleted"}

    def delete_games(self, games):
        return self.game_records.delete_games(games)

    def move_game_files(self, games):
        """Move a deleted game's icon to data/deleted/ after the game is hidden."""
        trash = self.root / "deleted"
        stamp = timestamp().replace(":", "").replace("+", "_")
        for game in games:
            path = self.icon_path(game["id"])
            if path.exists():
                trash.mkdir(exist_ok=True, mode=0o700)
                path.rename(trash / f"{stamp}-{game['bundle_id']}-{path.name}")

    # ---- API keys

    def create_key(self, game_id, label):
        return self.game_records.create_key(game_id, label)

    def list_keys(self, game_id):
        return self.game_records.list_keys(game_id)

    def delete_key(self, game_id, key_id):
        return self.game_records.delete_key(game_id, key_id)

    def authorize_ingest(self, raw_key, *, counted=True):
        return self.game_records.authorize_ingest(raw_key, counted=counted)

    def events_status(self, game_id, now=None):
        """Is the game sending? Its newest event by receipt time within STATUS_DAYS, and how many
        arrived in the last hour. One bounded query per game per STATUS_CACHE_SECONDS."""
        now = now or datetime.now(UTC)
        with self._status_lock:
            cached = self._status.get(game_id)
            if cached and time.monotonic() - cached[0] < STATUS_CACHE_SECONDS:
                return cached[1]
        floor = now - timedelta(days=STATUS_DAYS)
        # The table is ordered by (game, client date): the client date bounds the read to a short
        # range, a week wider than the receipt window so a queued batch still shows.
        row = self.records.query(
            """SELECT maxOrNull(server_time) AS at, argMax(name, server_time) AS name,
                      argMax(platform, server_time) AS platform,
                      argMax(app_version, server_time) AS app_version,
                      uniqExactIf(event_id, server_time >= toDateTime64(%s, 6, 'UTC')) AS recent
               FROM events
               WHERE game_id = %s AND event_date >= toDate(%s)
                 AND server_time >= toDateTime64(%s, 6, 'UTC')""",
            [
                timestamp(now - timedelta(hours=1)),
                game_id,
                (floor - timedelta(days=STATUS_DAYS)).date().isoformat(),
                timestamp(floor),
            ],
        )[0]
        newest = row["at"]
        answer = {
            "last_event_at": newest or None,  # already the registry's timestamp text
            "last_event_name": row["name"] if newest else None,
            "last_platform": (row["platform"] or None) if newest else None,
            "last_app_version": (row["app_version"] or None) if newest else None,
            "events_last_hour": int(row["recent"] or 0),
        }
        with self._status_lock:
            self._status[game_id] = (time.monotonic(), answer)
        return answer

    # ---- events

    def ingest(self, game_id, batch: Batch, country: str | None = None, delivery=None):
        """Store a batch: the events not already known (by event ID), the day's tally and the
        environment each session declared, in that order (RECORDS.md, ingest). ClickHouse
        unreachable answers 503, so the SDK keeps the batch and sends it again."""
        server_ts = timestamp()
        envelopes = [
            received_event(event, server_ts, country, delivery) for event in batch.resolved
        ]
        try:
            new_ids = insert_events(self.clickhouse, game_id, envelopes, asynchronous=True)
            accepted = len(new_ids)
            tally = defaultdict(lambda: [0, 0])
            for event in batch.resolved:
                counts = tally[(event.platform or "unknown", event.app_version or "unknown")]
                event_id = str(event.event_id)
                counts[0 if event_id in new_ids else 1] += 1
                new_ids.discard(event_id)
            self._write_tally(
                [
                    (game_id, date.fromisoformat(server_ts[:10]), platform, version)
                    + (delivery or "", stored, duplicates, 0)
                    for (platform, version), (stored, duplicates) in tally.items()
                ]
            )
            environments = declared_environments(batch)
            if environments:
                # The latest declaration wins: the receiving batch's time in microseconds.
                version = (datetime.fromisoformat(server_ts) - _EPOCH) // timedelta(microseconds=1)
                self.clickhouse.writer.insert(
                    "session_environments",
                    [(game_id, session, value, version) for session, value in environments.items()],
                    column_names=("game_id", "session_id", "environment", "row_version"),
                    column_type_names=("UUID", "String", "LowCardinality(String)", "UInt64"),
                    settings={"async_insert": 0},
                )
        except Exception as error:
            if isinstance(error, HTTPException):
                raise
            logger.warning(
                "ClickHouse ingest write failed (%s, code %s)",
                type(error).__name__,
                getattr(error, "code", None),
            )
            raise HTTPException(
                503, "Storage temporarily unavailable", headers={"Retry-After": "5"}
            ) from None
        return {
            "accepted": accepted,
            "duplicates": len(batch.resolved) - accepted,
            "server_ts": server_ts,
        }

    def _write_tally(self, rows):
        self.clickhouse.writer.insert(
            "ingest_tally",
            rows,
            column_names=_TALLY_COLUMNS,
            column_type_names=_TALLY_TYPES,
            # Identical tally rows are separate arrivals and should both be counted.
            settings={**ASYNC_INSERT, "async_insert_deduplicate": 0},
        )

    def record_rejected(self, game_id, platform, app_version, delivery=None):
        """Remember a refused batch: nothing else keeps a trace of it."""
        self._write_tally(
            [
                (
                    game_id,
                    date.fromisoformat(timestamp()[:10]),
                    platform or "unknown",
                    app_version or "unknown",
                    delivery or "",
                    0,
                    0,
                    1,
                )
            ]
        )

    # ---- the event dictionary

    def set_definition(self, game_id, name, definition: EventDefinition):
        self.get_game(game_id)
        return per_game_records.write_definition(self, game_id, name, definition)

    def delete_definition(self, game_id, name):
        self.get_game(game_id)
        return per_game_records.tombstone(
            self, "dictionary", game_id, name=name, detail="Definition not found"
        )

    def get_drafts(self, game_id):
        """name -> field -> where the unconfirmed text came from."""
        self.get_game(game_id)
        return {
            row["name"]: drafts
            for row in self.records.rows("dictionary", game_id=game_id)
            if (drafts := json.loads(row["drafts"]))
        }

    def confirm_definition(self, game_id, name):
        """A person has read the event's agent-written text and accepts it as it is."""
        self.get_game(game_id)
        return per_game_records.confirm_definition(self, game_id, name)

    def get_dictionary(self, game_id):
        self.get_game(game_id)
        per_game_records.map_standard_levels(self, game_id)
        return {
            row["name"]: json.loads(row["definition"])
            for row in sorted(
                self.records.rows("dictionary", game_id=game_id), key=lambda row: row["name"]
            )
        }
