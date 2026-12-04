"""A/B tests on Remote Config values: lifecycle, assignment, enrolment, results and safety.

Assignment (remote_config.serve) is deterministic: a player's bucket in the test's layer decides
whether they are in it (each running test of a layer owns its own bucket range, so tests of one
layer never share a player), and a second hash picks the variant by weight. The holdout, the
protected players and builds that don't know the test's keys are never enrolled.

Enrolment is recorded from what the game reports (REMOTE_CONFIG_ANALYSIS `Applied` with
EXPERIMENTS "id:variant,..." and `Exposed` with EXPERIMENT and VARIANT), read from the analytics
facts by the worker. A recorded player keeps their variant for the whole test ("sticky") even if
they later leave the audience. Results count players from the day the config was applied.

Results read the kept per-player day rows (player_lifetime.py), so they agree with Retention and
the money figures elsewhere, and compare every variant with the control (the first variant) using
experiment_stats. Every worker pass also checks each running test's safety metrics and stops a
test whose variant is clearly worse, sending every player back to the control values.
"""

import json
import logging
import math
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException

from . import analytics, experiment_stats, player_lifetime, remote_config
from .models import timestamp
from .remote_config import BUCKETS, audit

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hypothesis TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    definition TEXT NOT NULL,
    salt TEXT NOT NULL,
    layer_lo INTEGER,
    layer_hi INTEGER,
    ramp_until TEXT,
    created_by TEXT NOT NULL,
    via TEXT NOT NULL DEFAULT 'person',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    started_by TEXT,
    ended_at TEXT,
    ended_by TEXT,
    end_reason TEXT,
    decision TEXT,
    weights TEXT
);
CREATE TABLE IF NOT EXISTS experiment_layers (
    layer TEXT PRIMARY KEY,
    salt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_enrolments (
    experiment_id TEXT NOT NULL,
    player TEXT NOT NULL,
    variant TEXT NOT NULL,
    applied_us INTEGER NOT NULL,
    exposed_us INTEGER,
    PRIMARY KEY (experiment_id, player)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS experiment_enrolments_player ON experiment_enrolments(player);
CREATE TABLE IF NOT EXISTS experiment_cursor (
    name TEXT PRIMARY KEY,
    fact_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_results (
    experiment_id TEXT PRIMARY KEY,
    computed_at TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiment_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id TEXT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0
);
"""

CONFIG_EVENT = "REMOTE_CONFIG_ANALYSIS"
LAUNCH_EVENT = "APP_ANALYSIS"
ACTIVE = ("running", "paused")
RAMP_HOURS = 24
RAMP_PERCENT = 10
ENROL_BATCH = 20_000
RESULTS_SECONDS = 1800
STEP_SECONDS = 60
MIN_SAFETY_PLAYERS = 50
SAFETY_CHANCE = 0.99
WIN_CHANCE = 0.95
DAY_US = 86_400_000_000
OUTLIER_QUANTILE = 0.99

# name: (kind, higher is better, days of follow-up a player needs, plain words)
METRICS = {
    "retention_d1": ("rate", True, 1, "came back on day 1"),
    "retention_d3": ("rate", True, 3, "came back on day 3"),
    "retention_d7": ("rate", True, 7, "came back on day 7"),
    "retention_d14": ("rate", True, 14, "came back on day 14"),
    "revenue_d1": ("mean", True, 1, "revenue per player by day 1 (USD)"),
    "revenue_d3": ("mean", True, 3, "revenue per player by day 3 (USD)"),
    "revenue_d7": ("mean", True, 7, "revenue per player by day 7 (USD)"),
    "revenue_d14": ("mean", True, 14, "revenue per player by day 14 (USD)"),
    "payer_d7": ("rate", True, 7, "made a purchase by day 7"),
    "ads_per_day": ("mean", True, 0, "ads shown per active day"),
    "sessions_per_day": ("mean", True, 0, "sessions per active day"),
    "active_days_d7": ("mean", True, 6, "days played in the first week"),
    "level_reached": ("mean", True, 0, "highest level completed"),
    "bad_exit_rate": ("rate", False, 0, "launches after a crash, ANR or memory kill"),
    "config_failure_rate": ("rate", False, 0, "players whose config fetch failed"),
}
PROBLEM_REASONS = (
    "Anr",
    "Crash",
    "CrashNative",
    "DependencyDied",
    "ExcessiveResourceUsage",
    "InitializationFailure",
    "LowMemory",
)

_last_step = {}
_last_results = {}


def install(connection):
    connection.executescript(SCHEMA)


def new_id():
    return "e" + uuid4().hex[:9]


# ---- reading


def _row(row, result=None):
    definition = json.loads(row["definition"])
    item = {
        "id": row["id"],
        "name": row["name"],
        "hypothesis": row["hypothesis"],
        "status": row["status"],
        **definition,
        "created_by": row["created_by"],
        "via": row["via"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": row["started_at"],
        "started_by": row["started_by"],
        "ended_at": row["ended_at"],
        "ended_by": row["ended_by"],
        "end_reason": row["end_reason"],
        "decision": json.loads(row["decision"]) if row["decision"] else None,
        "ramp_until": row["ramp_until"],
        "weights": json.loads(row["weights"]) if row["weights"] else None,
    }
    if result is not None:
        item["summary"] = result.get("summary")
        item["state"] = result.get("state")
        item["players"] = result.get("players")
    return item


def get(connection, experiment_id):
    row = connection.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Test not found")
    return row


def list_experiments(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        results = {
            row["experiment_id"]: json.loads(row["result"])
            for row in connection.execute("SELECT experiment_id, result FROM experiment_results")
        }
        alerts = alerts_list(connection, unseen_only=True)
        rows = connection.execute(
            "SELECT * FROM experiments ORDER BY CASE status WHEN 'running' THEN 0 "
            "WHEN 'paused' THEN 1 WHEN 'draft' THEN 2 WHEN 'ended' THEN 3 ELSE 4 END, "
            "updated_at DESC"
        ).fetchall()
        return {
            "experiments": [_row(row, results.get(row["id"])) for row in rows],
            "alerts": alerts,
        }


def read(storage, game_id, experiment_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        row = get(connection, experiment_id)
        result = connection.execute(
            "SELECT computed_at, result FROM experiment_results WHERE experiment_id=?",
            (experiment_id,),
        ).fetchone()
        item = _row(row)
        item["results"] = (
            {**json.loads(result["result"]), "computed_at": result["computed_at"]}
            if result
            else None
        )
        item["alerts"] = [
            alert for alert in alerts_list(connection) if alert["experiment_id"] == experiment_id
        ]
        return item


def keys_in_use(connection):
    keys = set()
    for row in connection.execute(
        "SELECT definition FROM experiments WHERE status IN ('draft', 'running', 'paused')"
    ):
        for variant in json.loads(row[0])["variants"]:
            keys |= set(variant["values"])
    return keys


def audiences_running(connection):
    found = defaultdict(list)
    for row in connection.execute(
        "SELECT id, name, definition FROM experiments WHERE status IN ('running', 'paused')"
    ):
        audience_id = json.loads(row["definition"]).get("audience_id")
        if audience_id:
            found[audience_id].append(row["name"])
    return found


def _layer_salt(connection, layer):
    row = connection.execute(
        "SELECT salt FROM experiment_layers WHERE layer=?", (layer,)
    ).fetchone()
    if row:
        return row[0]
    salt = uuid4().hex
    connection.execute("INSERT INTO experiment_layers VALUES (?, ?)", (layer, salt))
    return salt


def serving(connection):
    """The running and paused tests as a snapshot carries them (remote_config.serve)."""
    found = []
    for row in connection.execute(
        "SELECT * FROM experiments WHERE status IN ('running', 'paused') ORDER BY started_at"
    ):
        definition = json.loads(row["definition"])
        weights = json.loads(row["weights"]) if row["weights"] else None
        variants = [
            {
                "id": variant["id"],
                "weight": (weights or {}).get(variant["id"], variant["weight"]),
                "values": variant["values"],
            }
            for variant in definition["variants"]
        ]
        found.append(
            {
                "id": row["id"],
                "layer": definition["layer"],
                "layer_salt": _layer_salt(connection, definition["layer"]),
                "salt": row["salt"],
                "range": [row["layer_lo"], row["layer_hi"]],
                "ramp_until": row["ramp_until"],
                "ramp_percent": RAMP_PERCENT,
                "audience_id": definition.get("audience_id"),
                "enrol": "none" if row["status"] == "paused" else definition["enrol"],
                "variants": variants,
                "keys": sorted({key for variant in variants for key in variant["values"]}),
                "remove_when_protected": definition.get("remove_when_protected", True),
            }
        )
    return found


def enrolment_of(connection, player):
    return {
        row[0]: row[1]
        for row in connection.execute(
            "SELECT e.experiment_id, e.variant FROM experiment_enrolments e "
            "JOIN experiments x ON x.id=e.experiment_id "
            "WHERE e.player=? AND x.status IN ('running', 'paused')",
            (player,),
        )
    }


# ---- writing


def save(storage, game_id, body, actor, *, experiment_id=None, via="person"):
    """Create or change a draft test (drafts change nothing for players)."""
    from . import audiences

    definition = body.model_dump(exclude={"name", "hypothesis"})
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if body.audience_id:
            audiences.require(connection, body.audience_id)
        published = (remote_config.latest(connection) or {}).get("config", {}).get("variables", {})
        drafts = remote_config.variables(connection)
        for variant in body.variants:
            for key, value in variant.values.items():
                spec = published.get(key) or drafts.get(key)
                if spec is None:
                    raise HTTPException(400, f"There is no variable called {key}")
                try:
                    variant.values[key] = remote_config.check_spec(spec, value)
                except ValueError as error:
                    raise HTTPException(400, f"{variant.name}: {key} {error}") from None
        definition["variants"] = [variant.model_dump() for variant in body.variants]
        now = timestamp()
        if experiment_id:
            row = get(connection, experiment_id)
            if row["status"] != "draft":
                raise HTTPException(409, "Only a draft can be edited; this test has started")
            before = _row(row)
            connection.execute(
                "UPDATE experiments SET name=?, hypothesis=?, definition=?, updated_at=? "
                "WHERE id=?",
                (body.name, body.hypothesis, json.dumps(definition), now, experiment_id),
            )
        else:
            before = None
            experiment_id = new_id()
            connection.execute(
                """INSERT INTO experiments (id, name, hypothesis, status, definition, salt,
                       created_by, via, created_at, updated_at)
                   VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?)""",
                (
                    experiment_id,
                    body.name,
                    body.hypothesis,
                    json.dumps(definition),
                    uuid4().hex,
                    actor,
                    via,
                    now,
                    now,
                ),
            )
        after = _row(get(connection, experiment_id))
        audit(connection, actor, via, "experiment.save", experiment_id, before, after)
        return after


def delete_draft(storage, game_id, experiment_id, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        row = get(connection, experiment_id)
        if row["status"] != "draft":
            raise HTTPException(409, "Only drafts can be deleted; end a started test instead")
        connection.execute("DELETE FROM experiments WHERE id=?", (experiment_id,))
        audit(connection, actor, "person", "experiment.delete", experiment_id, _row(row))


def _free_range(connection, layer, size, own_id):
    taken = sorted(
        (row["layer_lo"], row["layer_hi"])
        for row in connection.execute(
            "SELECT id, definition, layer_lo, layer_hi FROM experiments "
            "WHERE status IN ('running', 'paused') AND id != ?",
            (own_id,),
        )
        if json.loads(row["definition"])["layer"] == layer and row["layer_lo"] is not None
    )
    start = 0
    for low, high in taken:
        if low - start >= size:
            return start, start + size
        start = max(start, high)
    if BUCKETS - start >= size:
        return start, start + size
    return None


def start(storage, game_id, experiment_id, actor, now=None, note=""):
    """Start (or resume) a test after checking it can run. Returns warnings to show."""
    now = now or datetime.now(UTC)
    warnings = []
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = get(connection, experiment_id)
        definition = json.loads(row["definition"])
        if row["status"] == "paused":
            connection.execute(
                "UPDATE experiments SET status='running', updated_at=? WHERE id=?",
                (timestamp(now), experiment_id),
            )
            audit(connection, actor, "person", "experiment.resume", experiment_id, None, None, note)
            remote_config.refresh(connection, actor, f"Test {row['name']} resumed")
            return {"experiment": _row(get(connection, experiment_id)), "warnings": []}
        if row["status"] != "draft":
            raise HTTPException(409, "This test has already run")
        published = (remote_config.latest(connection) or {}).get("config", {}).get("variables", {})
        keys = sorted({key for v in definition["variants"] for key in v["values"]})
        missing = [key for key in keys if key not in published]
        if missing:
            raise HTTPException(
                409,
                f"Publish the config first: {', '.join(missing)} isn't published yet",
            )
        for variant in definition["variants"]:
            for key, value in variant["values"].items():
                try:
                    remote_config.check_spec(published[key], value)
                except ValueError as error:
                    raise HTTPException(409, f"{variant['name']}: {key} {error}") from None
        if not remote_config.builds_knowing(connection, keys):
            raise HTTPException(
                409,
                "No build of the game reads "
                + ", ".join(keys)
                + " yet. Ship a build that registers these variables first.",
            )
        for other in connection.execute(
            "SELECT id, name, definition FROM experiments "
            "WHERE status IN ('running', 'paused') AND id != ?",
            (experiment_id,),
        ):
            other_definition = json.loads(other["definition"])
            other_keys = {key for v in other_definition["variants"] for key in v["values"]}
            if other_definition["layer"] != definition["layer"] and other_keys & set(keys):
                raise HTTPException(
                    409,
                    f"“{other['name']}” changes {', '.join(sorted(other_keys & set(keys)))} in "
                    f"layer {other_definition['layer']}; put this test in that layer or wait.",
                )
        if definition.get("audience_id"):
            from . import audiences

            audiences.require(connection, definition["audience_id"])
        size = max(1, round(definition["share_percent"] * BUCKETS / 100))
        found = _free_range(connection, definition["layer"], size, experiment_id)
        if found is None:
            raise HTTPException(
                409,
                f"Layer {definition['layer']} has no room for {definition['share_percent']:g}% "
                "more players; lower the share or use another layer.",
            )
        _layer_salt(connection, definition["layer"])
        if _facts_ready(connection):
            # Enrolments are read from config reports sent after this point.
            connection.execute(
                "INSERT OR IGNORE INTO experiment_cursor "
                "SELECT 'config', coalesce(max(id), 0) FROM analytics_facts"
            )
        ramp_until = timestamp(now + timedelta(hours=RAMP_HOURS))
        connection.execute(
            """UPDATE experiments SET status='running', layer_lo=?, layer_hi=?, ramp_until=?,
                   started_at=?, started_by=?, updated_at=? WHERE id=?""",
            (found[0], found[1], ramp_until, timestamp(now), actor, timestamp(now), experiment_id),
        )
        audit(connection, actor, "person", "experiment.start", experiment_id, None, None, note)
        remote_config.refresh(connection, actor, f"Test {row['name']} started")
        result = _row(get(connection, experiment_id))
    try:
        estimate = plan_for(storage, game_id, result)
    except Exception:  # noqa: BLE001 - the plan is advice; a failure must not undo a start
        logger.exception("Planner failed for test %s", experiment_id)
        estimate = None
    if estimate and estimate.get("available") and estimate.get("days_needed"):
        if estimate["days_needed"] > definition["max_days"]:
            warnings.append(
                "At the current traffic this test needs about "
                f"{figure(estimate['days_needed'])} days, "
                f"longer than its {definition['max_days']}-day limit. It will likely end "
                "inconclusive unless the change is bigger than planned."
            )
    return {"experiment": result, "warnings": warnings, "plan": estimate}


def pause(storage, game_id, experiment_id, actor, note=""):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = get(connection, experiment_id)
        if row["status"] != "running":
            raise HTTPException(409, "Only a running test can be paused")
        connection.execute(
            "UPDATE experiments SET status='paused', updated_at=? WHERE id=?",
            (timestamp(), experiment_id),
        )
        audit(connection, actor, "person", "experiment.pause", experiment_id, None, None, note)
        remote_config.refresh(connection, actor, f"Test {row['name']} paused")
        return _row(get(connection, experiment_id))


def end(connection, experiment_id, actor, reason, note="", via="person"):
    """End a test inside the caller's transaction: every player goes back to the control."""
    row = get(connection, experiment_id)
    if row["status"] not in ACTIVE:
        raise HTTPException(409, "This test isn't running")
    now = timestamp()
    connection.execute(
        "UPDATE experiments SET status='ended', ended_at=?, ended_by=?, end_reason=?, "
        "updated_at=? WHERE id=?",
        (now, actor, reason, now, experiment_id),
    )
    audit(connection, actor, via, "experiment.end", experiment_id, None, {"reason": reason}, note)
    remote_config.refresh(connection, actor, f"Test {row['name']} ended ({reason})")


def stop(storage, game_id, experiment_id, actor, note=""):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        end(connection, experiment_id, actor, "lead", note)
        return _row(get(connection, experiment_id))


def decide(storage, game_id, experiment_id, decision, actor):
    """Ship a variant (as new defaults, or as an override for one audience), or close the test
    without shipping. A running test is ended first."""
    from . import audiences, experiment_ai

    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = get(connection, experiment_id)
        if row["status"] in ACTIVE:
            end(connection, experiment_id, actor, "decided", decision.note)
            row = get(connection, experiment_id)
        if row["status"] != "ended":
            raise HTTPException(409, "This test has no decision to make")
        definition = json.loads(row["definition"])
        variants = {variant["id"]: variant for variant in definition["variants"]}
        control = definition["variants"][0]["id"]
        if decision.variant not in variants:
            raise HTTPException(400, "That variant isn't part of this test")
        if decision.variant == control:
            outcome = "kept_control"
        elif decision.audience_id:
            audiences.require(connection, decision.audience_id)
            outcome = "shipped_to_audience"
        else:
            outcome = "shipped"
        values = variants[decision.variant]["values"]
        if outcome != "kept_control" and values:
            _ship(connection, values, decision.audience_id, actor, row["name"])
        record = {
            "outcome": outcome,
            "variant": decision.variant,
            "audience_id": decision.audience_id,
            "note": decision.note,
            "by": actor,
            "at": timestamp(),
        }
        connection.execute(
            "UPDATE experiments SET status='decided', decision=?, updated_at=? WHERE id=?",
            (json.dumps(record), timestamp(), experiment_id),
        )
        audit(
            connection,
            actor,
            "person",
            "experiment.decide",
            experiment_id,
            None,
            record,
            decision.note,
        )
        result = connection.execute(
            "SELECT result FROM experiment_results WHERE experiment_id=?", (experiment_id,)
        ).fetchone()
        item = _row(get(connection, experiment_id))
    experiment_ai.learn_from(
        storage, game_id, item, json.loads(result["result"]) if result else None
    )
    return item


def _ship(connection, values, audience_id, actor, name):
    """Write shipped values into the draft and straight into a published version (keeping the
    rest of the published config as it was, so nobody's unfinished draft goes out with it)."""
    current = remote_config.latest(connection) or {"config": {"variables": {}, "overrides": []}}
    config = json.loads(json.dumps(current["config"]))
    now = timestamp()
    if audience_id:
        added = []
        for key, value in values.items():
            override_id = str(uuid4())
            targeting = {
                "audience_id": audience_id,
                "platforms": [],
                "countries": [],
                "min_version": None,
                "max_version": None,
            }
            connection.execute("UPDATE rc_overrides SET position=position+1")
            connection.execute(
                "INSERT INTO rc_overrides VALUES (?, 0, ?, ?, ?, ?, 1, ?, ?)",
                (
                    override_id,
                    key,
                    json.dumps(value),
                    json.dumps(targeting),
                    f"Shipped from test {name}",
                    now,
                    now,
                ),
            )
            added.append(
                {
                    "id": override_id,
                    "position": 0,
                    "key": key,
                    "value": value,
                    **targeting,
                    "enabled": True,
                }
            )
        config["overrides"] = added + config["overrides"]
    else:
        for key, value in values.items():
            connection.execute(
                "UPDATE rc_variables SET default_value=?, updated_at=? WHERE key=?",
                (json.dumps(value), now, key),
            )
            if key in config["variables"]:
                config["variables"][key]["default"] = value
    snapshot = remote_config.compile_snapshot(connection, config)
    version = remote_config._insert(connection, snapshot, actor, f"Shipped from test {name}")
    audit(
        connection,
        actor,
        "person",
        "publish",
        f"v{version}",
        None,
        {"shipped": values, "audience_id": audience_id},
        f"Shipped from test {name}",
    )


def alerts_list(connection, unseen_only=False):
    sql = "SELECT * FROM experiment_alerts"
    if unseen_only:
        sql += " WHERE seen=0"
    return [dict(row) for row in connection.execute(sql + " ORDER BY id DESC LIMIT 100")]


def mark_alerts_seen(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("UPDATE experiment_alerts SET seen=1 WHERE seen=0")


def _alert(connection, experiment_id, kind, message):
    connection.execute(
        "INSERT INTO experiment_alerts (experiment_id, at, kind, message) VALUES (?, ?, ?, ?)",
        (experiment_id, timestamp(), kind, message),
    )


# ---- enrolment from the game's reports


def _facts_ready(connection):
    ready, layout, _irregular = analytics.facts_state(connection)
    return ready and layout == analytics.SCHEMA_VERSION


def enrol_step(connection, limit=ENROL_BATCH):
    """Read newer REMOTE_CONFIG_ANALYSIS facts and record who got which variant. True when it
    read anything."""
    if not _facts_ready(connection):
        return False
    row = connection.execute("SELECT fact_id FROM experiment_cursor WHERE name='config'").fetchone()
    if row is None:
        return False  # no test has started yet (start() sets the cursor)
    cursor = row[0]
    known = {
        row["id"]: {variant["id"] for variant in json.loads(row["definition"])["variants"]}
        for row in connection.execute(
            "SELECT id, definition FROM experiments WHERE status != 'draft'"
        )
    }
    rows = connection.execute(
        "SELECT id, name, player, client_us, params FROM analytics_facts "
        "WHERE id > ? ORDER BY id LIMIT ?",
        (cursor, limit),
    ).fetchall()
    if not rows:
        return False
    applied = {}
    exposed = {}
    newest = cursor
    for fact in rows:
        newest = fact["id"]
        if fact["name"] != CONFIG_EVENT or not fact["params"] or not fact["player"]:
            continue
        if "EXPERIMENT" not in fact["params"]:
            continue
        try:
            params = json.loads(fact["params"])
        except ValueError:
            continue
        state = params.get("STATE")
        if state == "Applied":
            for pair in str(params.get("EXPERIMENTS") or "").split(","):
                experiment_id, _, variant = pair.strip().partition(":")
                if variant in known.get(experiment_id, ()):
                    key = (experiment_id, fact["player"])
                    if key not in applied or fact["client_us"] < applied[key][1]:
                        applied[key] = (variant, fact["client_us"])
        elif state == "Exposed":
            experiment_id = str(params.get("EXPERIMENT") or "")
            variant = str(params.get("VARIANT") or "")
            if variant in known.get(experiment_id, ()):
                key = (experiment_id, fact["player"])
                applied.setdefault(key, (variant, fact["client_us"]))
                if key not in exposed or fact["client_us"] < exposed[key]:
                    exposed[key] = fact["client_us"]
    connection.execute("BEGIN IMMEDIATE")
    try:
        for (experiment_id, player), (variant, at) in applied.items():
            connection.execute(
                """INSERT INTO experiment_enrolments VALUES (?, ?, ?, ?, NULL)
                   ON CONFLICT(experiment_id, player) DO UPDATE SET
                       applied_us=min(applied_us, excluded.applied_us)""",
                (experiment_id, player, variant, at),
            )
        for (experiment_id, player), at in exposed.items():
            connection.execute(
                "UPDATE experiment_enrolments SET exposed_us=min(coalesce(exposed_us, ?), ?) "
                "WHERE experiment_id=? AND player=?",
                (at, at, experiment_id, player),
            )
        connection.execute(
            "INSERT OR REPLACE INTO experiment_cursor VALUES ('config', ?)", (newest,)
        )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return True


# ---- results


def _day(us):
    return us // DAY_US


def _player_metrics(rows_by_player, start_days, today, summary_levels, failures, launches):
    """Per-player values of every metric, where the player has had time for it."""
    out = defaultdict(dict)
    for player, d0 in start_days.items():
        days = rows_by_player.get(player, {})
        values = out[player]
        for name, (_kind, _higher, horizon, _words) in METRICS.items():
            if name.startswith("retention_d"):
                if d0 + horizon < today:
                    values[name] = 1.0 if days.get(d0 + horizon, (0,))[0] > 0 else 0.0
            elif name.startswith("revenue_d"):
                if d0 + horizon < today:
                    values[name] = sum(day[2] for d, day in days.items() if d0 <= d <= d0 + horizon)
            elif name == "payer_d7":
                if d0 + horizon < today:
                    values[name] = (
                        1.0
                        if any(day[4] > 0 for d, day in days.items() if d0 <= d <= d0 + horizon)
                        else 0.0
                    )
            elif name in ("ads_per_day", "sessions_per_day"):
                active = [day for d, day in days.items() if d >= d0 and day[0] > 0]
                if active:
                    index = 3 if name == "ads_per_day" else 1
                    values[name] = sum(day[index] for day in active) / len(active)
            elif name == "active_days_d7":
                if d0 + horizon < today:
                    values[name] = float(
                        sum(1 for d, day in days.items() if d0 <= d <= d0 + 6 and day[0] > 0)
                    )
            elif name == "level_reached":
                values[name] = float(summary_levels.get(player) or 0)
            elif name == "config_failure_rate":
                values[name] = 1.0 if player in failures else 0.0
            elif name == "bad_exit_rate" and player in launches:
                values[name] = launches[player]
    return out


def _aggregate(values, metric):
    kind = METRICS[metric][0]
    if metric == "bad_exit_rate":
        known = sum(value[1] for value in values)
        problems = sum(value[0] for value in values)
        return {"n": known, "hits": problems, "players": len(values)}
    if kind == "rate":
        return {"n": len(values), "hits": sum(values), "players": len(values)}
    capped = values
    limit = None
    if metric.startswith("revenue"):
        capped, limit = experiment_stats.cap(values, OUTLIER_QUANTILE)
    return {
        "n": len(capped),
        "sum": sum(capped),
        "sumsq": sum(value * value for value in capped),
        "players": len(capped),
        "capped_at": limit,
    }


def _value(side, metric):
    if not side["n"]:
        return None
    if METRICS[metric][0] == "rate":
        return side["hits"] / side["n"]
    return side["sum"] / side["n"]


def compute(connection, experiment, settings=None, now=None, prior=None):
    """Results of one test from its enrolments and the kept player rows (inside one read)."""
    now = now or datetime.now(UTC)
    now_us = int(now.timestamp() * 1_000_000)
    today = _day(now_us)
    variants = [variant["id"] for variant in experiment["variants"]]
    control = variants[0]
    enrolled = {
        row["player"]: (row["variant"], row["applied_us"])
        for row in connection.execute(
            "SELECT player, variant, applied_us FROM experiment_enrolments WHERE experiment_id=?",
            (experiment["id"],),
        )
    }
    counts = Counter(variant for variant, _ in enrolled.values())
    base = {
        "players": sum(counts.values()),
        "by_variant": {variant: counts.get(variant, 0) for variant in variants},
    }
    if not enrolled:
        return {
            **base,
            "available": True,
            "state": "waiting",
            "metrics": {},
            "summary": "No player has reported this test's config yet.",
        }
    start_days = {player: _day(at) for player, (_, at) in enrolled.items()}
    first = min(start_days.values())
    rows_by_player = defaultdict(dict)
    connection.execute("DROP TABLE IF EXISTS temp.x_players")
    connection.execute("CREATE TEMP TABLE x_players (player TEXT PRIMARY KEY)")
    # Filling it opens the read's transaction, so the kept rows below and the facts after them
    # are read from one snapshot (the caller commits).
    connection.executemany(
        "INSERT INTO temp.x_players VALUES (?)", ((player,) for player in enrolled)
    )
    with player_lifetime.reading(connection, settings) as view:
        if view is None:
            connection.execute("DROP TABLE IF EXISTS temp.x_players")
            return {
                **base,
                "available": False,
                "state": "waiting",
                "metrics": {},
                "summary": "The player summaries are catching up; results will follow.",
            }
        for row in connection.execute(
            f"""SELECT d.player, d.day, sum(d.events) AS events, sum(d.starts) AS starts,
                       sum(d.ad_revenue + d.banner_revenue) AS revenue,
                       sum(d.ad_shows) AS ads, sum(d.purchases) AS purchases
                FROM {view.days} AS d
                WHERE d.player IN (SELECT player FROM temp.x_players) AND d.day >= ?
                GROUP BY d.player, d.day""",
            (first,),
        ):
            rows_by_player[row["player"]][row["day"]] = (
                row["events"] or 0,
                row["starts"] or 0,
                row["revenue"] or 0.0,
                row["ads"] or 0,
                row["purchases"] or 0,
            )
        levels = {
            row["player"]: row["completed_level"]
            for row in connection.execute(
                f"SELECT player, completed_level FROM {view.summary} "
                "WHERE player IN (SELECT player FROM temp.x_players)"
            )
        }
    since = min(at for _, at in enrolled.values())
    failures = set()
    launches = {}
    if _facts_ready(connection):
        for row in connection.execute(
            "SELECT player, json_extract(params, '$.STATE') AS state, "
            "json_extract(params, '$.PREV_EXIT_REASON') AS reason, client_us, name "
            "FROM analytics_facts WHERE client_us >= ? AND name IN (?, ?) "
            "AND player IN (SELECT player FROM temp.x_players)",
            (since, CONFIG_EVENT, LAUNCH_EVENT),
        ):
            player = row["player"]
            if row["client_us"] < enrolled[player][1]:
                continue
            if row["name"] == CONFIG_EVENT and row["state"] == "Failed":
                failures.add(player)
            elif row["name"] == LAUNCH_EVENT and row["state"] == "Launch" and row["reason"]:
                problems, known = launches.get(player, (0, 0))
                launches[player] = (
                    problems + (row["reason"] in PROBLEM_REASONS),
                    known + 1,
                )
    connection.execute("DROP TABLE IF EXISTS temp.x_players")
    per_player = _player_metrics(rows_by_player, start_days, today, levels, failures, launches)
    wanted = [experiment["goal"], *(guard["metric"] for guard in experiment["guardrails"])]
    metrics = {}
    for metric in dict.fromkeys(wanted):
        kind, higher, _horizon, words = METRICS[metric]
        sides = {}
        for variant in variants:
            values = [
                per_player[player][metric]
                for player, (assigned, _) in enrolled.items()
                if assigned == variant and metric in per_player[player]
            ]
            sides[variant] = _aggregate(values, metric)
        comparisons = {}
        for variant in variants[1:]:
            result = experiment_stats.compare(
                sides[control],
                sides[variant],
                kind=kind,
                higher_is_better=higher,
                prior=prior if metric == experiment["goal"] else None,
            )
            if result:
                comparisons[variant] = result
        metrics[metric] = {
            "words": words,
            "kind": kind,
            "higher_is_better": higher,
            "values": {variant: _value(side, metric) for variant, side in sides.items()},
            "players": {variant: side["players"] for variant, side in sides.items()},
            "capped_at": {
                variant: side.get("capped_at")
                for variant, side in sides.items()
                if side.get("capped_at") is not None
            },
            "vs_control": comparisons,
        }
    weights = [variant["weight"] for variant in experiment["variants"]]
    ratio_p, mismatch = (None, False)
    if experiment.get("kind") != "bandit":
        ratio_p, mismatch = experiment_stats.sample_ratio(
            weights, [counts.get(variant, 0) for variant in variants]
        )
    slices = _slices(connection, experiment, enrolled, per_player, view_country=None)
    state, summary, recommended = _verdict(experiment, metrics, mismatch, now)
    return {
        **base,
        "available": True,
        "exposed": connection.execute(
            "SELECT count(*) FROM experiment_enrolments WHERE experiment_id=? "
            "AND exposed_us IS NOT NULL",
            (experiment["id"],),
        ).fetchone()[0],
        "metrics": metrics,
        "sample_ratio": {"p_value": ratio_p, "mismatch": mismatch},
        "slices": slices,
        "state": state,
        "summary": summary,
        "recommended": recommended,
    }


def _slices(connection, experiment, enrolled, per_player, view_country=None):
    """The goal metric per platform and per country (top 5), to find winners in one group.
    Slices are for follow-up tests or per-audience shipping; one cut alone proves little."""
    goal = experiment["goal"]
    kind, higher, _h, _w = METRICS[goal]
    variants = [variant["id"] for variant in experiment["variants"]]
    groups = {}
    for row in connection.execute(
        "SELECT player, platform, country FROM player_days WHERE player IN "
        "(SELECT player FROM experiment_enrolments WHERE experiment_id=?) "
        "GROUP BY player",
        (experiment["id"],),
    ):
        groups[row["player"]] = (row["platform"] or "unknown", row["country"] or "unknown")
    by_country = Counter(country for _, country in groups.values())
    top = {country for country, _ in by_country.most_common(5)}
    cuts = defaultdict(lambda: defaultdict(list))
    for player, (variant, _) in enrolled.items():
        if goal not in per_player[player]:
            continue
        platform, country = groups.get(player, ("unknown", "unknown"))
        value = per_player[player][goal]
        cuts[("platform", platform)][variant].append(value)
        cuts[("country", country if country in top else "other")][variant].append(value)
    found = []
    for (dimension, value), sides in cuts.items():
        if dimension == "country" and value == "other":
            continue
        aggregated = {variant: _aggregate(sides.get(variant, []), goal) for variant in variants}
        best = None
        for variant in variants[1:]:
            result = experiment_stats.compare(
                aggregated[variants[0]], aggregated[variant], kind=kind, higher_is_better=higher
            )
            if result and (best is None or result["chance_better"] > best[1]["chance_better"]):
                best = (variant, result)
        found.append(
            {
                "dimension": dimension,
                "value": value,
                "players": sum(side["players"] for side in aggregated.values()),
                "values": {variant: _value(side, goal) for variant, side in aggregated.items()},
                "best_variant": best[0] if best else None,
                "chance_better": best[1]["chance_better"] if best else None,
            }
        )
    found.sort(key=lambda item: -item["players"])
    return found[:12]


def _days_running(experiment, now):
    if not experiment.get("started_at"):
        return 0
    started = datetime.fromisoformat(experiment["started_at"])
    ended = experiment.get("ended_at")
    finish = datetime.fromisoformat(ended) if ended else now
    return max(0, (finish - started).days)


def _verdict(experiment, metrics, mismatch, now):
    """(state, plain summary, recommended variant or None)."""
    goal = metrics.get(experiment["goal"])
    names = {variant["id"]: variant["name"] for variant in experiment["variants"]}
    control = experiment["variants"][0]["id"]
    days = _days_running(experiment, now)
    if mismatch:
        return (
            "broken",
            "Players aren't splitting as planned (sample ratio mismatch), so the results can't "
            "be trusted. Check that every build reads the test's keys and reports Applied.",
            None,
        )
    if not goal or not goal["vs_control"]:
        return "collecting", f"Collecting data: day {days}.", None
    best_id, best = max(goal["vs_control"].items(), key=lambda item: item[1]["chance_better"])
    control_value = goal["values"].get(control) or 0
    relative_loss = (best["expected_loss"] / abs(control_value)) if control_value else None
    pct = f"{best['relative'] * 100:+.1f}%" if best.get("relative") is not None else "n/a"
    chance = best["chance_better"] * 100
    words = goal["words"]
    if days < experiment["min_days"]:
        return (
            "collecting",
            f"Day {days} of at least {experiment['min_days']}. So far {names[best_id]} is "
            f"{pct} on {words} ({chance:.0f}% likely better). Too early to call.",
            None,
        )
    threshold = experiment.get("loss_threshold", 0.002)
    if best["chance_better"] >= WIN_CHANCE and (
        relative_loss is not None and relative_loss <= max(threshold, 0.01)
    ):
        return (
            "winner",
            f"{names[best_id]} wins on {words}: {pct}, {chance:.0f}% likely better than "
            f"{names[control]}.",
            best_id,
        )
    if all(result["chance_better"] <= 1 - WIN_CHANCE for result in goal["vs_control"].values()):
        return (
            "control_wins",
            f"{names[control]} (the current values) is better on {words}; no variant beat it.",
            control,
        )
    if days >= experiment["max_days"]:
        return (
            "inconclusive",
            f"No clear winner after {days} days: {names[best_id]} is {pct} on {words} "
            f"({chance:.0f}% likely better). The difference is smaller than this traffic can "
            "detect.",
            None,
        )
    return (
        "collecting",
        f"Day {days}: {names[best_id]} is {pct} on {words} ({chance:.0f}% likely better). "
        "Not decided yet.",
        None,
    )


def _breaches(experiment, metrics):
    """Safety checks that a variant clearly fails: (variant, metric, words)."""
    found = []
    for guard in experiment["guardrails"]:
        metric = metrics.get(guard["metric"])
        if not metric:
            continue
        control = experiment["variants"][0]["id"]
        control_value = metric["values"].get(control)
        if not control_value:
            continue
        for variant, result in metric["vs_control"].items():
            if min(metric["players"].get(variant, 0), metric["players"].get(control, 0)) < (
                MIN_SAFETY_PLAYERS
            ):
                continue
            sign = 1 if metric["higher_is_better"] else -1
            worse = -sign * result["difference"]
            limit = guard["max_drop"] * abs(control_value)
            se = result["standard_error"]
            chance = (
                (1.0 if worse > limit else 0.0)
                if se == 0
                else experiment_stats.cdf((worse - limit) / se)
            )
            if chance >= SAFETY_CHANCE:
                found.append((variant, guard["metric"], metric["words"]))
    return found


# ---- the planner


def plan_for(storage, game_id, experiment):
    from .experiment_models import PlanQuery

    query = PlanQuery(
        goal=experiment["goal"],
        audience_id=experiment.get("audience_id"),
        share_percent=experiment["share_percent"],
        variants=len(experiment["variants"]),
        enrol=experiment["enrol"],
    )
    return plan(storage, game_id, query)


def plan(storage, game_id, query, now=None):
    """How long a test of this goal would take at the game's current traffic, and the smallest
    change it could detect in its longest allowed run."""
    from . import audiences

    now = now or datetime.now(UTC)
    now_us = int(now.timestamp() * 1_000_000)
    kind, higher, horizon, words = METRICS[query.goal]
    with storage.connect(storage.game_path(game_id)) as connection:
        values = remote_config.settings(connection)
        rules = {}
        if query.audience_id:
            rules = audiences.require(connection, query.audience_id)["rules"]
        with player_lifetime.reading(connection, storage.settings) as view:
            if view is None:
                return {"available": False, "reason": "Player summaries are still being built."}
            players = audiences._players(connection, view, now_us)
            sets = audiences._event_sets(connection, rules, now_us - 30 * DAY_US)
            matched = {
                player_id: player
                for player_id, player in players.items()
                if audiences.matches(rules, player_id, player, now_us, sets, static=True)
            }
            today = _day(now_us)
            # The goal's baseline: players who started 14-44 days ago (they have had time).
            recent = {
                player_id: _day(player["first_us"])
                for player_id, player in matched.items()
                if today - 45 <= _day(player["first_us"]) <= today - 1
            }
            rows_by_player = defaultdict(dict)
            if recent:
                connection.execute("DROP TABLE IF EXISTS temp.x_plan")
                connection.execute("CREATE TEMP TABLE x_plan (player TEXT PRIMARY KEY)")
                connection.executemany(
                    "INSERT INTO temp.x_plan VALUES (?)", ((player,) for player in recent)
                )
                for row in connection.execute(
                    f"""SELECT d.player, d.day, sum(d.events), sum(d.starts),
                               sum(d.ad_revenue + d.banner_revenue), sum(d.ad_shows),
                               sum(d.purchases)
                        FROM {view.days} AS d
                        WHERE d.player IN (SELECT player FROM temp.x_plan)
                        GROUP BY d.player, d.day"""
                ):
                    rows_by_player[row[0]][row[1]] = tuple(value or 0 for value in row[2:])
                connection.execute("DROP TABLE IF EXISTS temp.x_plan")
    levels = {player_id: player["level"] for player_id, player in matched.items()}
    per_player = _player_metrics(rows_by_player, recent, today, levels, set(), {})
    sample = [values_[query.goal] for values_ in per_player.values() if query.goal in values_]
    if query.goal == "bad_exit_rate" or len(sample) < 30:
        return {
            "available": False,
            "reason": (
                f"Only {len(sample)} recent players have a clear answer to “{words}”; "
                "at least 30 are needed to estimate it."
            ),
        }
    if kind == "rate":
        baseline = sum(sample) / len(sample)
        sd = None
    else:
        if query.goal.startswith("revenue"):
            sample, _ = experiment_stats.cap(sample, OUTLIER_QUANTILE)
        baseline, variance = experiment_stats.mean_var(sample)
        sd = variance**0.5
    keep = query.share_percent / 100 * (1 - float(values["holdout_percent"] or 0) / 100)
    new_per_day = (
        sum(1 for player in matched.values() if player["first_us"] >= now_us - 14 * DAY_US) / 14
    )
    active_week = sum(1 for player in matched.values() if player["last_us"] >= now_us - 7 * DAY_US)
    needed = experiment_stats.players_needed(
        kind=kind,
        baseline=baseline,
        change=query.change_percent / 100,
        sd=sd,
        variants=query.variants,
    )
    if query.enrol == "new":
        inflow = new_per_day * keep
        enrol_days = (needed * query.variants / inflow) if inflow and needed else None
    else:
        available = active_week * keep
        enrol_days = 7 if available and needed and available >= needed * query.variants else None
    days_needed = None if enrol_days is None else int(round(enrol_days + horizon + 1))
    reachable = (
        new_per_day * keep * 42 / query.variants
        if query.enrol == "new"
        else active_week * keep / query.variants
    )
    detectable = experiment_stats.detectable_change(
        kind=kind, baseline=baseline, players_per_variant=reachable, sd=sd
    )
    return {
        "available": True,
        "goal": query.goal,
        "words": words,
        "baseline": baseline,
        "sample_players": len(sample),
        "new_players_per_day": round(new_per_day, 1),
        "active_players_7d": active_week,
        "share_after_holdout": round(keep, 3),
        "players_needed_per_variant": needed,
        "days_needed": days_needed,
        "detectable_change_in_42_days": detectable,
        "summary": _plan_words(query, words, baseline, kind, needed, days_needed, detectable),
    }


def figure(value):
    """A number inside a sentence: thousands separators, three significant digits below 1,
    one decimal from 10, none from 1,000, no trailing zeros (1,235 · 12.5 · 1.25 · 0.0213)."""
    if value is None:
        return "n/a"
    value = float(value)
    size = abs(value)
    if size >= 1000:
        digits = 0
    elif size >= 10:
        digits = 1
    elif size >= 1 or size == 0:
        digits = 2
    else:
        digits = 2 - math.floor(math.log10(size))
    value += math.copysign(1e-9 * max(size, 1), value)  # halves round up, not to even
    text = f"{value:,.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _plan_words(query, words, baseline, kind, needed, days, detectable):
    shown = f"{baseline * 100:.1f}%" if kind == "rate" else figure(baseline)
    text = f"Now {shown} {words}. "
    if days is None:
        text += "There isn't enough traffic to finish this test at that size. "
    else:
        text += (
            f"Detecting a {query.change_percent:g}% change needs about {needed:,} players per "
            f"variant: about {days} days. "
        )
    if detectable is not None:
        text += f"In 6 weeks it could detect a change of about {detectable * 100:.0f}% or more."
    return text


# ---- the worker's turn


def step(storage, game_id, now=None, *, force=False):
    """One bounded worker pass for this game: enrolments, audiences, results, safety, ramp end
    and bandit weights. Returns True when it did work."""
    from . import audiences, experiment_ai

    clock = time.monotonic()
    if not force and clock - _last_step.get(game_id, -1e9) < STEP_SECONDS:
        return False
    _last_step[game_id] = clock
    now = now or datetime.now(UTC)
    worked = False
    with storage.connect(storage.game_path(game_id)) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='experiments'"
        ).fetchone():
            return False
        worked |= enrol_step(connection)
        if connection.in_transaction:
            connection.commit()
        worked |= audiences.refresh_step(storage, connection, now, force=force)
        went_live = remote_config._mark_live(connection)
        if connection.in_transaction:
            connection.commit()
        running = connection.execute(
            "SELECT * FROM experiments WHERE status IN ('running', 'paused')"
        ).fetchall()
    for key_name in went_live:
        experiment_ai.trigger(
            storage, game_id, "variable_live", f"The variable {key_name} is now in a build."
        )
    experiment_ai.weekly_review(storage, game_id, now)
    for row in running:
        key = (game_id, row["id"])
        if not force and clock - _last_results.get(key, -1e9) < RESULTS_SECONDS:
            continue
        _last_results[key] = clock
        worked = True
        experiment = _row(row)
        prior = experiment_ai.prior_for(storage, game_id, experiment)
        with storage.connect(storage.game_path(game_id)) as connection:
            previous = connection.execute(
                "SELECT result FROM experiment_results WHERE experiment_id=?", (row["id"],)
            ).fetchone()
            result = compute(connection, experiment, storage.settings, now, prior)
            if connection.in_transaction:
                connection.commit()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR REPLACE INTO experiment_results VALUES (?, ?, ?)",
                (row["id"], timestamp(now), json.dumps(result, default=str)),
            )
            old_state = json.loads(previous["result"]).get("state") if previous else None
            triggers = []
            breaches = _breaches(experiment, result.get("metrics") or {})
            if breaches and row["status"] == "running":
                variant, _metric, words = breaches[0]
                names = {v["id"]: v["name"] for v in experiment["variants"]}
                message = (
                    f"Stopped by a safety check: {names[variant]} was clearly worse on {words}. "
                    "Every player is back on the control values."
                )
                end(connection, row["id"], "safety check", "safety", message, via="system")
                _alert(connection, row["id"], "safety", message)
                triggers.append(("safety", message))
            elif result.get("sample_ratio", {}).get("mismatch") and old_state != "broken":
                message = f"“{row['name']}”: players aren't splitting as planned."
                _alert(connection, row["id"], "sample_ratio", message)
                triggers.append(("sample_ratio", message))
            elif result.get("state") in ("winner", "control_wins", "inconclusive") and (
                old_state != result["state"]
            ):
                message = f"“{row['name']}” is ready to decide: {result['summary']}"
                _alert(connection, row["id"], "decide", message)
                triggers.append(("decision", message))
            if row["status"] == "running" and not breaches:
                if _days_running(experiment, now) >= experiment["max_days"]:
                    end(connection, row["id"], "time limit", "max_days", via="system")
                    _alert(
                        connection,
                        row["id"],
                        "max_days",
                        f"“{row['name']}” reached its {experiment['max_days']}-day limit.",
                    )
                elif experiment.get("kind") == "bandit":
                    _update_weights(connection, experiment, result, now)
            connection.execute("COMMIT")
        for trigger, message in triggers:
            experiment_ai.trigger(storage, game_id, trigger, message, experiment_id=row["id"])
    return worked


def _update_weights(connection, experiment, result, now):
    """A self-adjusting test moves traffic towards the variant doing best on its goal, keeping
    some exploration. Players already enrolled keep their variant."""
    goal = (result.get("metrics") or {}).get(experiment["goal"])
    if not goal or experiment["started_at"] is None:
        return
    variants = experiment["variants"]
    kind = METRICS[experiment["goal"]][0]
    arms = []
    for variant in variants:
        n = goal["players"].get(variant["id"], 0)
        value = goal["values"].get(variant["id"]) or 0.0
        if kind == "rate":
            arms.append({"n": n, "hits": round(value * n)})
        else:
            arms.append({"n": n, "sum": value * n, "sumsq": (value * value) * n * 2})
    if sum(arm["n"] for arm in arms) < 50:
        return
    shares = experiment_stats.thompson_weights(arms, kind=kind, seed=experiment["id"])
    weights = {
        variant["id"]: round(share * 100, 2)
        for variant, share in zip(variants, shares, strict=True)
    }
    connection.execute(
        "UPDATE experiments SET weights=? WHERE id=?",
        (json.dumps(weights), experiment["id"]),
    )
    remote_config.refresh(connection, "self-adjusting test", f"Weights for {experiment['name']}")


def refresh_results(storage, game_id, experiment_id, now=None):
    """Work out one test's results now (no safety actions: those stay with the worker)."""
    from . import experiment_ai

    now = now or datetime.now(UTC)
    with storage.connect(storage.game_path(game_id)) as connection:
        row = get(connection, experiment_id)
        if row["status"] == "draft":
            raise HTTPException(409, "A draft has no results yet")
        enrol_step(connection)
        if connection.in_transaction:
            connection.commit()
    experiment = _row(row)
    prior = experiment_ai.prior_for(storage, game_id, experiment)
    with storage.connect(storage.game_path(game_id)) as connection:
        result = compute(connection, experiment, storage.settings, now, prior)
        if connection.in_transaction:
            connection.commit()
        connection.execute(
            "INSERT OR REPLACE INTO experiment_results VALUES (?, ?, ?)",
            (experiment_id, timestamp(now), json.dumps(result, default=str)),
        )
    return result
