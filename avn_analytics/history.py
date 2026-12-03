"""Describe the history that SQLite alone can answer after retention."""

from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from . import analytics
from .models import timestamp

_notice = ContextVar("history_notice", default=None)
LIFETIME_REASON = "This calculation needs lifetime events that have moved to the archive."
RANGE_NOTE = "Live data only for part of this range."


class Unavailable(RuntimeError):
    def __init__(self, boundary, reason=LIFETIME_REASON, *, state=None):
        super().__init__(reason)
        self.answer = {
            "available": False,
            "reason": reason,
            "note": reason,
            "history_from": boundary,
        }
        if state:
            self.answer["state"] = state


def boundaries(connection):
    """(first live receive time, first client time safe for live-only scans).

    The safe client time follows what was retired: the last archived receive time. A device
    clock running ahead can give an archived event a later client time; live-only scans leave
    such outliers out rather than letting one of them push every live day out of reach.
    """
    if not analytics.archived_fact_id(connection):
        return None
    retired = connection.execute(
        "SELECT max(max_server) FROM retention_parts WHERE deleted>0"
    ).fetchone()[0]
    oldest = connection.execute("SELECT min(server_ts) FROM main.events").fetchone()[0]
    latest_client = retired or oldest
    if latest_client is None:
        return oldest, timestamp(datetime.max.replace(tzinfo=UTC))
    after = datetime.fromisoformat(latest_client)
    after = min(after, datetime.max.replace(tzinfo=UTC) - timedelta(microseconds=1))
    safe = timestamp(after + timedelta(microseconds=1))
    return oldest, max(oldest or safe, safe)


def for_game(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        return boundaries(connection)


def unavailable(connection, reason=LIFETIME_REASON):
    bounds = boundaries(connection)
    if bounds:
        return Unavailable(bounds[0], reason)
    return None


def require_lifetime(connection):
    if error := unavailable(connection):
        raise error


def record(boundary, note=RANGE_NOTE):
    target = _notice.get()
    if target is not None:
        target.update(history_from=boundary, history_note=note)


def segment_guard(bounds, conditions, source=None):
    from . import segments

    if bounds and conditions and not all("players" in item for item in conditions):
        if source is None or not segments.summarised(conditions, source):
            raise Unavailable(bounds[0], "This segment needs player history from the archive.")


def clip(connection, start, end, filters=None, *, source=None):
    """Cut a live-only client range where the archive could contribute a row."""
    bounds = boundaries(connection)
    if not bounds:
        return start
    segment_guard(bounds, (filters or {}).get("segments"), source)
    boundary, safe_client = bounds
    if start >= safe_client:
        return start
    overlap = connection.execute(
        """SELECT 1 FROM retention_parts WHERE deleted>0
           AND min(max_client, max_server)>=? AND min_client<? LIMIT 1""",
        (start, end),
    ).fetchone()
    if overlap:
        record(boundary)
        return min(end, safe_client)
    return start


def answer(compute):
    """Attach a live-range notice to the answer, including when it is cached."""
    notice = {}
    token = _notice.set(notice)
    try:
        result = compute()
    except Unavailable as error:
        return error.answer
    finally:
        _notice.reset(token)
    return {**result, **notice} if notice and isinstance(result, dict) else result
