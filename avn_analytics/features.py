"""Experimental features, switched on per game by an admin (Experimental features page).

Remote Config is the first. A game without it answers `POST /v1/config` with `"off": true` and
no values (so a phone drops what it had cached), and its Config routes say it is turned off.
`AVN_REMOTE_CONFIG=true` turns it on for every game; otherwise the `game_features` row decides.
Turning it off never deletes anything: drafts and versions stay for when it comes back.
"""

import threading
import time

from fastapi import HTTPException

from .models import timestamp

REMOTE_CONFIG = "remote_config"
FEATURES = {
    REMOTE_CONFIG: {
        "label": "Remote Config (AVNRC)",
        "about": (
            "Variables, overrides and published versions for this game. The game gets config "
            "from its ingest address once it has the SDK changes."
        ),
    },
}
OFF_MESSAGE = "Remote Config is turned off for this game"
CACHE_SECONDS = 10  # the ingest app is another process: it notices a change within this time

_lock = threading.Lock()
_cache = {}  # (records object, game id, feature) -> (expires, enabled)


def enabled(storage, game_id, feature=REMOTE_CONFIG, fresh=False):
    """Whether a game has the feature. Cheap enough for every config request (cached briefly)."""
    if feature not in FEATURES:
        return False
    if feature == REMOTE_CONFIG and storage.settings.remote_config:
        return True
    key = (storage.records, str(game_id), feature)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] > now and not fresh:
        return hit[1]
    row = storage.records.one("game_features", game_id=str(game_id), feature=feature)
    value = bool(row and row["enabled"])
    with _lock:
        if len(_cache) > 10_000:
            _cache.clear()
        _cache[key] = (now + CACHE_SECONDS, value)
    return value


def require(storage, game_id, feature=REMOTE_CONFIG):
    if not enabled(storage, game_id, feature):
        raise HTTPException(404, OFF_MESSAGE)


def set_enabled(storage, game_id, feature, on, actor):
    if feature not in FEATURES:
        raise HTTPException(404, "Unknown feature")
    game_id = str(game_id)
    storage.get_game(game_id)  # 404 for a game that isn't there
    if feature == REMOTE_CONFIG and storage.settings.remote_config:
        raise HTTPException(
            409, "Remote Config is on for every game on this server (AVN_REMOTE_CONFIG)"
        )
    before = storage.records.one("game_features", game_id=game_id, feature=feature)
    storage.records.write(
        "game_features",
        [
            {
                "game_id": game_id,
                "feature": feature,
                "enabled": bool(on),
                "changed_by": actor,
                "changed_at": timestamp(),
            }
        ],
    )
    with _lock:
        _cache.pop((storage.records, game_id, feature), None)
    if feature == REMOTE_CONFIG:
        from . import remote_config

        remote_config.audit(
            storage,
            game_id,
            actor,
            "person",
            "feature.on" if on else "feature.off",
            feature,
            before={"enabled": bool(before and before["enabled"])},
            after={"enabled": bool(on)},
        )
    return {"feature": feature, "enabled": bool(on)}


def mark(storage, game):
    """Add what the website needs to show a game's extra pages. A game with nothing switched on
    keeps its answer as it was."""
    on = {name: True for name in FEATURES if enabled(storage, game["id"], name)}
    if on:
        game["features"] = on
    return game


def rollout(storage, game_id):
    """A glance at one enabled game's rollout (the Config page has the full health view)."""
    from . import experiments, remote_config

    try:
        newest = remote_config.newest_version(storage, game_id)
        builds = remote_config.builds_list(storage, game_id, limit=100)
        values = remote_config.settings(storage, game_id)
        variables = len(remote_config.variables(storage, game_id))
        running = len(experiments._rows(storage, game_id, active=True))
    except Exception:  # noqa: BLE001 - one broken game must not hide the others
        return {"error": "Couldn't read this game's config"}
    return {
        "published_version": newest["version"] if newest else None,
        "published_at": newest["published_at"] if newest else None,
        "variables": variables,
        "builds": len(builds),
        "last_build_seen": builds[0]["first_seen"] if builds else None,
        "running_tests": running,
        "ai_mode": values["ai_mode"],
        "kill": bool(values["kill"]),
    }


def listing(storage, games):
    """Every game with its features and, where Remote Config is on, its rollout glance."""
    items = []
    for game in games:
        on = enabled(storage, game["id"], REMOTE_CONFIG, fresh=True)
        items.append(
            {
                "id": game["id"],
                "name": game["name"],
                "platform": game.get("platform"),
                "workspace_id": game.get("workspace_id"),
                "features": {REMOTE_CONFIG: on},
                "rollout": rollout(storage, game["id"]) if on else None,
            }
        )
    return {
        "features": [{"id": key, **value} for key, value in FEATURES.items()],
        "forced_on": bool(storage.settings.remote_config),
        "games": items,
    }
