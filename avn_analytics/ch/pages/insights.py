"""One player's bounded event timeline for NutBot."""

import json

from ... import insights, stories
from .. import sessions
from ..filters import Binder, Scope, micros, timestamp_text
from . import exact, rows, time_text


def journey(
    clickhouse, storage, game_id, player, start, end, offset=0, snapshot=None, *, recent_only=False
):
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, environment=True)
    if snapshot is None:
        snapshot = rows(
            clickhouse,
            f"""SELECT max(toUnixTimestamp64Micro(server_time)) AS n
            FROM events WHERE game_id={b.game(game_id)}""",
            b.values,
        )[0]["n"]
    found = rows(
        clickhouse,
        f"""SELECT events.raw AS raw, events.event_id AS id,
                    events.name AS name, events.client_time AS time, events.server_time AS received,
                    events.client_ts_raw AS client_ts_raw, {scope.dimension("environment")}
                AS environment
                FROM {scope.from_sql} WHERE {scope.where} AND events.player={b.text(player)}
                    AND toUnixTimestamp64Micro(events.server_time)<={b.integer(snapshot)}
                ORDER BY events.client_time, events.event_id
                LIMIT {insights.MAX_JOURNEY_EVENTS + 1} OFFSET {b.integer(offset)}""",
        b.values,
    )
    labeler = stories.Labeler(storage.get_dictionary(game_id))
    events = []
    for row in found[: insights.MAX_JOURNEY_EVENTS]:
        payload = json.loads(row["raw"])
        params = payload.get("params") or {}
        level = labeler.level_info(row["name"], params, payload.get("app_version"))
        events.append(
            {
                "event_id": row["id"],
                "level": level[1] if level else None,
                "name": row["name"],
                "client_ts": row["client_ts_raw"] or time_text(row["time"]),
                "server_ts": time_text(row["received"]),
                "params": {k: v for k, v in params.items() if k not in insights.HIDDEN_PARAMS},
                **{k: payload.get(k) for k in insights.ENVELOPE},
                "environment": row["environment"],
            }
        )
    answer = {
        "player": player,
        "events": events,
        "truncated": len(found) > insights.MAX_JOURNEY_EVENTS,
        "snapshot": snapshot,
    }
    if not offset:
        inner = (
            timestamp_text(micros(start) + int(sessions.EDGE.total_seconds() * 1e6)),
            timestamp_text(micros(end) - int(sessions.EDGE.total_seconds() * 1e6)),
        )
        c = Binder()
        query = sessions.sessions_sql(
            c, game_id, *inner, {"segments": [{"players": [player]}]}, everything=True
        )
        states = rows(clickhouse, f"SELECT * FROM ({query})", c.values)
        answer["sessions"] = {
            row["session_id"]: {
                "started_at": time_text(row["started_at"]),
                "last_event_at": time_text(row["last_event_at"]),
                "status": row["status"],
                "closed_by": row["closed_by"],
                "end_reason": row["outcome_reason"],
                "in_progress": bool(row["in_progress"]),
                "seconds": row["seconds"],
                "away_seconds": row["away_seconds"],
                "trips": row["trips"],
                "timeout_seconds": row["timeout"],
                "measured_old_way": bool(row["old_way"]),
            }
            for row in states
        }
    return answer
