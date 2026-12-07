"""A player's story (`insights/story`, journeys.player_story) from ClickHouse.

One player's events of the range (at most 20,000, in time order), their latest event, latest
session start and latest device snapshot: small reads of one player. Each event is read from its
envelope as received (`raw`), so times, parameters and their JSON types are exactly what SQLite
kept; the environment is the dashboard's (session environments and fixes applied). The chapters
and totals are journeys.story_answer's, as on SQLite.
"""

import json

from ... import journeys, stories
from ..filters import Binder, Scope, param
from . import rows

LIMIT = 20_000
ENVELOPE = ("user_id", "device_id", "app_version", "build", "platform", "country")


def _events(clickhouse, game_id, player, start=None, end=None, name=None, order="", limit=None):
    """The player's events (of one name, if given) as their envelopes, with the environment."""
    b = Binder()
    scope = Scope(b, game_id, start, end, environment=True)
    where = "1" if name is None else f"events.name = {b.text(name)}"
    if name in journeys.SNAPSHOT_EVENTS.values():
        where += f" AND {param(b, 'STATE')} = 'Snapshot'"
    found = rows(
        clickhouse,
        f"""SELECT events.raw AS raw, {scope.dimension("environment")} AS environment
            FROM {scope.from_sql}
            WHERE {scope.where} AND events.player = {b.text(player)} AND {where}
            ORDER BY events.client_time {order}, events.event_id {order}
            {f"LIMIT {int(limit)}" if limit else ""}""",
        b.values,
    )
    return [{**json.loads(row["raw"]), "environment": row["environment"]} for row in found]


def player_story(clickhouse, storage, game_id, player, start, end, show_hidden=False):
    storage.get_game(game_id)
    labeler = stories.Labeler(journeys._definitions(storage, game_id))
    events = [
        {
            "name": event["name"],
            "client_ts": event["client_ts"],
            "server_ts": event["server_ts"],
            "session_id": event.get("session_id"),
            "environment": event["environment"],
            "params": event.get("params") or {},
            "country": event.get("country"),
            "app_version": event.get("app_version"),
            "platform": event.get("platform"),
        }
        for event in _events(clickhouse, game_id, player, start, end, limit=LIMIT)
    ]
    latest = _events(clickhouse, game_id, player, order="DESC", limit=1)
    latest_info = None
    if latest:
        latest_info = {
            "client_ts": latest[0]["client_ts"],
            "environment": latest[0]["environment"],
            **{name: latest[0].get(name) for name in ENVELOPE},
        }
    profile = _events(clickhouse, game_id, player, name="session_start", order="DESC", limit=1)
    latest_profile = (
        {"client_ts": profile[0]["client_ts"], "params": profile[0].get("params") or {}}
        if profile
        else None
    )
    snapshots = {}
    for key, name in journeys.SNAPSHOT_EVENTS.items():
        found = _events(clickhouse, game_id, player, name=name, order="DESC", limit=1)
        if found:
            values = dict(found[0].get("params") or {})
            values.pop("STATE", None)
            values.pop("seq", None)
            snapshots[key] = {"at": found[0]["client_ts"], "values": values}
    return journeys.story_answer(
        labeler, player, events, latest_info, latest_profile, snapshots, show_hidden
    )
