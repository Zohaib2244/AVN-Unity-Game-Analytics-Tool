"""Best-effort, admin-only usage analytics in the registry."""

import contextvars
import json
import logging
import threading
import time
from calendar import monthrange
from collections import Counter, deque
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

from starlette.datastructures import QueryParams

from . import readbudget
from .ch import usage_records
from .models import Filters, timestamp

logger = logging.getLogger(__name__)

FLUSH_SECONDS = 5
FLUSH_BATCH = 5000
ROLLUP_BATCH = 1000
BUFFER_LIMIT = 20_000
RANK = {
    name: rank
    for rank, name in enumerate(("unknown", "registry", "cache", "summary", "facts", "raw"))
}
QUERY_FILTERS = frozenset(
    """
    env not_env version not_version build not_build country not_country platform not_platform
    source campaign no_install_record paid_installs player_group segment segments
    search conditions rules state include_test_data
""".split()
)
BODY_FILTERS = frozenset(Filters.model_fields) | QUERY_FILTERS
SEGMENT_FILTERS = {
    "segment",
    "segments",
    "player_group",
    "source",
    "campaign",
    "no_install_record",
    "paid_installs",
}
LIMIT_MESSAGES = (
    "Too many events",
    "Too many session starts",
    "Too much player history",
    "Too many players",
    "Too many attempts",
    "Too many calls",
    "Too many tool calls",
    "Analytics is busy",
)
# The website sends this on reads it repeats by itself (polling, focus refetches). They are
# recorded as surface "background": kept apart from use, still in speed and failures.
BACKGROUND_HEADER = b"x-avn-background"
BACKGROUND = "background"
# Reads a page makes for every item of a list or on every page load, whatever the client sends:
# they say nothing about what a person chose to look at (rules R7.2).
ALWAYS_BACKGROUND = frozenset(
    {
        "/v1/me",
        "/v1/health/live",
        "/v1/games/{game_id}/health/live",
        "/v1/games/{game_id}/icon",
    }
)
_current = contextvars.ContextVar("avn_usage_call", default=None)


class Call:
    """Shared by reference with the synchronous worker that handles the request."""

    def __init__(self):
        self.actor = ""
        self.game_id = ""
        self.what = None
        self.outcome = None
        self.source = "unknown"
        self.fallback = "unknown"
        self.rows_read = None  # SQLite VM steps of a budgeted read (readbudget.steps)
        self.shape = {"range_days": None, "filters": [], "has_segment": False, "search": "none"}

    def read_source(self):
        if self.source in ("unknown", "registry") and self.fallback != "unknown":
            return self.fallback
        return self.source


def mark(source, *, inferred=False):
    """Mark the heaviest read source; inferred choices yield to paths that actually ran."""
    call = _current.get()
    if call is None:
        return
    field = "fallback" if inferred else "source"
    if RANK[source] > RANK[getattr(call, field)]:
        setattr(call, field, source)


def note(*, actor=None, game_id=None, what=None, outcome=None, shape=None):
    call = _current.get()
    if call is None:
        return
    if actor is not None:
        call.actor = actor
    if game_id is not None:
        call.game_id = game_id
    if what is not None:
        call.what = what
    if outcome is not None:
        call.outcome = outcome
    if shape:
        names = set(call.shape.get("filters", [])) | set(shape.get("filters", []))
        call.shape.update({key: value for key, value in shape.items() if value is not None})
        call.shape["filters"] = sorted(names)
        call.shape["has_segment"] = bool(SEGMENT_FILTERS & names)
        call.shape["search"] = "text" if "search" in names else "none"


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _range_days(values, default_period):
    start, end = _date(values.get("start")), _date(values.get("end"))
    if start and end and start <= end:
        return (end - start).days + 1
    if default_period is None:
        return None
    selected = _date(values.get("date"))
    if not selected:
        return None
    period = values.get("period", default_period)
    if period == "custom":
        end = _date(values.get("end_date"))
        return (end - selected).days + 1 if end and selected <= end else None
    return {"day": 1, "week": 7, "month": monthrange(selected.year, selected.month)[1]}.get(period)


def _filled(value):
    return value not in (None, "", [], {}, False)


def _shape(values, allowed, *, default_period=None):
    filters = sorted(name for name in allowed if _filled(values.get(name)))
    return {
        "range_days": _range_days(values, default_period),
        "filters": filters,
        "has_segment": bool(SEGMENT_FILTERS.intersection(filters)),
        "search": "text" if "search" in filters else "none",
    }


def query_shape(params, default_period=None):
    return _shape(params, QUERY_FILTERS, default_period=default_period)


def argument_shape(arguments):
    if not isinstance(arguments, dict):
        return {}
    filters = arguments.get("filters")
    return _shape({**(filters if isinstance(filters, dict) else {}), **arguments}, BODY_FILTERS)


def outcome_for(status=200, detail=""):
    if status in (408, 504) or isinstance(detail, str) and detail.startswith("This took too long"):
        return "timeout"
    if status == 429 or isinstance(detail, str) and detail.startswith(LIMIT_MESSAGES):
        return "too_many"
    return "error" if status >= 400 else "ok"


def _midnight(day):
    return timestamp(datetime.combine(day, datetime.min.time(), UTC))


def _p95(frequencies):
    """Nearest-rank percentile from {milliseconds: frequency}."""
    target = (95 * sum(frequencies.values()) + 99) // 100
    for ms, count in sorted(frequencies.items()):
        target -= count
        if target <= 0:
            return ms
    return 0


class UsageLog:
    def __init__(self, storage):
        self.storage = storage
        self.registry = storage.root / "registry.sqlite3"
        self._buffer = deque(maxlen=BUFFER_LIMIT)
        self._lock = threading.Lock()
        self._ready = False
        self._warned = False

    def complain(self, operation, error):
        if not self._warned:
            self._warned = True
            logger.warning("Usage log could not %s (%s)", operation, type(error).__name__)

    def record(self, surface, call, *, what, ms, outcome):
        row = (
            timestamp(),
            surface,
            call.actor,
            call.game_id,
            what,
            json.dumps(call.shape, separators=(",", ":")),
            max(0, round(ms)),
            call.outcome or outcome,
            call.read_source(),
            call.rows_read,
        )
        with self._lock:
            self._buffer.append(row)

    def initialize(self):
        if self._ready or self.storage.records:
            return
        with self.storage.connect(self.registry) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS usage_log (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    surface TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    game_id TEXT NOT NULL,
                    what TEXT NOT NULL,
                    shape TEXT NOT NULL,
                    ms INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    source TEXT NOT NULL,
                    rows_read INTEGER
                );
                CREATE INDEX IF NOT EXISTS usage_log_at ON usage_log(at);
                CREATE TABLE IF NOT EXISTS usage_daily (
                    day TEXT NOT NULL,
                    game_id TEXT NOT NULL,
                    surface TEXT NOT NULL,
                    what TEXT NOT NULL,
                    source TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    total_ms INTEGER NOT NULL,
                    p95_ms INTEGER NOT NULL,
                    rows_read INTEGER,
                    pending_ms TEXT,
                    PRIMARY KEY (day, game_id, surface, what, source, outcome)
                );
                CREATE INDEX IF NOT EXISTS usage_daily_pending ON usage_daily(day)
                    WHERE pending_ms IS NOT NULL;
            """)
        self._ready = True

    def flush(self):
        with self._lock:
            batch = [self._buffer.popleft() for _ in range(min(FLUSH_BATCH, len(self._buffer)))]
        if not batch:
            return 0
        try:
            self.initialize()
            if records := self.storage.records:
                usage_records.flush(records, batch)
            else:
                with self.storage.connect(self.registry) as connection:
                    connection.execute("PRAGMA busy_timeout=250")
                    connection.executemany(
                        "INSERT INTO usage_log(at,surface,actor,game_id,what,shape,ms,"
                        "outcome,source,rows_read) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        batch,
                    )
        except Exception as error:
            self.complain("flush", error)
            return 0
        return len(batch)

    def drain(self):
        for _ in range((BUFFER_LIMIT + FLUSH_BATCH - 1) // FLUSH_BATCH):
            if not self.flush():
                break

    def maintain(self, now=None):
        """Move at most ROLLUP_BATCH expired rows atomically, retaining percentile inputs
        only until the last rows of that UTC day are folded in."""
        now = now or datetime.now(UTC)
        cutoff = timestamp(now - timedelta(days=self.storage.settings.usage_days))
        try:
            self.initialize()
            if records := self.storage.records:
                return usage_records.maintain(records, cutoff[:10])
            with self.storage.connect(self.registry) as connection:
                oldest = connection.execute(
                    "SELECT at FROM usage_log WHERE at<? ORDER BY at LIMIT 1",
                    (cutoff,),
                ).fetchone()
                pending = connection.execute(
                    "SELECT 1 FROM usage_daily WHERE day<? AND pending_ms IS NOT NULL LIMIT 1",
                    (cutoff[:10],),
                ).fetchone()
                if oldest is None and pending is None:
                    return 0
                connection.execute("PRAGMA busy_timeout=250")
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    "SELECT id, at, game_id, surface, what, source, outcome, ms, rows_read"
                    " FROM usage_log WHERE at<? ORDER BY at LIMIT ?",
                    (cutoff, ROLLUP_BATCH),
                ).fetchall()
                groups, steps = {}, {}
                for row in rows:
                    key = (row["at"][:10], *tuple(row)[2:7])
                    groups.setdefault(key, Counter())[row["ms"]] += 1
                    if row["rows_read"] is not None:
                        steps[key] = steps.get(key, 0) + row["rows_read"]
                for key, counts in groups.items():
                    self._roll_group(connection, key, counts, steps.get(key))
                connection.executemany(
                    "DELETE FROM usage_log WHERE id=?", ((row[0],) for row in rows)
                )
                oldest = connection.execute("SELECT min(at) FROM usage_log").fetchone()[0]
                # The histogram merges batches exactly. Once complete, only the daily totals stay.
                connection.execute(
                    "UPDATE usage_daily SET pending_ms=NULL WHERE day<? AND pending_ms IS NOT NULL",
                    (min(cutoff[:10], oldest[:10]) if oldest else cutoff[:10],),
                )
            return len(rows)
        except Exception as error:
            self.complain("roll up", error)
            return 0

    @staticmethod
    def _roll_group(connection, key, counts, rows_read):
        saved = connection.execute(
            "SELECT pending_ms, p95_ms FROM usage_daily"
            " WHERE (day,game_id,surface,what,source,outcome)=(?,?,?,?,?,?)",
            key,
        ).fetchone()
        count = sum(counts.values())
        duration = sum(ms * frequency for ms, frequency in counts.items())
        if saved and saved["pending_ms"]:
            counts.update({int(ms): n for ms, n in json.loads(saved["pending_ms"]).items()})
        percentile = _p95(counts)
        if saved and not saved["pending_ms"]:  # an older timestamp arrived after its day closed
            percentile = max(percentile, saved["p95_ms"])
        connection.execute(
            "INSERT INTO usage_daily(day,game_id,surface,what,source,outcome,count,total_ms,p95_ms,"
            " rows_read,pending_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET"
            " count=count+excluded.count,total_ms=total_ms+excluded.total_ms,"
            " p95_ms=excluded.p95_ms,pending_ms=excluded.pending_ms,"
            " rows_read=CASE WHEN rows_read IS NULL AND excluded.rows_read IS NULL THEN NULL"
            " ELSE ifnull(rows_read,0)+ifnull(excluded.rows_read,0) END",
            (
                *key,
                count,
                duration,
                percentile,
                rows_read,
                json.dumps(counts, separators=(",", ":")),
            ),
        )

    def step(self):
        self.flush()
        self.maintain()

    def report(self, days, *, now=None):
        self.initialize()
        now = now or datetime.now(UTC)
        today = now.date()
        since = _midnight(today - timedelta(days=days - 1))
        detailed_since = max(
            since, timestamp(now - timedelta(days=self.storage.settings.usage_days))
        )
        if records := self.storage.records:
            groups, daily, slow, actors = usage_records.read(
                records, since, detailed_since, BACKGROUND
            )
            names = {row["id"]: (row["name"], row["platform"]) for row in self.storage.list_games()}
            return _report(
                [*groups, *daily],
                daily,
                slow,
                actors,
                names,
                days=days,
                keep_days=self.storage.settings.usage_days,
            )
        with self.storage.connect(self.registry) as connection:
            connection.execute("BEGIN")
            groups = connection.execute(
                "SELECT game_id,surface,what,source,outcome,count(*) AS count,"
                " sum(ms) AS total_ms,sum(rows_read) AS rows_read"
                " FROM usage_log WHERE at>=? GROUP BY 1,2,3,4,5",
                (since,),
            ).fetchall()
            daily = connection.execute(
                "SELECT game_id,surface,what,source,outcome,count,total_ms,p95_ms,rows_read"
                " FROM usage_daily WHERE day>=?",
                (since[:10],),
            ).fetchall()
            slow = {
                tuple(row)[:3]: row["p95_ms"]
                for row in connection.execute(
                    "SELECT game_id,surface,what,min(ms) AS p95_ms FROM ("
                    " SELECT game_id,surface,what,ms,"
                    " cume_dist() OVER (PARTITION BY game_id,surface,what ORDER BY ms) AS rank"
                    " FROM usage_log WHERE at>=?) WHERE rank>=0.95 GROUP BY 1,2,3",
                    (since,),
                )
            }
            actors = [
                dict(row)
                for row in connection.execute(
                    "WITH ranked AS (SELECT actor,surface,what,"
                    " sum(count(*)) OVER (PARTITION BY actor,surface) AS count,"
                    " row_number() OVER (PARTITION BY actor,surface"
                    " ORDER BY count(*) DESC,what) AS rank"
                    " FROM usage_log WHERE at>=? AND surface<>? GROUP BY actor,surface,what)"
                    " SELECT actor,surface,what,count FROM ranked WHERE rank=1"
                    " ORDER BY count DESC,actor,surface LIMIT 30",
                    (detailed_since, BACKGROUND),
                )
            ]
            names = {
                row["id"]: (row["name"], row["platform"])
                for row in connection.execute("SELECT id,name,platform FROM games")
            }
        return _report(
            [*groups, *daily],
            daily,
            slow,
            actors,
            names,
            days=days,
            keep_days=self.storage.settings.usage_days,
        )


def _report(groups, daily, slow, actors, names, **period):
    counts = Counter()
    games, surfaces, tasks, reads = {}, {}, {}, {}

    def label(game):
        """The game's name and platform; the website words the platform."""
        return names.get(game, ("Removed game" if game else "Across games", ""))

    def add(table, key, row, **fields):
        item = table.setdefault(key, {**fields, "count": 0, "total_ms": 0})
        item["count"] += row["count"]
        item["total_ms"] += row["total_ms"]
        if row["rows_read"] is not None:
            item["rows_read"] = item.get("rows_read", 0) + row["rows_read"]
        return item

    background = 0
    for row in groups:
        game, surface, what = row["game_id"], row["surface"], row["what"]
        name, platform = label(game)
        if surface == BACKGROUND:
            background += row["count"]
        else:
            counts[row["outcome"]] += row["count"]
            add(games, game, row, game_id=game, name=name, platform=platform)
            add(surfaces, surface, row, surface=surface)
            add(tasks, (surface, what), row, surface=surface, what=what)
        read = add(
            reads,
            (game, surface, what),
            row,
            game_id=game,
            game=name,
            platform=platform,
            surface=surface,
            what=what,
        )
        field = {"facts": "facts", "raw": "raw"}.get(row["source"])
        if field:
            read[field] = read.get(field, 0) + row["count"]
        if row["outcome"] != "ok":
            failures = read.setdefault("failures", {})
            failures[row["outcome"]] = failures.get(row["outcome"], 0) + row["count"]

    for row in daily:
        key = row["game_id"], row["surface"], row["what"]
        item = reads[key]
        item["daily_p95_ms"] = max(item.get("daily_p95_ms", 0), row["p95_ms"])
    for key, p95_ms in slow.items():
        reads[key]["p95_ms"] = p95_ms

    def ranked(table, metric, limit=None):
        return sorted(
            (item for item in table.values() if metric(item) is not None),
            key=lambda item: -metric(item),
        )[:limit]

    return {
        **period,
        "totals": {
            "count": counts.total(),
            "failed": counts.total() - counts["ok"],
            "background": background,
        },
        "by_game": ranked(games, lambda item: item["count"]),
        "by_surface": ranked(surfaces, lambda item: item["count"]),
        "by_what": ranked(tasks, lambda item: item["count"]),
        "slowest": ranked(
            reads, lambda item: max(item.get("p95_ms", -1), item.get("daily_p95_ms", -1)), 30
        ),
        "failing": ranked(
            reads, lambda item: sum(item["failures"].values()) if "failures" in item else None, 30
        ),
        "reads_events": ranked(
            reads,
            lambda item: (
                item.get("facts", 0) + item.get("raw", 0)
                if "facts" in item or "raw" in item
                else None
            ),
            30,
        ),
        "actors": actors,
    }


def surface_of(scope):
    path, method = scope["path"], scope["method"]
    if method == "POST" and (path == "/mcp" or path.startswith("/mcp/")):
        return "mcp"
    if method == "GET" and path.startswith("/v1/") and path != "/v1/usage":
        surface = "export" if path.endswith("/export") else "page"
    elif method == "POST" and readbudget.is_read(scope):
        surface = "page"
    else:
        return None
    if surface == "page" and any(name == BACKGROUND_HEADER for name, _ in scope.get("headers", ())):
        return BACKGROUND
    return surface


class UsageMiddleware:
    """Record authenticated API reads by declared route or registered MCP tool."""

    def __init__(self, app, usage):
        self.app = app
        self.usage = usage

    async def __call__(self, scope, receive, send):
        surface = surface_of(scope) if scope["type"] == "http" else None
        if surface is None:
            await self.app(scope, receive, send)
            return
        call = Call()
        token = _current.set(call)
        began = time.perf_counter()
        status = 500
        body = bytearray()

        async def receiving():
            message = await receive()
            if surface in ("page", BACKGROUND) and message["type"] == "http.request":
                body.extend(message.get("body", b""))
            return message

        async def sending(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receiving, sending)
        except BaseException:
            status = 500
            raise
        finally:
            try:
                state = scope.get("state", {})
                principal = state.get("principal")
                route = getattr(scope.get("route"), "path", None)
                if route and (principal is not None or call.actor):
                    if principal is not None:
                        call.actor = principal.email or principal.source
                        call.game_id = state.get("usage_game_id", "")
                        params = QueryParams(scope.get("query_string", b""))
                        note(shape=query_shape(params, "day" if surface == "export" else "week"))
                        if body:
                            try:
                                note(shape=argument_shape(json.loads(body)))
                            except (ValueError, RecursionError):
                                pass
                    call.rows_read = readbudget.steps()
                    if surface == "page" and route in ALWAYS_BACKGROUND:
                        surface = BACKGROUND
                    self.usage.record(
                        surface,
                        call,
                        what=call.what or route,
                        ms=(time.perf_counter() - began) * 1000,
                        outcome=outcome_for(status),
                    )
            except Exception as error:
                self.usage.complain("record", error)
            finally:
                _current.reset(token)


@contextmanager
def nutbot_call(usage, principal, name, arguments):
    call = Call()
    call.actor = f"nutbot:{principal.email or principal.source}"
    token = _current.set(call)
    began = time.perf_counter()
    outcome = "error"
    try:
        try:
            note(shape=argument_shape(arguments))
        except Exception as error:
            usage.complain("record", error)
        yield
        outcome = "ok"
    finally:
        try:
            usage.record(
                "nutbot", call, what=name, ms=(time.perf_counter() - began) * 1000, outcome=outcome
            )
        except Exception as error:
            usage.complain("record", error)
        finally:
            _current.reset(token)
