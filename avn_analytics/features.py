"""Experimental features, switched on per game by an admin (Experimental features page).

Remote Config (AVNRC: variables, audiences, tests and the AI planner) is the first. A game
without it answers `POST /v1/config` with 404, its Config, Audiences and Tests routes say it is
turned off, the worker skips it and NutBot's experiment tools refuse. `AVN_REMOTE_CONFIG=true`
turns it on for every game (the old all-or-nothing switch); otherwise the registry row decides.
Turning it off never deletes anything: drafts, versions and results stay for when it comes back.
"""

import threading
import time

from fastapi import HTTPException

from .models import timestamp

REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS game_features (
    game_id TEXT NOT NULL,
    feature TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (game_id, feature)
);
"""

REMOTE_CONFIG = "remote_config"
FEATURES = {
    REMOTE_CONFIG: {
        "label": "Remote Config (AVNRC)",
        "about": (
            "Variables, audiences, A/B tests and the AI test planner for this game. "
            "The game gets config from its ingest address once it has the SDK changes."
        ),
    },
}
OFF_MESSAGE = "Remote Config is turned off for this game"
CACHE_SECONDS = 10  # the ingest app is another process: it notices a change within this time

_lock = threading.Lock()
_cache = {}  # (registry path, game id, feature) -> (expires, enabled)


def install_registry(connection):
    connection.executescript(REGISTRY_SCHEMA)


def _registry(storage):
    return storage.connect(storage.root / "registry.sqlite3")


def enabled(storage, game_id, feature=REMOTE_CONFIG, fresh=False):
    """Whether a game has the feature. Cheap enough for every config request (cached briefly)."""
    if feature not in FEATURES:
        return False
    if feature == REMOTE_CONFIG and storage.settings.remote_config:
        return True
    key = (str(storage.root), str(game_id), feature)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] > now and not fresh:
        return hit[1]
    with _registry(storage) as connection:
        row = connection.execute(
            "SELECT enabled FROM game_features WHERE game_id=? AND feature=?",
            (str(game_id), feature),
        ).fetchone()
    value = bool(row and row["enabled"])
    with _lock:
        _cache[key] = (now + CACHE_SECONDS, value)
    return value


def require(storage, game_id, feature=REMOTE_CONFIG):
    if not enabled(storage, game_id, feature):
        raise HTTPException(404, OFF_MESSAGE)


def enabled_games(storage, feature=REMOTE_CONFIG):
    """Ids of the games that have the feature (the worker's pass and the planner use this)."""
    if feature == REMOTE_CONFIG and storage.settings.remote_config:
        return {game["id"] for game in storage.list_games()}
    with _registry(storage) as connection:
        rows = connection.execute(
            "SELECT game_id FROM game_features WHERE feature=? AND enabled=1", (feature,)
        ).fetchall()
    return {row["game_id"] for row in rows}


def set_enabled(storage, game_id, feature, on, actor):
    if feature not in FEATURES:
        raise HTTPException(404, "Unknown feature")
    storage.get_game(str(game_id))  # 404 for a game that isn't there
    if feature == REMOTE_CONFIG and storage.settings.remote_config:
        raise HTTPException(
            409, "Remote Config is on for every game on this server (AVN_REMOTE_CONFIG)"
        )
    with _registry(storage) as connection:
        before = connection.execute(
            "SELECT enabled FROM game_features WHERE game_id=? AND feature=?",
            (str(game_id), feature),
        ).fetchone()
        connection.execute(
            "INSERT OR REPLACE INTO game_features VALUES (?, ?, ?, ?, ?)",
            (str(game_id), feature, 1 if on else 0, actor, timestamp()),
        )
    with _lock:
        _cache.pop((str(storage.root), str(game_id), feature), None)
    if feature == REMOTE_CONFIG:
        from . import remote_config

        with storage.connect(storage.game_path(str(game_id))) as connection:
            remote_config.audit(
                connection,
                actor,
                "person",
                "feature.on" if on else "feature.off",
                feature,
                before={"enabled": bool(before and before["enabled"])},
                after={"enabled": bool(on)},
            )
    return {"feature": feature, "enabled": bool(on)}


def for_game(storage, game_id):
    """What the website needs to show or hide a game's pages."""
    return {name: enabled(storage, game_id, name) for name in FEATURES}


def rollout(storage, game_id):
    """A glance at one enabled game's rollout (the Config page has the full health view)."""
    from . import experiments, remote_config

    try:
        with storage.connect(storage.game_path(str(game_id))) as connection:
            current = remote_config.latest(connection)
            published = connection.execute(
                "SELECT published_at FROM rc_versions ORDER BY version DESC LIMIT 1"
            ).fetchone()
            values = remote_config.settings(connection)
            builds = remote_config.builds_list(connection, limit=100)
            running = experiments.serving(connection)
            variables = len(remote_config.variables(connection))
    except Exception:  # noqa: BLE001 - one broken game must not hide the others
        return {"error": "Couldn't read this game's config"}
    return {
        "published_version": (current or {}).get("version"),
        "published_at": published["published_at"] if published else None,
        "variables": variables,
        "builds": len(builds),
        "last_build_seen": builds[0]["first_seen"] if builds else None,
        "running_tests": len(running),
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
