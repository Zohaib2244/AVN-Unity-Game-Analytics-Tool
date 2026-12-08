"""The Sessions page (`insights/sessions`, session_report.report) from ClickHouse.

The session numbers are ch/sessions.py's report. This adds the two tables that read the ingest
records: events and the median end delay per delivery path, and the data-quality table per
platform and app version (sessions closed by the client or inferred, end delays, and the ingest
tally's sent, duplicate and refused counts). session_report shapes both tables.
"""

from ... import session_report, session_state
from .. import sessions
from ..filters import Binder, Scope
from ..sessions import _median
from . import exact, rows


def report(clickhouse, storage, game_id, start, end, filters, timezone_offset_minutes=0):
    storage.get_game(game_id)
    now = session_state.clock()
    clickhouse = exact(clickhouse)
    answer = sessions.report(
        clickhouse, game_id, start, end, filters, timezone_offset_minutes, now, include_quality=True
    )
    tally = _tally(clickhouse, game_id, start, end, filters)
    answer["quality"] = _quality(answer.pop("quality_rows"), tally)
    answer["delivery"] = _delivery(clickhouse, game_id, start, end, filters, tally)
    answer["ingest_counts_available"] = tally is not None
    return answer


def _tally(clickhouse, game_id, start, end, filters):
    """session_report._tally: the ingest tally of the range's UTC days, or None when the filters
    ask for something it doesn't record."""
    if not session_report.tally_answers(filters):
        return None
    b = Binder()
    found = rows(
        clickhouse,
        f"""SELECT platform, app_version, delivery, sum(accepted) AS accepted,
                   sum(duplicates) AS duplicates, sum(rejected) AS rejected
            FROM ingest_tally
            WHERE game_id = {b.game(game_id)} AND day >= {b(start[:10], "Date")}
                  AND day <= {b(end[:10], "Date")}
            GROUP BY platform, app_version, delivery
            ORDER BY platform, app_version, delivery""",
        b.values,
    )
    return session_report.kept_tally(found, filters)


def _quality(found, tally):
    counts, middles = {}, {}
    for platform, version, total, closed, client, inferred, delay in found:
        key = (platform, version)
        counts[key] = {"sessions": total, "closed": closed, "client": client, "inferred": inferred}
        middles[key] = None if delay is None else round(delay, 1)
    return session_report.quality_rows(counts, middles, tally)


def _delivery(clickhouse, game_id, start, end, filters, tally):
    """session_report._delivery: events per delivery path (from the tally when it can answer,
    else counted here, in the order the paths were first met), and the median end delay."""
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    only_ends = "AND events.name = 'session_end'" if tally is not None else ""
    delay = (
        "(toUnixTimestamp64Micro(events.server_time)"
        " - toUnixTimestamp64Micro(events.client_time)) / 1e6"
    )
    events, middles = {}, {}
    for row in rows(
        clickhouse,
        f"""SELECT events.delivery AS delivery, count() AS events,
                   {_median(f"groupArrayIf({delay}, events.name = 'session_end')")} AS middle,
                   min((events.client_time, events.event_id)) AS first
            FROM {scope.from_sql}
            WHERE {scope.where} AND ifNull(events.delivery, '') != '' {only_ends}
            GROUP BY delivery ORDER BY first""",
        b.values,
    ):
        if tally is None:
            events[row["delivery"]] = row["events"]
        if row["middle"] is not None:
            middles[row["delivery"]] = round(row["middle"], 1)
    return session_report.delivery_rows(events, middles, tally)
