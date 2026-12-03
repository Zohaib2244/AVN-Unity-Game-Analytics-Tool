"""Remote Config: values a game asks for at launch (and during play), per player.

The pieces, all in the game's own database:

- `rc_variables`: the draft of every variable (type, default, bounds, "live" or launch-only).
- `rc_overrides`: ordered "for these players use this value" rules (an audience, platforms,
  countries, a version range). The first enabled override that matches a key wins.
- `rc_versions`: published snapshots. The game is only ever served a published snapshot, so
  editing the draft changes nothing until someone publishes; every version can be restored.
  A snapshot holds the config (variables + overrides), the game's settings (holdout, kill
  switch, protection), the static rules of the audiences it uses and the running experiments.
  Starting or stopping an experiment, or a setting change, makes a new version that keeps the
  previous version's config part (`refresh`), so it never publishes someone's unfinished draft.
- `rc_builds`: the variables each build says it knows (the manifest the SDK sends), so tests are
  only offered to builds that read their keys.
- `rc_requests`: variables someone (a person or NutBot) wants that no build has yet.
- `rc_audit`: every change, who made it (person, AI or the system) and why.

`serve` answers one request from a compiled snapshot, the player's audience memberships and
their sticky experiment enrolments. It never writes (apart from registering a new build
manifest once), so a slow disk can't slow the game's startup.
"""

import hashlib
import json
import re
import threading
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException

from .experiment_models import check_value
from .models import timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS rc_variables (
    key TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    default_value TEXT NOT NULL,
    min REAL,
    max REAL,
    allowed TEXT,
    live INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'person',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);
CREATE TABLE IF NOT EXISTS rc_overrides (
    id TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    targeting TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rc_builds (
    manifest_hash TEXT PRIMARY KEY,
    platform TEXT,
    app_version TEXT,
    build TEXT,
    keys TEXT NOT NULL,
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rc_versions (
    version INTEGER PRIMARY KEY,
    snapshot TEXT NOT NULL,
    published_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rc_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rc_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    via TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    before TEXT,
    after TEXT,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rc_requests (
    id TEXT PRIMARY KEY,
    key TEXT NOT NULL,
    spec TEXT NOT NULL,
    where_used TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    requested_by TEXT NOT NULL,
    via TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    note TEXT NOT NULL DEFAULT ''
);
"""

DEFAULT_SETTINGS = {
    "holdout_percent": 5.0,
    "holdout_salt": "",
    "kill": False,
    "ai_mode": "off",
    "agent_runs_per_day": 3,
    "refresh_seconds": 900,
    "protect_payers": True,
    "protect_new_paid_days": 7,
    "protect_countries": [],
}
SNAPSHOT_SETTINGS = (
    "holdout_percent",
    "holdout_salt",
    "kill",
    "refresh_seconds",
    "protect_payers",
    "protect_new_paid_days",
    "protect_countries",
)
BUCKETS = 10_000
MAX_VARIABLES = 300
MAX_OVERRIDES = 300
MAX_MANIFEST_KEYS = 500
AUDIT_SHOWN = 200
PROTECTED = "__protected"  # the worker's membership row for protected players
VIA = ("person", "ai", "system")


def install(connection):
    from . import audiences, experiment_ai, experiments

    connection.executescript(SCHEMA)
    audiences.install(connection)
    experiments.install(connection)
    experiment_ai.install_game(connection)


# ---- settings and audit


def settings(connection):
    values = dict(DEFAULT_SETTINGS)
    for row in connection.execute("SELECT key, value FROM rc_settings"):
        if row["key"] in values:
            values[row["key"]] = json.loads(row["value"])
    if not values["holdout_salt"]:
        values["holdout_salt"] = uuid4().hex
        connection.execute(
            "INSERT OR REPLACE INTO rc_settings VALUES ('holdout_salt', ?)",
            (json.dumps(values["holdout_salt"]),),
        )
    return values


def audit(connection, actor, via, action, target="", before=None, after=None, reason=""):
    connection.execute(
        "INSERT INTO rc_audit (at, actor, via, action, target, before, after, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            timestamp(),
            actor,
            via if via in VIA else "person",
            action,
            target,
            None if before is None else json.dumps(before, default=str),
            None if after is None else json.dumps(after, default=str),
            reason or "",
        ),
    )


def audit_log(storage, game_id, limit=AUDIT_SHOWN, target=None):
    with storage.connect(storage.game_path(game_id)) as connection:
        sql = "SELECT * FROM rc_audit"
        args = []
        if target:
            sql += " WHERE target=?"
            args.append(target)
        rows = connection.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [
        {
            **dict(row),
            "before": json.loads(row["before"]) if row["before"] else None,
            "after": json.loads(row["after"]) if row["after"] else None,
        }
        for row in rows
    ]


def save_settings(storage, game_id, changes, actor, via="person"):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        before = settings(connection)
        for key, value in changes.items():
            if value is not None and key in DEFAULT_SETTINGS:
                connection.execute(
                    "INSERT OR REPLACE INTO rc_settings VALUES (?, ?)", (key, json.dumps(value))
                )
        after = settings(connection)
        changed = {key: after[key] for key in after if after[key] != before[key]}
        if changed:
            audit(connection, actor, via, "settings", "settings", before, changed)
            if any(key in SNAPSHOT_SETTINGS for key in changed):
                refresh(connection, actor, "Settings changed")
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


def variables(connection, *, archived=False):
    sql = "SELECT * FROM rc_variables"
    if not archived:
        sql += " WHERE archived_at IS NULL"
    return {row["key"]: _variable(row) for row in connection.execute(sql + " ORDER BY key")}


def save_variable(storage, game_id, spec, actor, via="person", reason=""):
    """Create or change a variable in the draft (nothing reaches players until a publish)."""
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT * FROM rc_variables WHERE key=?", (spec.key,)
        ).fetchone()
        if existing is None:
            count = connection.execute(
                "SELECT count(*) FROM rc_variables WHERE archived_at IS NULL"
            ).fetchone()[0]
            if count >= MAX_VARIABLES:
                raise HTTPException(409, f"A game can have at most {MAX_VARIABLES} variables")
        elif existing["type"] != spec.type and _in_use(connection, spec.key):
            raise HTTPException(
                409, "This variable is used by an override or a test; its type can't change"
            )
        now = timestamp()
        connection.execute(
            """INSERT INTO rc_variables
                   (key, type, default_value, min, max, allowed, live, description, source,
                    created_at, updated_at, archived_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
               ON CONFLICT(key) DO UPDATE SET type=excluded.type,
                   default_value=excluded.default_value, min=excluded.min, max=excluded.max,
                   allowed=excluded.allowed, live=excluded.live,
                   description=excluded.description, updated_at=excluded.updated_at,
                   archived_at=NULL""",
            (
                spec.key,
                spec.type,
                json.dumps(spec.default),
                spec.min,
                spec.max,
                json.dumps(spec.allowed) if spec.allowed else None,
                int(spec.live),
                spec.description,
                via if existing is None else existing["source"],
                now,
                now,
            ),
        )
        _check_overrides(connection, spec.key)
        after = _variable(
            connection.execute("SELECT * FROM rc_variables WHERE key=?", (spec.key,)).fetchone()
        )
        audit(
            connection,
            actor,
            via,
            "variable.save",
            spec.key,
            _variable(existing) if existing else None,
            after,
            reason,
        )
        return after


def archive_variable(storage, game_id, key, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _in_use(connection, key):
            raise HTTPException(409, "Remove its overrides and finish its tests first")
        changed = connection.execute(
            "UPDATE rc_variables SET archived_at=? WHERE key=? AND archived_at IS NULL",
            (timestamp(), key),
        ).rowcount
        if not changed:
            raise HTTPException(404, "Variable not found")
        audit(connection, actor, "person", "variable.archive", key)


def _in_use(connection, key):
    from . import experiments

    if connection.execute("SELECT 1 FROM rc_overrides WHERE key=?", (key,)).fetchone():
        return True
    return key in experiments.keys_in_use(connection)


def _check_overrides(connection, key):
    """After a variable's bounds change, its overrides must still be valid values."""
    row = connection.execute("SELECT * FROM rc_variables WHERE key=?", (key,)).fetchone()
    spec = _variable(row)
    for override in connection.execute("SELECT * FROM rc_overrides WHERE key=?", (key,)):
        try:
            check_spec(spec, json.loads(override["value"]))
        except ValueError as error:
            raise HTTPException(
                409, f"An override of {key} would no longer be valid: the value {error}"
            ) from None


def check_spec(spec, value):
    return check_value(
        spec["type"], value, minimum=spec["min"], maximum=spec["max"], allowed=spec["allowed"]
    )


def value_for(connection, key, value):
    """A value checked against the draft variable it is for; HTTP 400 with the reason if not."""
    row = connection.execute(
        "SELECT * FROM rc_variables WHERE key=? AND archived_at IS NULL", (key,)
    ).fetchone()
    if row is None:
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


def overrides(connection):
    return [
        _override(row)
        for row in connection.execute("SELECT * FROM rc_overrides ORDER BY position, created_at")
    ]


def _targeting(connection, body):
    from . import audiences

    if body.audience_id:
        audiences.require(connection, body.audience_id)
    return {
        "audience_id": body.audience_id,
        "platforms": [value.lower() for value in body.platforms],
        "countries": [value.upper() for value in body.countries],
        "min_version": body.min_version,
        "max_version": body.max_version,
    }


def save_override(storage, game_id, body, actor, override_id=None, via="person", reason=""):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        value = value_for(connection, body.key, body.value)
        targeting = _targeting(connection, body)
        now = timestamp()
        before = None
        if override_id:
            row = connection.execute(
                "SELECT * FROM rc_overrides WHERE id=?", (override_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Override not found")
            before = _override(row)
            connection.execute(
                "UPDATE rc_overrides SET key=?, value=?, targeting=?, note=?, enabled=?, "
                "updated_at=? WHERE id=?",
                (
                    body.key,
                    json.dumps(value),
                    json.dumps(targeting),
                    body.note,
                    int(body.enabled),
                    now,
                    override_id,
                ),
            )
        else:
            if (
                connection.execute("SELECT count(*) FROM rc_overrides").fetchone()[0]
                >= MAX_OVERRIDES
            ):
                raise HTTPException(409, f"A game can have at most {MAX_OVERRIDES} overrides")
            override_id = str(uuid4())
            position = connection.execute(
                "SELECT coalesce(max(position), 0) + 1 FROM rc_overrides"
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO rc_overrides VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    override_id,
                    position,
                    body.key,
                    json.dumps(value),
                    json.dumps(targeting),
                    body.note,
                    int(body.enabled),
                    now,
                    now,
                ),
            )
        after = _override(
            connection.execute("SELECT * FROM rc_overrides WHERE id=?", (override_id,)).fetchone()
        )
        audit(connection, actor, via, "override.save", body.key, before, after, reason)
        return after


def delete_override(storage, game_id, override_id, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        row = connection.execute("SELECT * FROM rc_overrides WHERE id=?", (override_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Override not found")
        connection.execute("DELETE FROM rc_overrides WHERE id=?", (override_id,))
        audit(connection, actor, "person", "override.delete", row["key"], _override(row))


def order_overrides(storage, game_id, ids, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        known = {row[0] for row in connection.execute("SELECT id FROM rc_overrides")}
        if set(ids) != known:
            raise HTTPException(400, "Send every override once, in the new order")
        for position, override_id in enumerate(ids, 1):
            connection.execute(
                "UPDATE rc_overrides SET position=? WHERE id=?", (position, override_id)
            )
        audit(connection, actor, "person", "override.order", "", None, ids)
        return overrides(connection)


# ---- publishing


def latest(connection):
    row = connection.execute(
        "SELECT version, snapshot, published_at, actor, note FROM rc_versions "
        "ORDER BY version DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {**json.loads(row["snapshot"]), "version": row["version"]}


def draft_config(connection):
    return {
        "variables": {
            key: {name: spec[name] for name in ("type", "default", "min", "max", "allowed", "live")}
            for key, spec in variables(connection).items()
        },
        "overrides": [
            {key: value for key, value in override.items() if key not in ("note", "updated_at")}
            for override in overrides(connection)
            if override["enabled"]
        ],
    }


def compile_snapshot(connection, config):
    """A whole snapshot from a config part plus the current settings, audiences and tests."""
    from . import audiences, experiments

    values = settings(connection)
    running = experiments.serving(connection)
    used = {o["audience_id"] for o in config["overrides"] if o.get("audience_id")}
    used |= {e["audience_id"] for e in running if e.get("audience_id")}
    return {
        "config": config,
        "settings": {key: values[key] for key in SNAPSHOT_SETTINGS},
        "audiences": audiences.static_rules(connection, used),
        "experiments": running,
    }


def _insert(connection, snapshot, actor, note):
    version = connection.execute(
        "SELECT coalesce(max(version), 0) + 1 FROM rc_versions"
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO rc_versions VALUES (?, ?, ?, ?, ?)",
        (version, json.dumps(snapshot, separators=(",", ":")), timestamp(), actor, note),
    )
    return version


def publish(storage, game_id, actor, note="", expected_version=None, via="person"):
    """Make the draft config what players get."""
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = latest(connection)
        if expected_version is not None and (current or {}).get("version", 0) != expected_version:
            raise HTTPException(
                409, "Someone published in the meantime. Reload to see their changes first."
            )
        config = draft_config(connection)
        _validate_config(config)
        snapshot = compile_snapshot(connection, config)
        version = _insert(connection, snapshot, actor, note)
        audit(
            connection,
            actor,
            via,
            "publish",
            f"v{version}",
            None,
            diff((current or {}).get("config"), config),
            note,
        )
        return {"version": version, "changes": diff((current or {}).get("config"), config)}


def refresh(connection, actor, note):
    """A new version with the same config part, for test and setting changes (inside the
    caller's transaction). Before anything was published, the config part is empty."""
    current = latest(connection)
    config = (current or {}).get("config") or {"variables": {}, "overrides": []}
    snapshot = compile_snapshot(connection, config)
    return _insert(connection, snapshot, actor, note)


def rollback(storage, game_id, version, actor, note=""):
    """Make an older version's config current again (as a new version; history is kept)."""
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT snapshot FROM rc_versions WHERE version=?", (version,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "That version doesn't exist")
        old = json.loads(row["snapshot"])["config"]
        current = latest(connection)
        snapshot = compile_snapshot(connection, old)
        new = _insert(connection, snapshot, actor, note or f"Restored version {version}")
        audit(
            connection,
            actor,
            "person",
            "rollback",
            f"v{new}",
            None,
            diff((current or {}).get("config"), old),
            note or f"Restored version {version}",
        )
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
        elif before != spec:
            changes.append(
                {
                    "what": "variable changed",
                    "key": key,
                    "before": before.get("default"),
                    "after": spec["default"],
                    "details": sorted(k for k in spec if spec.get(k) != before.get(k)),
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
    with storage.connect(storage.game_path(game_id)) as connection:
        rows = connection.execute(
            "SELECT version, published_at, actor, note FROM rc_versions "
            "ORDER BY version DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def overview(storage, game_id):
    """The Config page: the draft, what is published, the unpublished changes and the builds."""
    with storage.connect(storage.game_path(game_id)) as connection:
        current = latest(connection)
        config = draft_config(connection)
        builds = builds_list(connection)
        return {
            "variables": list(variables(connection).values()),
            "overrides": overrides(connection),
            "published_version": (current or {}).get("version"),
            "unpublished": diff((current or {}).get("config"), config),
            "settings": public_settings(settings(connection)),
            "builds": builds,
            "requests": requests_list(connection),
        }


# ---- builds and their manifests


def builds_list(connection, limit=30):
    rows = connection.execute(
        "SELECT * FROM rc_builds ORDER BY first_seen DESC LIMIT ?", (limit,)
    ).fetchall()
    return [
        {
            "platform": row["platform"],
            "app_version": row["app_version"],
            "build": row["build"],
            "keys": sorted(json.loads(row["keys"])),
            "first_seen": row["first_seen"],
        }
        for row in rows
    ]


def builds_knowing(connection, keys):
    """(platform, app_version, build) of every build whose manifest has all these keys."""
    keys = set(keys)
    found = []
    for row in connection.execute("SELECT platform, app_version, build, keys FROM rc_builds"):
        if keys <= set(json.loads(row["keys"])):
            found.append((row["platform"], row["app_version"], row["build"]))
    return found


def _manifest_keys(manifest):
    keys = {}
    for item in (manifest or {}).get("keys") or []:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", item["key"]):
                keys[item["key"]] = str(item.get("type") or "")[:8]
        if len(keys) >= MAX_MANIFEST_KEYS:
            break
    return keys


def register_build(connection, request):
    """Remember a build's manifest the first time it is seen; returns its keys or None."""
    manifest = request.get("manifest") or {}
    digest = str(manifest.get("hash") or "")[:128]
    keys = _manifest_keys(manifest)
    if not digest:
        if not keys:
            return None
        digest = hashlib.sha256(json.dumps(sorted(keys.items())).encode()).hexdigest()
    row = connection.execute(
        "SELECT keys FROM rc_builds WHERE manifest_hash=?", (digest,)
    ).fetchone()
    if row is not None:
        return json.loads(row["keys"])
    if not keys:
        return None  # a hash the server hasn't seen and no keys: answer with every key
    connection.execute(
        "INSERT OR IGNORE INTO rc_builds VALUES (?, ?, ?, ?, ?, ?)",
        (
            digest,
            str(request.get("platform") or "")[:32] or None,
            str(request.get("app_version") or "")[:32] or None,
            str(request.get("build") or "")[:32] or None,
            json.dumps(keys),
            timestamp(),
        ),
    )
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


def requests_list(connection):
    _mark_live(connection)
    return [
        _request(row)
        for row in connection.execute(
            "SELECT * FROM rc_requests ORDER BY CASE status WHEN 'requested' THEN 0 "
            "WHEN 'accepted' THEN 1 ELSE 2 END, created_at DESC LIMIT 200"
        )
    ]


def _mark_live(connection):
    """An accepted request whose key a build now reports is live. Returns the keys that went
    live just now."""
    accepted = connection.execute(
        "SELECT id, key FROM rc_requests WHERE status='accepted'"
    ).fetchall()
    went_live = []
    for row in accepted:
        if builds_knowing(connection, [row["key"]]):
            connection.execute("UPDATE rc_requests SET status='live' WHERE id=?", (row["id"],))
            went_live.append(row["key"])
    return went_live


def request_variable(storage, game_id, body, actor, via="person"):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            "SELECT 1 FROM rc_requests WHERE key=? AND status IN ('requested', 'accepted')",
            (body.key,),
        ).fetchone():
            raise HTTPException(409, f"{body.key} is already requested")
        if connection.execute(
            "SELECT 1 FROM rc_variables WHERE key=? AND archived_at IS NULL", (body.key,)
        ).fetchone():
            raise HTTPException(409, f"{body.key} already exists")
        request_id = str(uuid4())
        spec = body.model_dump(exclude={"where_used", "why"})
        connection.execute(
            "INSERT INTO rc_requests VALUES (?, ?, ?, ?, ?, ?, ?, 'requested', ?, NULL, NULL, '')",
            (
                request_id,
                body.key,
                json.dumps(spec),
                body.where_used,
                body.why,
                actor,
                via,
                timestamp(),
            ),
        )
        audit(connection, actor, via, "request.create", body.key, None, spec, body.why)
        return _request(
            connection.execute("SELECT * FROM rc_requests WHERE id=?", (request_id,)).fetchone()
        )


def decide_request(storage, game_id, request_id, decision, actor):
    """Accept (the variable joins the draft, for a developer to add to the game) or decline."""
    from .experiment_models import VariableSpec

    with storage.connect(storage.game_path(game_id)) as connection:
        row = connection.execute("SELECT * FROM rc_requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Request not found")
        if row["status"] != "requested":
            raise HTTPException(409, "This request was already decided")
        connection.execute(
            "UPDATE rc_requests SET status=?, decided_by=?, decided_at=?, note=? WHERE id=?",
            (decision.status, actor, timestamp(), decision.note, request_id),
        )
        audit(
            connection,
            actor,
            "person",
            f"request.{decision.status}",
            row["key"],
            None,
            None,
            decision.note,
        )
        via = row["via"]
    if decision.status == "accepted":
        save_variable(
            storage,
            game_id,
            VariableSpec(**json.loads(row["spec"])),
            actor,
            via="ai" if via == "ai" else "person",
            reason="Accepted request",
        )
    with storage.connect(storage.game_path(game_id)) as connection:
        return _request(
            connection.execute("SELECT * FROM rc_requests WHERE id=?", (request_id,)).fetchone()
        )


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

    members: the player's audience ids (and PROTECTED); enrolled: {experiment id: variant id}
    from earlier enrolments; build_keys: {key: type} from the build's manifest, or None when
    unknown (then every key is sent)."""
    values = {}
    variables = snapshot["config"]["variables"]
    settings = snapshot["settings"]
    if settings.get("kill"):
        return {"values": {}, "live": [], "experiments": [], "killed": True}
    for key, spec in variables.items():
        values[key] = spec["default"]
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
        done.add(key)
    assigned = []
    held_out = bucket(settings.get("holdout_salt", ""), player) < (
        float(settings.get("holdout_percent") or 0) * BUCKETS / 100
    )
    protected = PROTECTED in members or (
        str(request.get("country") or "").upper() in (settings.get("protect_countries") or [])
    )
    for experiment in snapshot.get("experiments") or []:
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
            protected=protected,
            build_keys=build_keys,
        )
        if variant is None:
            continue
        for key, value in variant["values"].items():
            if key in variables:
                values[key] = value
        assigned.append({"id": experiment["id"], "variant": variant["id"]})
    if build_keys is not None:
        values = {key: value for key, value in values.items() if key in build_keys}
        values = {
            key: value
            for key, value in values.items()
            if not build_keys.get(key) or build_keys[key] == variables[key]["type"]
        }
    return {
        "values": values,
        "live": sorted(key for key in values if variables[key].get("live")),
        "experiments": assigned,
        "killed": False,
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
    if build_keys is not None and not set(experiment["keys"]) <= set(build_keys):
        return None  # this build can't read the test's keys
    if sticky is not None:
        if protected and experiment.get("remove_when_protected"):
            return None
        return variants.get(sticky)
    if held_out or protected:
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
    """The ingest process keeps each game's newest snapshot; a version check per request (one
    indexed read) tells it when to load a newer one."""

    def __init__(self):
        self._lock = threading.Lock()
        self._games = {}

    def get(self, connection, game_id):
        row = connection.execute("SELECT max(version) FROM rc_versions").fetchone()
        version = row[0] if row else None
        if version is None:
            return None
        with self._lock:
            cached = self._games.get(game_id)
            if cached and cached["version"] == version:
                return cached
        snapshot = latest(connection)
        with self._lock:
            self._games[game_id] = snapshot
        return snapshot


def player_of(request):
    return request.get("user_id") or request.get("device_id")


def answer(storage, cache, game_id, request, country=None):
    """POST /v1/config for one game (the ingest app). Returns (status, body, etag)."""
    from . import experiments

    player = player_of(request)
    if not player:
        raise HTTPException(400, "Send user_id or device_id")
    request = {**request, "country": country or request.get("country")}
    path = storage.game_path(game_id)
    with storage.connect(path) as connection:
        snapshot = cache.get(connection, game_id)
        build_keys = register_build(connection, request)
        if snapshot is None:
            return {
                "config_version": 0,
                "values": {},
                "live": [],
                "experiments": [],
                "refresh_seconds": DEFAULT_SETTINGS["refresh_seconds"],
            }
        members = {
            row[0]
            for row in connection.execute(
                "SELECT audience_id FROM audience_members WHERE player=?", (player,)
            )
        }
        enrolled = experiments.enrolment_of(connection, player)
        installed_days = _installed_days(connection, request, player)
    now = timestamp()
    served = serve(snapshot, request, player, members, enrolled, installed_days, now, build_keys)
    body = {
        "config_version": snapshot["version"],
        "values": served["values"],
        "live": served["live"],
        "experiments": served["experiments"],
        "refresh_seconds": int(snapshot["settings"].get("refresh_seconds") or 900),
    }
    return body


def etag(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


def _installed_days(connection, request, player):
    """Whole days since the player installed: from the request, else the first event seen."""
    now = datetime.now(UTC)
    installed = request.get("installed_at")
    if isinstance(installed, str):
        try:
            moment = datetime.fromisoformat(installed.replace("Z", "+00:00"))
            if moment.tzinfo is not None:
                return max(0, (now - moment).days)
        except ValueError:
            pass
    try:
        row = connection.execute(
            "SELECT first_us FROM player_summary WHERE player=?", (player,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - the kept rows may not exist yet
        row = None
    if row is None:
        return 0  # never seen: a new player
    return max(0, int((now.timestamp() * 1_000_000 - row[0]) // 86_400_000_000))


# ---- health


def health(storage, game_id, days=7, now=None):
    """Is config reaching the game: launches on fresh, cached or default values, failures by
    reason and version, which published versions players are on, and builds that can't read a
    running test's keys. Read from the game's own REMOTE_CONFIG_ANALYSIS reports."""
    from . import analytics, experiments

    now = now or datetime.now(UTC)
    since = int(now.timestamp() * 1_000_000) - days * 86_400_000_000
    with storage.connect(storage.game_path(game_id)) as connection:
        current = latest(connection)
        ready, layout, _irregular = analytics.facts_state(connection)
        rows = []
        if ready and layout == analytics.SCHEMA_VERSION:
            rows = connection.execute(
                """SELECT coalesce(app_version, 'unknown') AS version,
                          json_extract(params, '$.STATE') AS state,
                          json_extract(params, '$.SOURCE') AS source,
                          json_extract(params, '$.REASON') AS reason,
                          json_extract(params, '$.CONFIG_VERSION') AS config_version,
                          count(*) AS events, count(DISTINCT player) AS players
                   FROM analytics_facts WHERE name=? AND client_us >= ?
                   GROUP BY 1, 2, 3, 4, 5""",
                (experiments.CONFIG_EVENT, since),
            ).fetchall()
        running = experiments.serving(connection)
        builds = builds_list(connection, limit=100)
    sources, reasons, by_version, on_version = {}, {}, {}, {}
    applied = failed = 0
    for row in rows:
        version = by_version.setdefault(row["version"], {"applied": 0, "failed": 0})
        if row["state"] == "Applied":
            applied += row["events"]
            version["applied"] += row["events"]
            source = str(row["source"] or "unknown")
            sources[source] = sources.get(source, 0) + row["events"]
            if row["config_version"] is not None:
                key = str(row["config_version"])
                on_version[key] = on_version.get(key, 0) + row["events"]
        elif row["state"] == "Failed":
            failed += row["events"]
            version["failed"] += row["events"]
            reason = str(row["reason"] or "unknown")
            reasons[reason] = reasons.get(reason, 0) + row["events"]
    blind = []
    versions_seen = set(by_version)
    for experiment in running:
        knowing = {
            build["app_version"]
            for build in builds
            if set(experiment["keys"]) <= set(build["keys"])
        }
        missing = sorted(v for v in versions_seen if v not in knowing and v != "unknown")
        if missing:
            blind.append(
                {
                    "experiment_id": experiment["id"],
                    "keys": experiment["keys"],
                    "versions_without_keys": missing,
                }
            )
    return {
        "days": days,
        "published_version": (current or {}).get("version"),
        "reports": applied + failed,
        "applied": applied,
        "failed": failed,
        "failure_rate": failed / (applied + failed) if applied + failed else None,
        "sources": sources,
        "failure_reasons": reasons,
        "by_app_version": by_version,
        "on_config_version": on_version,
        "builds": builds[:20],
        "tests_missing_keys": blind,
        "summary": _health_words(applied, failed, sources, (current or {}).get("version")),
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
