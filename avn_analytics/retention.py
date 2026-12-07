"""Archive and retire old events in bounded worker turns."""

import json
import logging
import sqlite3
import time
import zlib
from datetime import UTC, datetime, timedelta

from . import analytics, event_archive, summaries
from .analytics import RestoreRequired as RestoreRequired
from .models import timestamp

log = logging.getLogger(__name__)

PART_ROWS = 2048
PART_BYTES = 8 * 1024 * 1024
INITIAL_DELETE_ROWS = 32
MAX_DELETE_ROWS = 256
TARGET_SECONDS = 0.25
WRITE_SECONDS = 0.45
VACUUM_PAGES = 16
DEDUP_DAYS = 90
SESSION_GRACE_DAYS = 7
CLOCK_MARGIN = timedelta(days=1)

GAME_SCHEMA = """
CREATE TABLE IF NOT EXISTS retention_events (
    event_id TEXT PRIMARY KEY, expires_at TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS retention_parts (
    checksum TEXT PRIMARY KEY, month TEXT NOT NULL, row_count INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    min_client TEXT NOT NULL, max_client TEXT NOT NULL,
    min_server TEXT NOT NULL, max_server TEXT NOT NULL,
    pending_ids TEXT
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS retention_pending ON retention_parts((1))
    WHERE deleted < row_count;
CREATE TABLE IF NOT EXISTS retention_part_players (
    player TEXT, checksum TEXT, PRIMARY KEY(player, checksum)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS retention_session_facts (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, player, session_id,
    client_ts TEXT NOT NULL, server_ts TEXT NOT NULL, client_us NOT NULL,
    name TEXT NOT NULL, seq, params,
    app_version, build, country, platform, environment, delivery
);
CREATE INDEX IF NOT EXISTS retention_session ON retention_session_facts(session_id);
CREATE INDEX IF NOT EXISTS retention_session_received ON retention_session_facts(server_ts);
CREATE TABLE IF NOT EXISTS retention_packed_sessions (
    id INTEGER PRIMARY KEY, session_id, min_client TEXT, max_client TEXT, data BLOB
);
CREATE INDEX IF NOT EXISTS retention_packed_session ON retention_packed_sessions(session_id);
"""

DEDUP_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS retention_ignore_duplicate BEFORE INSERT ON events
WHEN EXISTS (SELECT 1 FROM retention_events WHERE event_id=new.event_id)
BEGIN
    SELECT RAISE(IGNORE);
END
"""

REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS retention_settings (
    game_id TEXT PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    days INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS retention_status (
    game_id TEXT PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    last_month TEXT, rows_deleted INTEGER NOT NULL DEFAULT 0, reason TEXT, history_from TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS retention_problems (
    game_id TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(game_id, kind)
) WITHOUT ROWID;
"""


def install_registry(connection):
    for statement in analytics._statements(REGISTRY_SCHEMA):
        connection.execute(statement)
    if "history_from" not in {
        row[1] for row in connection.execute("PRAGMA table_info(retention_status)")
    }:
        connection.execute("ALTER TABLE retention_status ADD COLUMN history_from TEXT")


RESTORE_REQUIRED = (
    "Archived events are required to rebuild this game. Restore the archived events and "
    "their original facts (or restore a full backup) before rebuilding."
)


def busy(error):
    """SQLite contention or a stop request: give up this turn and try again later."""
    message = str(error)
    return "interrupted" in message or "locked" in message or "busy" in message


def _registry(storage):
    path = storage.root / "registry.sqlite3"
    if storage.settings.records_store == "clickhouse":
        return storage.connect(path, foreign_keys=False)
    return storage.connect(path)


def record_problem(storage, game_id, kind, reason):
    try:
        with _registry(storage) as connection:
            if reason is None:
                connection.execute(
                    "DELETE FROM retention_problems WHERE game_id=? AND kind=?", (game_id, kind)
                )
            else:
                changed = connection.execute(
                    """INSERT INTO retention_problems VALUES (?, ?, ?)
                       ON CONFLICT(game_id,kind) DO UPDATE SET reason=excluded.reason
                       WHERE reason<>excluded.reason""",
                    (game_id, kind, reason),
                ).rowcount
                if changed and kind != "summary_rebuild" and reason != "Loading archived facts":
                    log.warning("Retention for game %s (%s): %s", game_id, kind, reason)
    except sqlite3.OperationalError:
        log.debug("Retention status for %s will be retried", game_id)


def install_game(connection):
    connection.executescript(GAME_SCHEMA)
    analytics._begin(connection)
    for table, column, declaration in (
        ("retention_events", "expires_at", "TEXT"),
        ("retention_session_facts", "delivery", "TEXT"),
        ("retention_parts", "verified_at", "TEXT"),
        ("retention_parts", "verified_bytes", "INTEGER"),
        ("retention_parts", "proof", "TEXT"),
        ("retention_parts", "sealed", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS retention_expiry ON retention_events(expires_at)"
    )
    index = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='retention_pending'"
    ).fetchone()
    if "sealed" not in index[0]:
        connection.execute("DROP INDEX retention_pending")
        connection.execute(
            "CREATE UNIQUE INDEX retention_pending ON retention_parts((1))"
            " WHERE sealed=0 AND deleted < row_count"
        )


def unpack(value):
    return zlib.decompress(value).decode()


def _trim_replay(connection, cutoff, now):
    """Bound the hot replay rows and age out duplicate keys in short turns."""
    limit = MAX_DELETE_ROWS
    removed = connection.execute(
        """DELETE FROM retention_events WHERE event_id IN (
               SELECT event_id FROM retention_events WHERE expires_at<=?
               ORDER BY expires_at LIMIT ?
           )""",
        (timestamp(now), limit),
    ).rowcount
    # Existing installations did not record expiration. Allow a full grace horizon on upgrade.
    initialized = connection.execute(
        """UPDATE retention_events SET expires_at=? WHERE event_id IN (
               SELECT event_id FROM retention_events WHERE expires_at IS NULL LIMIT ?
           )""",
        (timestamp(now + timedelta(days=DEDUP_DAYS)), limit),
    ).rowcount
    if removed or initialized:
        return True
    stale = timestamp(cutoff - timedelta(days=SESSION_GRACE_DAYS))
    anchor = connection.execute(
        """SELECT p.id, p.session_id FROM retention_session_facts AS p
           WHERE p.server_ts < ? AND NOT EXISTS (
               SELECT 1 FROM activity_sessions AS s WHERE s.session_id=p.session_id
               AND s.received >= ?
           )
           ORDER BY p.server_ts LIMIT 1""",
        (stale, stale),
    ).fetchone()
    if anchor is None:
        return False
    rows = connection.execute(
        """SELECT * FROM retention_session_facts WHERE session_id IS ? AND server_ts < ?
           ORDER BY id LIMIT ?""",
        (anchor["session_id"], stale, limit),
    ).fetchall()
    data = zlib.compress(json.dumps([tuple(row) for row in rows]).encode())
    connection.execute(
        "INSERT INTO retention_packed_sessions VALUES (?, ?, ?, ?, ?)",
        (
            anchor["id"],
            anchor["session_id"],
            min(row["client_ts"] for row in rows),
            max(row["client_ts"] for row in rows),
            data,
        ),
    )
    connection.executemany(
        "DELETE FROM retention_session_facts WHERE id=?", ((row["id"],) for row in rows)
    )
    return True


def days(settings, override):
    return settings.raw_retention_days if override is None else override


def override(storage, game_id):
    with _registry(storage) as connection:
        row = connection.execute(
            "SELECT days FROM retention_settings WHERE game_id=?", (game_id,)
        ).fetchone()
    return row[0] if row else None


def set_override(storage, game_id, value):
    with _registry(storage) as connection:
        if value is None:
            connection.execute("DELETE FROM retention_settings WHERE game_id=?", (game_id,))
        else:
            connection.execute(
                "INSERT INTO retention_settings VALUES (?, ?)"
                " ON CONFLICT(game_id) DO UPDATE SET days=excluded.days",
                (game_id, value),
            )


def directory_problem(storage):
    directory = storage.settings.archive_dir
    now = time.monotonic()
    cached = getattr(storage, "_archive_probe", None)
    if cached is not None and cached[0] == directory and now - cached[1] < 60:
        return cached[2]
    reason = None
    try:
        with event_archive.call(storage, "probe", seconds=2):
            pass
    except (OSError, event_archive.ArchiveError) as error:
        reason = (
            str(error)
            if isinstance(error, event_archive.ArchiveError)
            else "Archive directory is inaccessible"
        )
    storage._archive_probe = directory, now, reason
    return reason


def _record(storage, game_id, reason, stats=None):
    with _registry(storage) as connection:
        old = connection.execute(
            "SELECT last_month, rows_deleted, reason, history_from FROM retention_status"
            " WHERE game_id=?",
            (game_id,),
        ).fetchone()
        month, deleted, boundary = (
            stats
            if stats is not None
            else (
                (old["last_month"], old["rows_deleted"], old["history_from"])
                if old
                else (None, 0, None)
            )
        )
        if (month, deleted, reason, boundary) == (tuple(old) if old else (None, 0, None, None)):
            return
        if reason is not None and (old is None or old["reason"] != reason):
            log.warning("Raw retention paused for game %s: %s", game_id, reason)
        connection.execute(
            """INSERT INTO retention_status VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(game_id) DO UPDATE SET last_month=excluded.last_month,
                 rows_deleted=excluded.rows_deleted, reason=excluded.reason,
                 history_from=excluded.history_from""",
            (game_id, month, deleted, reason, boundary),
        )


def _pending(connection):
    return connection.execute(
        "SELECT * FROM retention_parts WHERE sealed=0 AND deleted < row_count"
    ).fetchone()


def _eligible(connection):
    from .archive_rebuild import active

    ready, layout, irregular = analytics.facts_state(connection)
    if (
        not ready
        or layout != analytics.SCHEMA_VERSION
        or irregular
        or analytics.migrating(connection)
        or active(connection)
    ):
        return None
    cursors = [module.SUMMARY.current(connection) for module in summaries.registered()]
    return min(cursors) if None not in cursors else None


def _candidates(connection, cutoff, through):
    """Seek the oldest receive time, then look at one small rowid window."""
    from .storage import full_event

    oldest = connection.execute("SELECT min(server_ts) FROM events").fetchone()[0]
    if oldest is None or oldest >= cutoff:
        return None, []
    first = connection.execute(
        "SELECT min(rowid) FROM events WHERE server_ts=?", (oldest,)
    ).fetchone()[0]
    if first is None:
        return None, []
    month = oldest[:7]
    rows = connection.execute(
        """SELECT f.id, e.event_id, e.name, e.client_ts, e.server_ts, e.payload
           FROM events AS e CROSS JOIN analytics_facts AS f ON f.event_id=e.event_id
           WHERE e.rowid>=? AND e.rowid<? AND e.server_ts>=? AND e.server_ts<=?
             AND e.server_ts<? AND f.id<=?
           ORDER BY e.rowid""",
        (
            first,
            first + PART_ROWS,
            month,
            month + "-31T23:59:59.999999+00:00",
            cutoff,
            through,
        ),
    )
    records = []
    size = 0
    for row in rows:
        payload = event_archive.encode(full_event(row))
        size += len(payload)
        if records and size > PART_BYTES:
            break
        records.append((row["id"], payload))
    return month, records


def _protect_sessions(connection, marks, ids):
    from .session_state import WATCHED_SQL

    connection.execute(
        f"""INSERT INTO retention_session_facts
            SELECT id, event_id, player, session_id, client_ts, server_ts, client_us,
                   CASE WHEN name IN ({WATCHED_SQL}) THEN name ELSE '' END,
                   json_extract(params, '$.seq'),
                   CASE WHEN name IN ({WATCHED_SQL}) THEN params END,
                   app_version, build, country, platform, environment,
                   (SELECT json_extract(payload, '$.delivery') FROM events
                    WHERE events.event_id=analytics_facts.event_id)
            FROM analytics_facts WHERE event_id IN ({marks})
              AND (player IS NULL OR session_id IS NOT NULL OR EXISTS (
                  SELECT 1 FROM events WHERE events.event_id=analytics_facts.event_id
                  AND json_extract(payload, '$.delivery') IS NOT NULL
              ))""",
        ids,
    )


def _delete(connection, part, records, cutoff, proof=None, *, written=None):
    """Commit one verified prefix with its deduplication keys, replay inputs and catalog."""
    from . import level_rows
    from .storage import full_event

    events = [(fact_id, json.loads(payload), payload) for fact_id, payload in records]
    deadline = time.monotonic() + WRITE_SECONDS
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 250)
    connection.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    try:
        current = _pending(connection)
        if current is None or (current["checksum"], current["deleted"]) != (
            part["checksum"],
            part["deleted"],
        ):
            return 0, 0
        through = _eligible(connection)
        if through is None or any(fact_id > through for fact_id, _, _ in events):
            return 0, 0
        ids = [event["event_id"] for _, event, _ in events]
        marks = ",".join("?" * len(ids))
        found = {
            row["id"]: event_archive.encode(full_event(row))
            for row in connection.execute(
                f"""SELECT f.id, e.event_id, e.name, e.client_ts, e.server_ts, e.payload
                    FROM events AS e CROSS JOIN analytics_facts AS f ON f.event_id=e.event_id
                    WHERE e.event_id IN ({marks}) AND e.server_ts<?""",
                (*ids, cutoff),
            )
        }
        if any(found.get(fact_id) != payload for fact_id, _, payload in events):
            raise PendingChanged("Events changed after archival")
        _protect_sessions(connection, marks, ids)
        level_rows.keep_archived_keys(connection, marks, ids)
        expires = timestamp((written or datetime.now(UTC)) + timedelta(days=DEDUP_DAYS))
        connection.executemany(
            "INSERT INTO retention_events VALUES (?, ?)",
            (
                (
                    event["event_id"],
                    # From when the key is written, so a window of 90+ days still dedups.
                    expires,
                )
                for _, event, _ in events
            ),
        )
        connection.execute(f"DELETE FROM events WHERE event_id IN ({marks})", ids)
        analytics.delete_facts(connection, f"event_id IN ({marks})", ids)
        # Ordinary deletes still mark every summary stale. This transaction proved every row
        # was already counted and preserves the inputs for replay, so restore their usable flag.
        for module in summaries.registered():
            module.SUMMARY._set(connection, stale=0)
        previous = analytics.archived_fact_id(connection)
        if not previous:
            analytics.preserve_fact_ids(connection)
            connection.execute(DEDUP_TRIGGER)
        analytics._set(
            connection,
            archived_fact_id=max(previous, max(fact_id for fact_id, _, _ in events)),
            archive_rows_deleted=int(_stat(connection, "archive_rows_deleted") or 0) + len(ids),
            last_archive_month=max(_stat(connection, "last_archive_month") or "", part["month"]),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO retention_part_players VALUES (?, ?)",
            (
                (player, part["checksum"])
                for _, event, _ in events
                if (
                    player := event.get("user_id", None)
                    if event.get("user_id") is not None
                    else event.get("device_id")
                )
                is not None
            ),
        )
        if proof:
            connection.execute(
                "UPDATE retention_parts SET proof=?, verified_at=?, verified_bytes=?"
                " WHERE checksum=?",
                (json.dumps(proof), timestamp(), proof["signature"][2], part["checksum"]),
            )
        connection.execute(
            """UPDATE retention_parts SET deleted=deleted+:count,
                   proof=CASE WHEN deleted+:count=row_count THEN NULL ELSE proof END,
                   pending_ids=CASE WHEN deleted+:count=row_count THEN NULL ELSE pending_ids END
               WHERE checksum=:checksum""",
            {"count": len(ids), "checksum": part["checksum"]},
        )
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("interrupted")
        connection.commit()
        return len(ids), time.monotonic() - began
    finally:
        connection.set_progress_handler(None, 0)
        if connection.in_transaction:
            connection.rollback()


def _plan(month, records):
    events = [json.loads(payload) for _, payload in records]
    client = [event["client_ts"] for event in events]
    server = [event["server_ts"] for event in events]
    return (
        event_archive.digest(records),
        month,
        len(events),
        min(client),
        max(client),
        min(server),
        max(server),
        json.dumps([fact_id for fact_id, _ in records]),
    )


def _register(connection, plan):
    connection.execute(
        """INSERT INTO retention_parts
           (checksum, month, row_count, min_client, max_client, min_server, max_server, pending_ids)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        plan,
    )


class PendingChanged(event_archive.ArchiveError):
    pass


def _discard(connection, part, *, untouched_only=False):
    if part["deleted"]:
        if untouched_only:
            raise ValueError("Cannot discard a part that contains deleted events")
        connection.execute(
            "UPDATE retention_parts SET sealed=1, pending_ids=NULL, proof=NULL"
            " WHERE checksum=? AND deleted=?",
            (part["checksum"], part["deleted"]),
        )
    else:
        connection.execute(
            "DELETE FROM retention_parts WHERE checksum=? AND deleted=0", (part["checksum"],)
        )


def discard_pending(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        part = _pending(connection)
        if part is None:
            return False
        _discard(connection, part, untouched_only=True)
        return True


def seal_damaged_pending(storage, game_id):
    """Owner action for a pending part damaged after some deletions.

    The deleted prefix is kept only in the damaged file, so it is recorded as lost; the part
    is sealed at its committed prefix and the rows still in SQLite are planned again.
    """
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        part = _pending(connection)
        if part is None or not part["deleted"]:
            return None
        _discard(connection, part)
        connection.commit()
    lost = (
        f"{part['checksum'][:12]}: {part['deleted']} archived events from {part['month']}"
        " are only in a damaged part; the rest were planned again"
    )
    record_problem(storage, game_id, "lost_part", lost)
    record_problem(storage, game_id, "damaged_part", None)
    return {"checksum": part["checksum"], "lost": part["deleted"]}


def _live_records(connection, ids):
    from .storage import full_event

    return [
        (row["id"], event_archive.encode(full_event(row)))
        for row in connection.execute(
            """SELECT f.id, e.event_id, e.name, e.client_ts, e.server_ts, e.payload
               FROM json_each(?) AS pending
               CROSS JOIN analytics_facts AS f ON f.id=pending.value
               CROSS JOIN events AS e ON e.event_id=f.event_id ORDER BY pending.key""",
            (json.dumps(ids),),
        )
    ]


def _recover_records(connection, part):
    if part["deleted"]:
        raise event_archive.ArchiveDamaged("An archive part is missing after events were deleted")
    records = _live_records(connection, json.loads(part["pending_ids"]))
    if len(records) != part["row_count"] or event_archive.digest(records) != part["checksum"]:
        raise PendingChanged("Pending archive source changed")
    return records


def _stat(connection, key):
    row = connection.execute("SELECT value FROM analytics_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _stats(connection):
    from . import history

    bounds = history.boundaries(connection)
    return (
        _stat(connection, "last_archive_month"),
        int(_stat(connection, "archive_rows_deleted") or 0),
        bounds[0] if bounds else None,
    )


def _vacuum_step(connection):
    if connection.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
        return False
    free = connection.execute("PRAGMA freelist_count").fetchone()[0]
    pages = connection.execute("PRAGMA page_count").fetchone()[0]
    if free < max(64, pages // 100 + 1):
        return False
    if free:
        deadline = time.monotonic() + WRITE_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        try:
            connection.execute(f"PRAGMA incremental_vacuum({VACUUM_PAGES})").fetchall()
        except sqlite3.OperationalError as error:
            if "interrupted" not in str(error) and "locked" not in str(error):
                raise
            return False
        finally:
            connection.set_progress_handler(None, 0)
    return bool(free)


def _prepare(storage, game_id, part, records, limit, interrupt):
    saved = json.loads(part["proof"]) if part["proof"] else None

    def verify(records):
        with event_archive.call(
            storage,
            "prepare",
            seconds=event_archive.PREPARE_SECONDS,
            game_id=game_id,
            part=part,
            records=records,
            limit=limit,
            proof=saved,
            interrupt=interrupt,
        ) as result:
            return json.load(result)

    reply = verify(records)
    if reply.get("needs_records"):
        with storage.connect(storage.game_path(game_id), timeout=0.1) as connection:
            connection.set_progress_handler(interrupt, 1000)
            records = _recover_records(connection, part)
        reply = verify(records)
    if not reply.get("unchanged"):
        if reply.get("needs_records"):
            raise event_archive.ArchiveDamaged("Verified archive part is missing")
        return reply["records"], reply["proof"]

    first = part["deleted"]
    last = min(first + limit, part["row_count"])
    ids = json.loads(part["pending_ids"])[first:last]
    with storage.connect(storage.game_path(game_id), timeout=0.1) as connection:
        selected = _live_records(connection, ids)
    hashes = [event_archive.digest([record]) for record in selected]
    if hashes != saved["hashes"][first:last]:
        raise PendingChanged("Pending archive source changed")
    return selected, None


def maintenance(storage, game_id, now, kept):
    if not kept:
        return False
    try:
        with storage.connect(storage.game_path(game_id), timeout=0.1) as connection:
            if not analytics.archived_fact_id(connection):
                return False
            connection.execute("BEGIN IMMEDIATE")
            deadline = time.monotonic() + WRITE_SECONDS
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 250)
            try:
                trusted = _safe_now(connection, now)
                return _trim_replay(connection, trusted - timedelta(days=kept), trusted)
            except sqlite3.OperationalError:
                connection.rollback()
                raise
            finally:
                connection.set_progress_handler(None, 0)
    except sqlite3.OperationalError as error:
        if not busy(error):
            raise
        return False


def _safe_now(connection, now):
    newest = connection.execute("SELECT max(server_ts) FROM events").fetchone()[0]
    if not newest:
        return now
    try:
        received = datetime.fromisoformat(newest)
        return received + CLOCK_MARGIN if now - received > CLOCK_MARGIN else now
    except (ValueError, TypeError):
        # Irregular facts cannot enter retention; eligibility explains the pause.
        return now


def _try_status(storage, game_id, reason, stats=None):
    try:
        _record(storage, game_id, reason, stats)
    except sqlite3.OperationalError:
        log.debug("Retention status for %s will be retried", game_id)


def step(storage, game_id, now, *, interrupt, limit=INITIAL_DELETE_ROWS, keep_days=None):
    """Return (worked, next delete window). The worker yields between calls."""
    if keep_days is None:
        try:
            keep_days = days(storage.settings, override(storage, game_id))
        except sqlite3.OperationalError:
            return False, limit
    if not keep_days:
        return False, limit
    if not storage.settings.archive_dir:
        _try_status(storage, game_id, "AVN_ARCHIVE_DIR is unset")
        return False, limit
    path = storage.game_path(game_id)

    worked, stats, reason = False, None, None
    try:
        with storage.connect(path, timeout=0.1) as connection:
            connection.isolation_level = None
            connection.set_progress_handler(interrupt, 1000)
            safe_now = _safe_now(connection, now)
            cutoff_moment = safe_now - timedelta(days=keep_days)
            cutoff = timestamp(cutoff_moment)
            part, records = _pending(connection), None
            through = _eligible(connection)
            if part is not None and through is not None and part["max_server"] >= cutoff:
                connection.execute("BEGIN IMMEDIATE")
                _discard(connection, part)
                connection.commit()
                part = None
            if through is None:
                reason = "Waiting for usable facts and summaries"
            elif part is None:
                month, records = _candidates(connection, cutoff, through)
                if month and not records:
                    # A small summary backlog otherwise falls below the usual worker cutoff.
                    for module in summaries.registered():
                        if module.SUMMARY.current(connection) == through:
                            if module.SUMMARY.catch_up(
                                connection, max_rows=PART_ROWS, threshold=0, stop=interrupt
                            ):
                                return True, limit
                    reason = "Waiting for facts to reach the summary cursors"
                elif not month and analytics.archived_fact_id(connection):
                    worked = _vacuum_step(connection)
            stats = _stats(connection)
        if records and not interrupt():
            with event_archive.call(storage, "probe_write", interrupt=interrupt):
                pass
            plan = _plan(month, records)
            with storage.connect(path, timeout=0.1) as connection:
                connection.execute("BEGIN IMMEDIATE")
                part = _pending(connection)
                if part is None:
                    _register(connection, plan)
                    part = _pending(connection)
                else:
                    records = None  # Another worker planned this game's part first.
        if part is not None and through is not None and not interrupt():
            selected, proof = _prepare(storage, game_id, dict(part), records, limit, interrupt)
            if any(json.loads(payload)["server_ts"] >= cutoff for _, payload in selected):
                reason = "Pending archive contains events still inside the retention window"
            elif not interrupt() and keep_days == days(
                storage.settings, override(storage, game_id)
            ):
                with storage.connect(path, timeout=0.1) as connection:
                    connection.isolation_level = None
                    removed, elapsed = _delete(
                        connection, part, selected, cutoff, proof, written=safe_now
                    )
                    worked = bool(removed)
                    if worked:
                        storage._archive_probe = None
                        limit = min(
                            MAX_DELETE_ROWS,
                            max(1, int(limit * min(2, TARGET_SECONDS / max(elapsed, 0.001)))),
                        )
                        stats = _stats(connection)
                        if not interrupt():
                            _vacuum_step(connection)
    except sqlite3.OperationalError as error:
        if busy(error):
            return False, max(1, limit // 2)
        raise
    except PendingChanged:
        with storage.connect(path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            _discard(connection, part)
        return True, limit
    except (OSError, event_archive.ArchiveError) as error:
        if isinstance(error, event_archive.ArchiveDamaged):
            checksum = part["checksum"][:12] if part is not None else "unknown"
            record_problem(storage, game_id, "damaged_part", f"{checksum}: {error}")
        reason = (
            str(error)
            if isinstance(error, event_archive.ArchiveError)
            else ("Archive directory or file is unavailable for writing")
        )
    _try_status(storage, game_id, reason, stats)
    return worked, limit
