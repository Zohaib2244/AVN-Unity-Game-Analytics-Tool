"""The About tab's overview of a game's builds, published config and event catalog."""

import json
from collections import Counter
from datetime import datetime

from . import features, releases, remote_config
from .ch.pages import game_info as reads


def _config(storage, game_id):
    if not features.enabled(storage, game_id):
        return {"on": False}
    answer = {
        "on": True,
        "version": None,
        "published_at": None,
        "actor": None,
        "paused": False,
        "values": [],
    }
    latest = remote_config.newest_version(storage, game_id, include_snapshot=True)
    if latest is None:
        return answer
    snapshot = json.loads(latest["snapshot"])
    config = snapshot["config"]
    overrides = Counter(override["key"] for override in config["overrides"])
    return {
        **answer,
        **{key: latest[key] for key in ("version", "published_at", "actor")},
        "paused": bool(snapshot["settings"].get("kill")),
        "values": [
            {
                "key": key,
                "type": spec["type"],
                "default": spec["default"],
                "allowed": spec.get("allowed"),
                "overrides": overrides[key],
                "live": bool(spec.get("live")),
                "description": spec.get("description", ""),
            }
            for key, spec in sorted(config["variables"].items())
        ],
    }


def _current(clickhouse, storage, game_id):
    """How many builds, and the newest one the Timeline shows, so one developer's test run never
    becomes the current version. A game with only test-sized builds uses the newest of those."""
    entries, _ = releases.build_entries(clickhouse, storage, game_id)
    seen = [entry for entry in entries if entry["last_seen"]]
    if not seen:
        return reads.newest_build(clickhouse, game_id)
    newest = max(
        seen, key=lambda e: (datetime.fromisoformat(e["at"]), e["app_version"], e["build"])
    )
    return len(seen), {
        "app_version": newest["app_version"],
        "build": newest["build"] or None,
        "first_seen": newest["at"],
    }


def about(clickhouse, storage, game_id, *, event_limit=reads.EVENT_LIMIT):
    game = storage.get_game(game_id)
    builds, current = _current(clickhouse, storage, game_id)
    if current is not None:
        sdk = storage.records.one("game_sdk", game_id=game_id) or {}
        current.update({key: sdk.get(key) or None for key in ("sdk_version", "plugin_version")})
    first, last, events, more = reads.catalog(
        clickhouse, game_id, storage.dictionary_definitions(game_id), current, event_limit
    )
    return {
        "game": {key: game[key] for key in ("id", "name", "bundle_id", "platform", "notes")},
        "first_event_at": first,
        "last_event_at": last,
        "builds": builds,
        "current": current,
        "config": _config(storage, game_id),
        "events": events,
        "more_events": more,
    }


TOOL_EVENTS = 20
TOOL_PARAMS = 6
TOOL_SAMPLES = 3
TOOL_CHARS = 12_000  # leave space below NutBot's generic text cut


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _fit(items, budget):
    """Keep an ordered prefix of a list within its share of the answer."""
    kept = []
    for item in items:
        size = _json_size(item) + 2  # item and separator
        if size > budget:
            break
        kept.append(item)
        budget -= size
    return kept


def tool_about(clickhouse, storage, game_id):
    answer = about(clickhouse, storage, game_id, event_limit=TOOL_EVENTS)
    events, answer["events"] = answer["events"], []
    config = answer["config"]
    values = config.get("values", [])
    if values:
        config["values"] = []
    cuts = {"config_values": len(values), "params": 0, "sample_values": 0, "text_fields": 0}
    answer["cuts"] = cuts

    def shorten(text, limit):
        if len(text) <= limit:
            return text
        cuts["text_fields"] += 1
        return text[: limit - 1] + "…"

    answer["game"]["notes"] = shorten(answer["game"]["notes"], 300)
    budget = TOOL_CHARS - _json_size(answer) - 100  # space for counts and separators
    if values:
        config["values"] = _fit(values, budget // 3 if events else budget)
        cuts["config_values"] -= len(config["values"])
        budget -= _json_size(config["values"])

    for event in events:
        # Trim each item before the overall budget so common events keep some parameter detail.
        before = cuts.copy()
        event["description"] = shorten(event["description"], 250)
        cuts["params"] += max(0, len(event["params"]) - TOOL_PARAMS)
        event["params"] = event["params"][:TOOL_PARAMS]
        for param in event["params"]:
            param["description"] = shorten(param["description"], 100)
            cuts["sample_values"] += max(0, len(param["values"]) - TOOL_SAMPLES)
            param["values"] = [shorten(value, 80) for value in param["values"][:TOOL_SAMPLES]]
        size = _json_size(event) + 2
        if size > budget:
            cuts.update(before)
            break
        answer["events"].append(event)
        budget -= size

    answer["more_events"] += len(events) - len(answer["events"])
    return answer
