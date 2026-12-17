"""Remote Config: values a game asks for at launch (and during play), per player.

The pieces, all ClickHouse records (ch/schema/070_remote_config.sql):

- `rc_variables`: the draft of every variable (type, default, bounds, "live" or launch-only).
- `rc_overrides`: ordered "for these players use this value" rules (platforms, countries, a
  version range). The first enabled override that matches a key wins.
- `rc_versions`: published snapshots. The game is only ever served a published snapshot, so
  editing the draft changes nothing until someone publishes; every version can be restored.
- `rc_builds`: the variables each build says it knows (the manifest the SDK sends).
- `rc_requests`: variables someone wants that no build has yet.
- `rc_audit`: every change, who made it (person, AI or the system) and why.

Writers: the admin app for everything a person changes, under the game's lock, the visible row
last (RECORDS.md). The ingest app notes a build the first time it sees one and batches bounded,
hashed Remote Config delivery counters into ClickHouse every 30 seconds. This is the one
additional ingest write path; delivery-stat failures never fail a config response.

`serve` answers one request from a compiled snapshot; it is pure. Snapshots already carry room
for audiences and experiments.
"""

import hashlib
import json
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException

from .ch.records import game_lock, stamp
from .experiment_models import VariableSpec, check_value
from .models import timestamp

CONFIG_EVENT = "REMOTE_CONFIG_ANALYSIS"
# The reasons the AVN SDK gives for a fetch that failed. Other FetchFailed events come from
# other config sources (the ads plugin's Firebase fetch) and are not counted here.
FETCH_REASONS = ("timeout", "offline", "http_4xx", "http_5xx", "bad_response")

DEFAULT_SETTINGS = {
    "holdout_percent": 5.0,
    "holdout_salt": "",
    "kill": False,
    "ai_mode": "off",
    "agent_runs_per_day": 3,
    "refresh_seconds": 900,
    "protect_payers": True,
    "protect_new_paid_days": 0,
    "protect_countries": [],
    "ramp_percent": 10,
    "tests_at_once": 1,  # the test queue (experiment_queue.py)
    "queue_on": True,
}
SNAPSHOT_SETTINGS = (
    "holdout_percent",
    "holdout_salt",
    "kill",
    "refresh_seconds",
    "protect_payers",
    "protect_new_paid_days",
    "protect_countries",
    "ramp_percent",
)
BUCKETS = 10_000
MAX_VARIABLES = 300
MAX_OVERRIDES = 300
MAX_MANIFEST_KEYS = 500
# Manifests are sent by game builds, whose key anyone can read out of the build: keep a bound
# on what one game can make the server store. Serving never depends on the stored list.
MAX_BUILDS = 500
AUDIT_SHOWN = 200
PROTECTED = "__protected"
# Players who have bought something, when the game keeps them out of tests. Apart from PROTECTED,
# because a test can let buyers in (include_buyers) and nobody else who is protected.
BUYERS = "__buyers"
VIA = ("person", "ai", "system")
SNAPSHOT_CHECK_SECONDS = 5  # how soon the ingest app serves a new version


def _text(value):
    return None if value is None else json.dumps(value, default=str)


# ---- settings and audit


def settings(storage, game_id):
    """The game's settings. Admin app only: the first call makes the holdout salt."""
    values = dict(DEFAULT_SETTINGS)
    for row in storage.records.rows("rc_settings", game_id=str(game_id)):
        if row["key"] in values:
            values[row["key"]] = json.loads(row["value"])
    if not values["holdout_salt"]:
        with game_lock(str(game_id)):
            row = storage.records.one("rc_settings", game_id=str(game_id), key="holdout_salt")
            if row:
                values["holdout_salt"] = json.loads(row["value"])
            else:
                values["holdout_salt"] = uuid4().hex
                _write_setting(storage, game_id, "holdout_salt", values["holdout_salt"])
    return values


def _write_setting(storage, game_id, key, value):
    storage.records.write(
        "rc_settings", [{"game_id": str(game_id), "key": key, "value": json.dumps(value)}]
    )


def audit(storage, game_id, actor, via, action, target="", before=None, after=None, reason=""):
    if str(actor).startswith("mcp:"):  # an agent's key: shown as the AI whichever path it took
        via = "ai"
    storage.records.write(
        "rc_audit",
        [
            {
                "game_id": str(game_id),
                "id": stamp(),
                "at": timestamp(),
                "actor": actor,
                "via": via if via in VIA else "person",
                "action": action,
                "target": target,
                "before": _text(before),
                "after": _text(after),
                "reason": reason or "",
            }
        ],
    )


def audit_log(storage, game_id, limit=AUDIT_SHOWN, target=None):
    sql = "SELECT * FROM rc_audit WHERE game_id = %s"
    args = [str(game_id)]
    if target:
        sql += " AND target = %s"
        args.append(target)
    rows = storage.records.query(sql + " ORDER BY at DESC, id DESC LIMIT %s", [*args, int(limit)])
    return [
        {
            **{key: value for key, value in row.items() if key != "game_id"},
            "before": json.loads(row["before"]) if row["before"] else None,
            "after": json.loads(row["after"]) if row["after"] else None,
        }
        for row in rows
    ]


def save_settings(storage, game_id, changes, actor, via="person"):
    with game_lock(str(game_id)):
        before = settings(storage, game_id)
        after = {**before}
        for key, value in changes.items():
            if value is not None and key in DEFAULT_SETTINGS:
                after[key] = value
        changed = {key: after[key] for key in after if after[key] != before[key]}
        if changed:
            for key, value in changed.items():
                _write_setting(storage, game_id, key, value)
            audit(storage, game_id, actor, via, "settings", "settings", before, changed)
            if any(key in SNAPSHOT_SETTINGS for key in changed):
                refresh(storage, game_id, actor, "Settings changed")
        return public_settings(after)


def public_settings(values):
    return {key: value for key, value in values.items() if key != "holdout_salt"}


# ---- variables


def _variable(row):
    return {
        "key": row["key"],
        "type": row["type"],
        "default": json.loads(row["default_value"]),
        "min": row["min"],
        "max": row["max"],
        "allowed": json.loads(row["allowed"]) if row["allowed"] else None,
        "live": bool(row["live"]),
        "description": row["description"],
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
    }


def variables(storage, game_id, *, archived=False):
    rows = storage.records.rows("rc_variables", game_id=str(game_id))
    return {
        row["key"]: _variable(row)
        for row in sorted(rows, key=lambda row: row["key"])
        if archived or not row["archived_at"]
    }


def save_variable(storage, game_id, spec, actor, via="person", reason=""):
    """Create or change a variable in the draft (nothing reaches players until a publish)."""
    game_id = str(game_id)
    with game_lock(game_id):
        existing = storage.records.one("rc_variables", game_id=game_id, key=spec.key)
        if existing is None or existing["archived_at"]:
            if len(variables(storage, game_id)) >= MAX_VARIABLES:
                raise HTTPException(409, f"A game can have at most {MAX_VARIABLES} variables")
        if existing and existing["type"] != spec.type and _in_use(storage, game_id, spec.key):
            raise HTTPException(
                409, "This variable is used by an override or a test; its type can't change"
            )
        if not spec.description.strip() and (existing is None or existing["archived_at"]):
            raise HTTPException(
                400,
                "Say what this variable changes in the game, for the people and agents after you",
            )
        now = timestamp()
        row = {
            "game_id": game_id,
            "key": spec.key,
            "type": spec.type,
            "default_value": json.dumps(spec.default),
            "min": spec.min,
            "max": spec.max,
            "allowed": json.dumps(spec.allowed) if spec.allowed else None,
            "live": bool(spec.live),
            "description": spec.description,
            "source": via if existing is None else existing["source"],
            "created_at": existing["created_at"] if existing else now,
            "updated_at": now,
            "archived_at": None,
        }
        after = _variable(row)
        # Checked before anything is written: there is no transaction to roll back.
        _check_overrides(storage, game_id, after)
        storage.records.write("rc_variables", [row])
        audit(
            storage,
            game_id,
            actor,
            via,
            "variable.save",
            spec.key,
            _variable(existing) if existing else None,
            after,
            reason or ("" if existing else spec.description),
        )
        return after


def add_variable(storage, game_id, spec, actor, via="person", reason=""):
    """Create a variable in the draft, never change one: what an agent may do on its own."""
    game_id = str(game_id)
    with game_lock(game_id):
        if spec.key in variables(storage, game_id):
            raise HTTPException(409, f"{spec.key} already exists")
        if any(
            row["key"] == spec.key and row["status"] == "requested"
            for row in storage.records.rows("rc_requests", game_id=game_id)
        ):
            raise HTTPException(409, f"{spec.key} is already requested; a lead decides it")
        return save_variable(storage, game_id, spec, actor, via=via, reason=reason)


def archive_variable(storage, game_id, key, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        if _in_use(storage, game_id, key):
            raise HTTPException(409, "Remove its overrides and finish its tests first")
        row = storage.records.one("rc_variables", game_id=game_id, key=key)
        if row is None or row["archived_at"]:
            raise HTTPException(404, "Variable not found")
        storage.records.write(
            "rc_variables", [{**row, "game_id": game_id, "archived_at": timestamp()}]
        )
        audit(storage, game_id, actor, "person", "variable.archive", key)


def _in_use(storage, game_id, key):
    from . import experiments

    return any(row["key"] == key for row in _override_rows(storage, game_id)) or (
        key in experiments.keys_in_use(storage, game_id)
    )


def _check_overrides(storage, game_id, spec):
    """After a variable's bounds change, its overrides must still be valid values."""
    for row in _override_rows(storage, game_id):
        if row["key"] != spec["key"]:
            continue
        try:
            check_spec(spec, json.loads(row["value"]))
        except ValueError as error:
            raise HTTPException(
                409,
                f"An override of {spec['key']} would no longer be valid: the value {error}",
            ) from None


def check_spec(spec, value):
    return check_value(
        spec["type"], value, minimum=spec["min"], maximum=spec["max"], allowed=spec["allowed"]
    )


def value_for(storage, game_id, key, value):
    """A value checked against the draft variable it is for; HTTP 400 with the reason if not."""
    row = storage.records.one("rc_variables", game_id=str(game_id), key=key)
    if row is None or row["archived_at"]:
        raise HTTPException(400, f"There is no variable called {key}")
    try:
        return check_spec(_variable(row), value)
    except ValueError as error:
        raise HTTPException(400, f"{key}: the value {error}") from None


# ---- overrides


def _override(row):
    return {
        "id": row["id"],
        "position": row["position"],
        "key": row["key"],
        "value": json.loads(row["value"]),
        **json.loads(row["targeting"]),
        "note": row["note"],
        "enabled": bool(row["enabled"]),
        "updated_at": row["updated_at"],
    }


def _override_rows(storage, game_id):
    rows = storage.records.rows("rc_overrides", game_id=str(game_id))
    return sorted(rows, key=lambda row: (row["position"], row["created_at"]))


def overrides(storage, game_id):
    return [_override(row) for row in _override_rows(storage, game_id)]


def _targeting(body):
    return {
        "audience_id": body.audience_id,
        "platforms": [value.lower() for value in body.platforms],
        "countries": [value.upper() for value in body.countries],
        "min_version": body.min_version,
        "max_version": body.max_version,
    }


def save_override(storage, game_id, body, actor, override_id=None, via="person", reason=""):
    game_id = str(game_id)
    with game_lock(game_id):
        value = value_for(storage, game_id, body.key, body.value)
        targeting = _targeting(body)
        if body.audience_id:
            from . import audiences

            audiences.require(storage, game_id, body.audience_id)
        now = timestamp()
        rows = _override_rows(storage, game_id)
        before = None
        if override_id:
            existing = next((row for row in rows if row["id"] == override_id), None)
            if existing is None:
                raise HTTPException(404, "Override not found")
            before = _override(existing)
        else:
            existing = None
            if len(rows) >= MAX_OVERRIDES:
                raise HTTPException(409, f"A game can have at most {MAX_OVERRIDES} overrides")
        row = {
            "game_id": game_id,
            "id": override_id or str(uuid4()),
            "position": existing["position"]
            if existing
            else max((row["position"] for row in rows), default=0) + 1,
            "key": body.key,
            "value": json.dumps(value),
            "targeting": json.dumps(targeting),
            "note": body.note,
            "enabled": bool(body.enabled),
            "created_at": existing["created_at"] if existing else now,
            "updated_at": now,
        }
        storage.records.write("rc_overrides", [row])
        after = _override(row)
        audit(storage, game_id, actor, via, "override.save", body.key, before, after, reason)
        return after


def delete_override(storage, game_id, override_id, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("rc_overrides", game_id=game_id, id=override_id)
        if row is None:
            raise HTTPException(404, "Override not found")
        storage.records.write("rc_overrides", [{**row, "game_id": game_id}], deleted=True)
        audit(storage, game_id, actor, "person", "override.delete", row["key"], _override(row))


def order_overrides(storage, game_id, ids, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        rows = {row["id"]: row for row in _override_rows(storage, game_id)}
        if set(ids) != set(rows) or len(ids) != len(rows):
            raise HTTPException(400, "Send every override once, in the new order")
        storage.records.write(
            "rc_overrides",
            [
                {**rows[override_id], "game_id": game_id, "position": position}
                for position, override_id in enumerate(ids, 1)
            ],
        )
        audit(storage, game_id, actor, "person", "override.order", "", None, list(ids))
        return overrides(storage, game_id)


# ---- publishing


def newest_version(storage, game_id, *, include_snapshot=False):
    """Number, time and author of the newest published version, or None."""
    fields = "version, published_at, actor, note"
    if include_snapshot:
        fields += ", snapshot"
    rows = storage.records.query(
        f"SELECT {fields} FROM rc_versions WHERE game_id = %s ORDER BY version DESC LIMIT 1",
        [str(game_id)],
    )
    return rows[0] if rows else None


def _snapshot(storage, game_id, version):
    rows = storage.records.query(
        "SELECT snapshot FROM rc_versions WHERE game_id = %s AND version = %s LIMIT 1",
        [str(game_id), int(version)],
    )
    return json.loads(rows[0]["snapshot"]) if rows else None


def latest(storage, game_id):
    newest = newest_version(storage, game_id, include_snapshot=True)
    if newest is None:
        return None
    return {**json.loads(newest["snapshot"]), "version": newest["version"]}


def draft_config(storage, game_id):
    return {
        "variables": {
            key: {
                name: spec[name]
                for name in ("type", "default", "min", "max", "allowed", "live", "description")
            }
            for key, spec in variables(storage, game_id).items()
        },
        "overrides": [
            {key: value for key, value in override.items() if key not in ("note", "updated_at")}
            for override in overrides(storage, game_id)
            if override["enabled"]
        ],
    }


def compile_snapshot(storage, game_id, config):
    """A whole snapshot from a config part plus the current settings."""
    from . import audiences, experiments

    values = settings(storage, game_id)
    running = experiments.serving(storage, game_id)
    for test in running:
        for variant in test["variants"]:
            for key, value in variant["values"].items():
                if key not in config["variables"]:
                    raise HTTPException(409, f"A running test uses {key}; finish it first")
                try:
                    check_spec(config["variables"][key], value)
                except ValueError as error:
                    raise HTTPException(
                        409, f"A running test uses {key}: the value {error}"
                    ) from None
    ids = {row.get("audience_id") for row in [*config["overrides"], *running]}
    return {
        "config": config,
        "settings": {key: values[key] for key in SNAPSHOT_SETTINGS},
        "audiences": audiences.static_rules(storage, game_id, ids),
        "experiments": running,
    }


def _insert(storage, game_id, version, snapshot, actor, note):
    """Writing this row is what publishes, so callers do it last."""
    storage.records.write(
        "rc_versions",
        [
            {
                "game_id": str(game_id),
                "version": version,
                "snapshot": json.dumps(snapshot, separators=(",", ":")),
                "published_at": timestamp(),
                "actor": actor,
                "note": note,
            }
        ],
    )


def publish(storage, game_id, actor, note="", expected_version=None, via="person"):
    """Make the draft config what players get."""
    with game_lock(str(game_id)):
        current = latest(storage, game_id)
        number = (current or {}).get("version", 0)
        if expected_version is not None and number != expected_version:
            raise HTTPException(
                409, "Someone published in the meantime. Reload to see their changes first."
            )
        config = draft_config(storage, game_id)
        _validate_config(config)
        snapshot = compile_snapshot(storage, game_id, config)
        version = number + 1
        changes = diff((current or {}).get("config"), config)
        audit(storage, game_id, actor, via, "publish", f"v{version}", None, changes, note)
        _insert(storage, game_id, version, snapshot, actor, note)
        return {"version": version, "changes": changes}


def refresh(storage, game_id, actor, note):
    """A new version with the same config part, for setting changes: an unfinished draft is
    never published by them. Call with the game's lock held."""
    current = latest(storage, game_id)
    config = (current or {}).get("config") or {"variables": {}, "overrides": []}
    version = (current or {}).get("version", 0) + 1
    _insert(storage, game_id, version, compile_snapshot(storage, game_id, config), actor, note)
    return version


def rollback(storage, game_id, version, actor, note=""):
    """Make an older version's config current again (as a new version; history is kept)."""
    with game_lock(str(game_id)):
        old = _snapshot(storage, game_id, version)
        if old is None:
            raise HTTPException(404, "That version doesn't exist")
        old = old["config"]
        current = latest(storage, game_id)
        new = current["version"] + 1
        snapshot = compile_snapshot(storage, game_id, old)
        note = note or f"Restored version {version}"
        audit(
            storage,
            game_id,
            actor,
            "person",
            "rollback",
            f"v{new}",
            None,
            diff(current.get("config"), old),
            note,
        )
        _insert(storage, game_id, new, snapshot, actor, note)
        return {"version": new}


def _validate_config(config):
    for override in config["overrides"]:
        spec = config["variables"].get(override["key"])
        if spec is None:
            raise HTTPException(400, f"An override is for {override['key']}, which was archived")
        try:
            check_spec(spec, override["value"])
        except ValueError as error:
            raise HTTPException(400, f"{override['key']}: the value {error}") from None


def diff(old, new):
    """What a publish changes, in words a person can check: added, changed, removed."""
    old = old or {"variables": {}, "overrides": []}
    changes = []
    for key, spec in new["variables"].items():
        before = old["variables"].get(key)
        if before is None:
            changes.append({"what": "variable added", "key": key, "after": spec["default"]})
        else:
            before = {"description": "", **before}
            spec = {"description": "", **spec}
            details = sorted(k for k in spec if spec.get(k) != before.get(k))
            if details:
                changes.append(
                    {
                        "what": "variable changed",
                        "key": key,
                        "before": before.get("default"),
                        "after": spec["default"],
                        "details": details,
                    }
                )
    for key in old["variables"]:
        if key not in new["variables"]:
            changes.append({"what": "variable removed", "key": key})
    before_ids = {o["id"]: o for o in old["overrides"]}
    after_ids = {o["id"]: o for o in new["overrides"]}
    for override_id, override in after_ids.items():
        before = before_ids.get(override_id)
        if before is None:
            changes.append(
                {"what": "override added", "key": override["key"], "after": override["value"]}
            )
        elif before != override:
            changes.append(
                {
                    "what": "override changed",
                    "key": override["key"],
                    "before": before["value"],
                    "after": override["value"],
                }
            )
    for override_id, override in before_ids.items():
        if override_id not in after_ids:
            changes.append({"what": "override removed", "key": override["key"]})
    if [o["id"] for o in old["overrides"] if o["id"] in after_ids] != [
        o["id"] for o in new["overrides"] if o["id"] in before_ids
    ]:
        changes.append({"what": "override order changed"})
    return changes


def versions(storage, game_id, limit=50):
    return storage.records.query(
        "SELECT version, published_at, actor, note FROM rc_versions WHERE game_id = %s "
        "ORDER BY version DESC LIMIT %s",
        [str(game_id), int(limit)],
    )


def overview(storage, game_id):
    """The Config page: the draft, what is published, the unpublished changes and the builds."""
    current = latest(storage, game_id)
    config = draft_config(storage, game_id)
    return {
        "variables": list(variables(storage, game_id).values()),
        "overrides": overrides(storage, game_id),
        "published_version": (current or {}).get("version"),
        "unpublished": diff((current or {}).get("config"), config),
        "settings": public_settings(settings(storage, game_id)),
        "builds": builds_list(storage, game_id),
        "requests": requests_list(storage, game_id),
    }


# ---- builds and their manifests

_builds_lock = threading.Lock()
_builds_noted = set()  # (records object, game id, digest) this process has already dealt with


def builds_list(storage, game_id, limit=30):
    rows = storage.records.query(
        "SELECT any(platform) AS platform, any(app_version) AS app_version, any(build) AS build, "
        "any(keys) AS keys, min(first_seen) AS first_seen FROM rc_builds WHERE game_id = %s "
        "GROUP BY manifest_hash ORDER BY first_seen DESC LIMIT %s",
        [str(game_id), int(limit)],
    )
    return [{**row, "keys": sorted(json.loads(row["keys"]))} for row in rows]


def _manifest_keys(manifest):
    keys = {}
    items = (manifest or {}).get("keys")
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", item["key"]):
                keys[item["key"]] = str(item.get("type") or "")[:8]
        if len(keys) >= MAX_MANIFEST_KEYS:
            break
    return keys


def register_build(storage, game_id, request):
    """The keys this build says it reads ({key: type}), or None when it says nothing. Each build
    is noted once for the Config page. The client's own hash is not trusted for anything.
    It never creates or changes a variable: only a person or an agent does (save_variable)."""
    keys = _manifest_keys(request.get("manifest"))
    if not keys:
        return None
    build = [str(request.get(name) or "")[:32] for name in ("platform", "app_version", "build")]
    digest = hashlib.sha256(json.dumps([build, sorted(keys.items())]).encode()).hexdigest()
    mark = (storage.records, str(game_id), digest)
    with _builds_lock:
        if mark in _builds_noted:
            return keys
    count = storage.records.query(
        "SELECT uniqExact(manifest_hash) AS total, countIf(manifest_hash = %s) AS known "
        "FROM rc_builds WHERE game_id = %s",
        [digest, str(game_id)],
    )[0]
    if not count["known"] and count["total"] < MAX_BUILDS:
        storage.records.write(
            "rc_builds",
            [
                {
                    "game_id": str(game_id),
                    "manifest_hash": digest,
                    "platform": build[0] or None,
                    "app_version": build[1] or None,
                    "build": build[2] or None,
                    "keys": json.dumps(keys),
                    "first_seen": datetime.now(UTC),
                }
            ],
        )
    with _builds_lock:
        if len(_builds_noted) > 50_000:
            _builds_noted.clear()
        _builds_noted.add(mark)
    return keys


# ---- variable requests


def _request(row):
    return {
        "id": row["id"],
        "key": row["key"],
        "spec": json.loads(row["spec"]),
        "where_used": row["where_used"],
        "why": row["why"],
        "requested_by": row["requested_by"],
        "via": row["via"],
        "status": row["status"],
        "created_at": row["created_at"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "note": row["note"],
    }


def requests_list(storage, game_id):
    _mark_live(storage, game_id)
    rows = storage.records.rows("rc_requests", game_id=str(game_id))
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    rows.sort(key=lambda row: {"requested": 0, "accepted": 1}.get(row["status"], 2))
    return [_request(row) for row in rows[:200]]


def _mark_live(storage, game_id):
    """An accepted request whose key a build now reports is live."""
    from . import experiment_ai

    game_id = str(game_id)
    with game_lock(game_id):
        accepted = [
            row
            for row in storage.records.rows("rc_requests", game_id=game_id)
            if row["status"] == "accepted"
        ]
        if not accepted:
            return
        known = set()
        for build in builds_list(storage, game_id, limit=MAX_BUILDS):
            known |= set(build["keys"])
        live = [
            {**row, "game_id": game_id, "status": "live"} for row in accepted if row["key"] in known
        ]
        storage.records.write("rc_requests", live)
        for row in live:
            experiment_ai.trigger(
                storage, game_id, "variable_live", f"The variable {row['key']} is now in a build."
            )


def request_variable(storage, game_id, body, actor, via="person"):
    game_id = str(game_id)
    with game_lock(game_id):
        if any(
            row["key"] == body.key and row["status"] in ("requested", "accepted")
            for row in storage.records.rows("rc_requests", game_id=game_id)
        ):
            raise HTTPException(409, f"{body.key} is already requested")
        if body.key in variables(storage, game_id):
            raise HTTPException(409, f"{body.key} already exists")
        if not body.why.strip() or not body.where_used.strip():
            raise HTTPException(400, "Say where the game would use it and why it is needed")
        spec = body.model_dump(exclude={"where_used", "why"})
        spec["description"] = spec["description"] or body.why
        row = {
            "game_id": game_id,
            "id": str(uuid4()),
            "key": body.key,
            "spec": json.dumps(spec),
            "where_used": body.where_used,
            "why": body.why,
            "requested_by": actor,
            "via": via,
            "status": "requested",
            "created_at": timestamp(),
            "decided_by": None,
            "decided_at": None,
            "note": "",
        }
        audit(storage, game_id, actor, via, "request.create", body.key, None, spec, body.why)
        storage.records.write("rc_requests", [row])
        return _request(row)


def decide_request(storage, game_id, request_id, decision, actor):
    """Accept (the variable joins the draft, for a developer to add to the game) or decline."""
    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("rc_requests", game_id=game_id, id=request_id)
        if row is None:
            raise HTTPException(404, "Request not found")
        if row["status"] != "requested":
            raise HTTPException(409, "This request was already decided")
        if decision.status == "accepted":
            save_variable(
                storage,
                game_id,
                VariableSpec(**json.loads(row["spec"])),
                actor,
                via="ai" if row["via"] == "ai" else "person",
                reason="Accepted request",
            )
        row = {
            **row,
            "game_id": game_id,
            "status": decision.status,
            "decided_by": actor,
            "decided_at": timestamp(),
            "note": decision.note,
        }
        audit(
            storage,
            game_id,
            actor,
            "person",
            f"request.{decision.status}",
            row["key"],
            None,
            None,
            decision.note,
        )
        storage.records.write("rc_requests", [row])
        return _request(row)


# ---- serving


def bucket(salt, player):
    """A stable number 0..9999 for this player under this salt."""
    digest = hashlib.sha256(f"{salt}:{player}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % BUCKETS


def version_tuple(text):
    parts = []
    for part in str(text or "").split("."):
        match = re.match(r"\d+", part)
        parts.append(int(match.group()) if match else 0)
    return tuple(parts) or (0,)


def _version_in(value, low, high):
    if not low and not high:
        return True
    if not value:
        return False
    version = version_tuple(value)
    if low and version < version_tuple(low):
        return False
    return not (high and version > version_tuple(high))


def static_match(rules, request, player, installed_days):
    """Whether a request meets an audience's (or override's) static rules."""
    platform = str(request.get("platform") or "").lower()
    if rules.get("platforms") and platform not in rules["platforms"]:
        return False
    country = str(request.get("country") or "").upper()
    if rules.get("countries") and country not in rules["countries"]:
        return False
    if not _version_in(
        request.get("app_version"), rules.get("min_version"), rules.get("max_version")
    ):
        return False
    device = request.get("device") or {}
    if rules.get("device_tiers") and device.get("tier") not in rules["device_tiers"]:
        return False
    ram = rules.get("ram_mb")
    if ram:
        value = device.get("ram_mb")
        if not isinstance(value, (int, float)):
            return False
        if (ram.get("min") is not None and value < ram["min"]) or (
            ram.get("max") is not None and value > ram["max"]
        ):
            return False
    days = rules.get("days_since_install")
    if days:
        if installed_days is None:
            return False
        if (days.get("min") is not None and installed_days < days["min"]) or (
            days.get("max") is not None and installed_days > days["max"]
        ):
            return False
    percent = rules.get("random_percent")
    return not (percent and bucket(rules.get("salt", ""), player) >= percent * BUCKETS / 100)


def _audience_match(snapshot, audience_id, request, player, members, installed_days):
    if not audience_id:
        return True
    audience = snapshot["audiences"].get(audience_id)
    if audience is None:
        return False
    if audience.get("behaviour") and audience_id not in members:
        return False
    return static_match(audience.get("static") or {}, request, player, installed_days)


def serve(snapshot, request, player, members, enrolled, installed_days, now, build_keys=None):
    """The answer to one config request (pure: everything it needs is passed in).

    members: the player's audience ids (and PROTECTED, BUYERS); enrolled: {experiment id:
    variant id} from earlier enrolments; build_keys: {key: type} from the build's manifest, or
    None when unknown (then every key is sent)."""
    values = {}
    sources = {}
    variables = snapshot["config"]["variables"]
    settings = snapshot["settings"]
    if settings.get("kill"):
        return {"values": {}, "live": [], "experiments": [], "killed": True, "sources": {}}
    held_out = bucket(settings.get("holdout_salt", ""), player) < (
        float(settings.get("holdout_percent") or 0) * BUCKETS / 100
    )
    for key, spec in variables.items():
        values[key] = spec["default"]
        sources[key] = "holdout" if held_out else "default"
    done = set()
    for override in snapshot["config"]["overrides"]:
        key = override["key"]
        if key in done or key not in variables:
            continue
        if not static_match(override, request, player, installed_days):
            continue
        if not _audience_match(
            snapshot, override.get("audience_id"), request, player, members, installed_days
        ):
            continue
        values[key] = override["value"]
        sources[key] = f"override:{override.get('id') or key}"
        done.add(key)
    assigned = []
    protected = (
        PROTECTED in members
        or any(
            audience.get("protected")
            and _audience_match(snapshot, aid, request, player, members, installed_days)
            for aid, audience in snapshot["audiences"].items()
        )
        or (str(request.get("country") or "").upper() in (settings.get("protect_countries") or []))
    )
    live = snapshot.get("experiments") or []
    # One player, one test: whoever is already in a live test, or gets one here, joins no other.
    # (Players two tests shared before this rule keep both variants.)
    taken = any(experiment["id"] in enrolled for experiment in live)
    for experiment in live:
        if experiment["id"] not in enrolled and (taken or assigned):
            continue
        variant = _variant(
            experiment,
            enrolled.get(experiment["id"]),
            snapshot,
            request,
            player,
            members,
            installed_days,
            now,
            held_out=held_out,
            protected=protected or (BUYERS in members and not experiment.get("include_buyers")),
            build_keys=build_keys,
        )
        if variant is None:
            continue
        for key, value in variant["values"].items():
            if key in variables:
                values[key] = value
                sources[key] = f"test:{experiment['id']}:{variant['id']}"
        assigned.append(
            {"id": experiment["id"], "variant": variant["id"], "keys": experiment["keys"]}
        )
    if build_keys is not None:
        values = {key: value for key, value in values.items() if key in build_keys}
        sources = {key: value for key, value in sources.items() if key in build_keys}
        values = {
            key: value
            for key, value in values.items()
            if not build_keys.get(key) or build_keys[key] == variables[key]["type"]
        }
        sources = {key: value for key, value in sources.items() if key in values}
    return {
        "values": values,
        "live": sorted(key for key in values if variables[key].get("live")),
        "experiments": assigned,
        "killed": False,
        "sources": sources,
    }


def _variant(
    experiment,
    sticky,
    snapshot,
    request,
    player,
    members,
    installed_days,
    now,
    *,
    held_out,
    protected,
    build_keys,
):
    variants = {variant["id"]: variant for variant in experiment["variants"]}
    if build_keys is not None:
        variables = snapshot["config"]["variables"]
        if any(
            key not in build_keys or (build_keys[key] and build_keys[key] != variables[key]["type"])
            for key in experiment["keys"]
        ):
            return None
    if sticky is not None:
        if protected and experiment.get("remove_when_protected"):
            return None
        return variants.get(sticky)
    if held_out or protected or experiment.get("enrol") == "none":
        return None
    if experiment.get("enrol") == "new" and (installed_days is None or installed_days > 0):
        return None
    if not _audience_match(
        snapshot, experiment.get("audience_id"), request, player, members, installed_days
    ):
        return None
    low, high = experiment["range"]
    span = high - low
    ramp_until = experiment.get("ramp_until")
    if ramp_until and now < ramp_until:
        span = max(1, int(span * experiment.get("ramp_percent", 10) / 100))
    if not low <= bucket(experiment["layer_salt"], player) < low + span:
        return None
    pick = bucket(experiment["salt"], player)
    total = sum(variant["weight"] for variant in experiment["variants"])
    edge = 0.0
    for variant in experiment["variants"]:
        edge += variant["weight"] / total * BUCKETS
        if pick < edge:
            return variant
    return experiment["variants"][-1]


class PlayerLimiter:
    """At most `limit` config requests per player per `window` seconds, in this process only
    (a misbehaving client loop must not hammer the database)."""

    def __init__(self, limit=30, window=600, size=200_000):
        self.limit = limit
        self.window = window
        self.size = size
        self._lock = threading.Lock()
        self._seen = {}

    def allow(self, game_id, player):
        import time

        now = time.monotonic()
        key = (game_id, player)
        with self._lock:
            start, count = self._seen.get(key, (now, 0))
            if now - start > self.window:
                start, count = now, 0
            if count >= self.limit:
                return False
            if len(self._seen) >= self.size:
                self._seen = {k: v for k, v in self._seen.items() if now - v[0] <= self.window}
            self._seen[key] = (start, count + 1)
            return True


class SnapshotCache:
    """The ingest process keeps each game's newest snapshot and looks for a newer one at most
    every SNAPSHOT_CHECK_SECONDS."""

    def __init__(self, check_seconds=None):
        self.check_seconds = check_seconds
        self._lock = threading.Lock()
        self._games = {}  # game id -> (looked at, snapshot or None)

    def get(self, storage, game_id):
        now = time.monotonic()
        with self._lock:
            hit = self._games.get(game_id)
        wait = SNAPSHOT_CHECK_SECONDS if self.check_seconds is None else self.check_seconds
        if hit and now - hit[0] < wait:
            return hit[1]
        newest = newest_version(storage, game_id)
        if newest is None:
            snapshot = None
        elif hit and hit[1] and hit[1]["version"] == newest["version"]:
            snapshot = hit[1]
        else:
            snapshot = {
                **_snapshot(storage, game_id, newest["version"]),
                "version": newest["version"],
            }
        with self._lock:
            self._games[game_id] = (now, snapshot)
        return snapshot


def player_of(request):
    return request.get("user_id") or request.get("device_id")


def empty_answer(refresh_seconds=DEFAULT_SETTINGS["refresh_seconds"], *, off=False):
    """No values: the game uses what is built into it, and drops any cached ones."""
    body = {
        "config_version": 0,
        "values": {},
        "live": [],
        "experiments": [],
        "refresh_seconds": refresh_seconds,
    }
    if off:
        body["off"] = True
    return body


def answer(storage, cache, game_id, request, country=None):
    """POST /v1/config for one game (the ingest app)."""
    player = player_of(request)
    if not player:
        raise HTTPException(400, "Send user_id or device_id")
    request = {**request, "country": country or request.get("country")}
    build_keys = register_build(storage, game_id, request)
    snapshot = cache.get(storage, str(game_id))
    if snapshot is None:
        return {**empty_answer(), "_sources": {}, "_outcome": "no_config"}
    from . import audiences, experiments

    members, enrolled = set(), {}
    if not snapshot["settings"].get("kill"):
        members = audiences.memberships(storage, game_id, snapshot, player)
        if snapshot["experiments"]:
            enrolled = experiments.enrolment_of(
                storage, game_id, player, [test["id"] for test in snapshot["experiments"]]
            )
    served = serve(
        snapshot,
        request,
        player,
        members,
        enrolled,
        _installed_days(request),
        timestamp(),
        build_keys,
    )
    return {
        "config_version": snapshot["version"],
        "values": served["values"],
        "live": served["live"],
        "experiments": served["experiments"],
        "refresh_seconds": int(snapshot["settings"].get("refresh_seconds") or 900),
        "_sources": served["sources"],
        "_outcome": "kill-switch" if served["killed"] else "served",
    }


def etag(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


def _installed_days(request):
    """Whole days since the player installed, or None when the game doesn't say: an unknown
    install is never treated as a new one."""
    installed = request.get("installed_at")
    if not isinstance(installed, str):
        return None
    try:
        moment = datetime.fromisoformat(installed.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return max(0, (datetime.now(UTC) - moment).days)


# ---- health


def health(storage, game_id, days=7, now=None):
    """Is config reaching the game: launches on fresh, cached or default values, failures by
    reason and version, and which published versions players are on. Read from the game's own
    REMOTE_CONFIG_ANALYSIS reports (the ones the AVN SDK sends)."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    current = newest_version(storage, game_id)
    rows = storage.records.query(
        """SELECT coalesce(app_version, 'unknown') AS version,
                  params['STATE'] AS state, params['SOURCE'] AS source,
                  params['REASON'] AS reason, params['CONFIG_VERSION'] AS config_version,
                  uniqExact(event_id) AS events
           FROM events
           WHERE game_id = %s AND name = %s AND event_date >= toDate(%s)
             AND client_time >= toDateTime64(%s, 6, 'UTC')
           GROUP BY version, state, source, reason, config_version""",
        [str(game_id), CONFIG_EVENT, since.date().isoformat(), timestamp(since)],
    )
    sources, reasons, by_version, on_version = {}, {}, {}, {}
    applied = failed = rejected = 0
    for row in rows:
        count = int(row["events"])
        # The ads plugin's own Applied events carry no version: they are not config reports.
        if row["state"] == "Applied" and row["config_version"]:
            state = "applied"
            applied += count
            source = row["source"] or "unknown"
            sources[source] = sources.get(source, 0) + count
            key = row["config_version"]
            on_version[key] = on_version.get(key, 0) + count
        elif row["state"] == "FetchFailed" and row["reason"] in FETCH_REASONS:
            state = "failed"
            failed += count
            reasons[row["reason"]] = reasons.get(row["reason"], 0) + count
        elif row["state"] == "Rejected":
            rejected += count
            continue
        else:
            continue
        by_version.setdefault(row["version"], {"applied": 0, "failed": 0})[state] += count
    number = current["version"] if current else None
    return {
        "days": days,
        "published_version": number,
        "reports": applied + failed,
        "applied": applied,
        "failed": failed,
        "rejected_values": rejected,
        "failure_rate": failed / (applied + failed) if applied + failed else None,
        "sources": sources,
        "failure_reasons": reasons,
        "by_app_version": by_version,
        "on_config_version": on_version,
        "builds": builds_list(storage, game_id, limit=20),
        "tests_missing_keys": [],
        "summary": _health_words(applied, failed, sources, number),
    }


def _health_words(applied, failed, sources, version):
    if version is None:
        return "Nothing is published yet, so games use the values built into them."
    if not applied and not failed:
        return (
            "No config reports from the game yet. A build with the new SDK sends "
            "REMOTE_CONFIG_ANALYSIS Applied at each launch."
        )
    fresh = sources.get("fresh", 0)
    text = f"{fresh / applied * 100:.0f}% of launches got fresh config" if applied else ""
    if failed:
        text += f"; {failed / (applied + failed) * 100:.1f}% of fetches failed"
    return text + "."
