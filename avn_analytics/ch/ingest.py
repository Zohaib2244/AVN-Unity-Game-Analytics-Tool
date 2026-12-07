"""Select the ingest destination during the events migration."""

import logging
import time
from collections import defaultdict
from contextlib import ExitStack
from datetime import date
from threading import Lock

from fastapi import HTTPException

from ..models import Batch, timestamp
from ..storage import Storage, full_event, received_event
from . import connect
from .events import insert_events

logger = logging.getLogger(__name__)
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


class EventIngest:
    def __init__(self, storage: Storage, connections: ExitStack):
        self.storage = storage
        self.mode = storage.settings.events_store
        self.connections = connections
        self.clickhouse = None
        self.connect_lock = Lock()
        self.retry_at = 0.0
        self.log_lock = Lock()
        self.last_warning = float("-inf")

    def _connection(self):
        # Lazy so an outage at startup still allows dual writes to fall back to SQLite,
        # or lets ClickHouse-only ingest answer with the SDK's retryable HTTP status.
        if self.clickhouse is None:
            with self.connect_lock:
                if self.clickhouse is None:
                    if time.monotonic() < self.retry_at:
                        raise RuntimeError("ClickHouse connection retry pending")
                    try:
                        self.clickhouse = self.connections.enter_context(
                            connect(self.storage.settings)
                        )
                        if self.clickhouse is None:
                            raise RuntimeError("AVN_CLICKHOUSE_URL is missing")
                    except Exception:
                        self.retry_at = time.monotonic() + 5
                        raise
        return self.clickhouse

    def _warn(self, error):
        with self.log_lock:
            now = time.monotonic()
            if now - self.last_warning >= 60:
                self.last_warning = now
                logger.warning(
                    "ClickHouse ingest write failed (%s, code %s)",
                    type(error).__name__,
                    getattr(error, "code", None),
                )

    def write(self, game_id: str, batch: Batch, country: str | None, delivery: str | None):
        if self.mode == "sqlite":
            return self.storage.ingest(game_id, batch, country, delivery)

        mirrored = []
        if self.mode == "both":
            answer = self.storage.ingest(game_id, batch, country, delivery, mirror_rows=mirrored)
            server_ts = answer["server_ts"]
        else:
            server_ts = timestamp()

        try:
            clickhouse = self._connection()
            if self.mode == "both":
                envelopes = [full_event(row) for row in mirrored]
            else:
                envelopes = [
                    received_event(event, server_ts, country, delivery) for event in batch.resolved
                ]
            new_ids = insert_events(clickhouse, game_id, envelopes, asynchronous=True)
            accepted = len(new_ids)
            tally = defaultdict(lambda: [0, 0])
            for event in batch.resolved:
                counts = tally[(event.platform, event.app_version)]
                event_id = str(event.event_id)
                counts[0 if event_id in new_ids else 1] += 1
                new_ids.discard(event_id)
            day = date.fromisoformat(server_ts[:10])
            clickhouse.writer.insert(
                "ingest_tally",
                [
                    (game_id, day, platform, version, delivery or "", stored, duplicates, 0)
                    for (platform, version), (stored, duplicates) in tally.items()
                ],
                column_names=_TALLY_COLUMNS,
                settings={"async_insert": 0},
            )
        except Exception as error:
            self._warn(error)
            if self.mode == "clickhouse":
                raise HTTPException(
                    503, "Storage temporarily unavailable", headers={"Retry-After": "5"}
                ) from None
        if self.mode == "both":
            return answer
        return {
            "accepted": accepted,
            "duplicates": len(batch.resolved) - accepted,
            "server_ts": server_ts,
        }

    def record_rejected(self, game_id, platform, version, delivery):
        if self.mode != "clickhouse":
            self.storage.record_rejected(game_id, platform, version, delivery)
        if self.mode != "sqlite":
            try:
                day = date.fromisoformat(timestamp()[:10])
                self._connection().writer.insert(
                    "ingest_tally",
                    [
                        (
                            game_id,
                            day,
                            platform or "unknown",
                            version or "unknown",
                            delivery or "",
                            0,
                            0,
                            1,
                        )
                    ],
                    column_names=_TALLY_COLUMNS,
                    settings={"async_insert": 0},
                )
            except Exception as error:
                self._warn(error)
