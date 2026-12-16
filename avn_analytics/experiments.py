"""Remote Config test lifecycle and statistical results."""

import json
import logging
import math
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_OID, uuid4, uuid5

from fastapi import HTTPException

from . import audiences, experiment_stats, features, remote_config
from .ch import audience_reads, experiment_reads
from .ch.filters import micros, timestamp_text
from .ch.records import game_lock, stamp
from .models import timestamp
from .remote_config import BUCKETS, audit

logger = logging.getLogger(__name__)

ACTIVE = ("running", "paused")
RAMP_HOURS = 24
ENROL_LAG = timedelta(seconds=30)
ENROL_WINDOW = timedelta(days=1)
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


def _rows(storage, game_id, *, active=False):
    rows = storage.records.rows("experiments", game_id=str(game_id))
    return [row for row in rows if row["status"] in ACTIVE] if active else rows


def get(storage, game_id, experiment_id):
    row = storage.records.one("experiments", game_id=str(game_id), id=experiment_id)
    if row is None:
        raise HTTPException(404, "Test not found")
    return row


def _result(storage, game_id, experiment_id):
    return storage.records.one(
        "experiment_results", game_id=str(game_id), experiment_id=experiment_id
    )


def list_experiments(storage, game_id):
    results = {
        row["experiment_id"]: json.loads(row["result"])
        for row in storage.records.rows("experiment_results", game_id=str(game_id))
    }
    rows = sorted(_rows(storage, game_id), key=lambda row: row["updated_at"], reverse=True)
    order = ["running", "paused", "draft", "ended", "decided"]
    rows.sort(key=lambda row: order.index(row["status"]))
    return {
        "experiments": [_row(row, results.get(row["id"])) for row in rows],
        "alerts": alerts_list(storage, game_id, unseen_only=True),
    }


def read(storage, game_id, experiment_id):
    item = _row(get(storage, game_id, experiment_id))
    result = _result(storage, game_id, experiment_id)
    item["results"] = (
        {**json.loads(result["result"]), "computed_at": result["computed_at"]} if result else None
    )
    item["alerts"] = [
        alert for alert in alerts_list(storage, game_id) if alert["experiment_id"] == experiment_id
    ]
    return item


def keys_in_use(storage, game_id):
    return {
        key
        for row in _rows(storage, game_id)
        if row["status"] in (*ACTIVE, "draft")
        for variant in json.loads(row["definition"])["variants"]
        for key in variant["values"]
    }


def audiences_running(storage, game_id):
    found = defaultdict(list)
    for row in _rows(storage, game_id, active=True):
        if audience_id := json.loads(row["definition"]).get("audience_id"):
            found[audience_id].append(row["name"])
    return found


def _layer_salt(storage, game_id, layer):
    row = storage.records.one("experiment_layers", game_id=str(game_id), layer=layer)
    if row:
        return row["salt"]
    salt = uuid4().hex
    storage.records.write(
        "experiment_layers", [{"game_id": str(game_id), "layer": layer, "salt": salt}]
    )
    return salt


def serving(storage, game_id):
    """The running and paused tests as a snapshot carries them (remote_config.serve)."""
    found = []
    ramp = remote_config.settings(storage, game_id)["ramp_percent"]
    salts = {
        row["layer"]: row["salt"]
        for row in storage.records.rows("experiment_layers", game_id=str(game_id))
    }
    for row in sorted(
        _rows(storage, game_id, active=True), key=lambda row: (row["started_at"], row["id"])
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
                "layer_salt": salts[definition["layer"]],
                "salt": row["salt"],
                "range": [row["layer_lo"], row["layer_hi"]],
                "ramp_until": row["ramp_until"],
                "ramp_percent": ramp,
                "audience_id": definition.get("audience_id"),
                "enrol": "none" if row["status"] == "paused" else definition["enrol"],
                "variants": variants,
                "keys": sorted({key for variant in variants for key in variant["values"]}),
                "remove_when_protected": definition.get("remove_when_protected", True),
            }
        )
    return found


def enrolment_of(storage, game_id, player, test_ids):
    return {
        row["experiment_id"]: row["variant"]
        for row in experiment_reads.enrolments(storage, game_id, player=player, test_ids=test_ids)
    }


def _write(storage, row, **changes):
    changed = {**row, **changes}
    storage.records.write("experiments", [changed])
    return changed


def save(storage, game_id, body, actor, *, experiment_id=None, via="person"):
    """Create or update a draft without changing the published snapshot."""
    game_id = str(game_id)
    if not body.hypothesis.strip():
        raise HTTPException(
            400,
            "Say what you expect and why (the idea). Everyone who reads this test later, "
            "people and agents, starts from it.",
        )
    definition = body.model_dump(exclude={"name", "hypothesis"})
    with game_lock(game_id):
        if body.audience_id:
            audiences.require(storage, game_id, body.audience_id)
        published = (
            (remote_config.latest(storage, game_id) or {}).get("config", {}).get("variables", {})
        )
        drafts = remote_config.variables(storage, game_id)
        for variant in definition["variants"]:
            for key, value in variant["values"].items():
                spec = published.get(key) or drafts.get(key)
                if spec is None:
                    raise HTTPException(400, f"There is no variable called {key}")
                try:
                    variant["values"][key] = remote_config.check_spec(spec, value)
                except ValueError as error:
                    raise HTTPException(400, f"{variant['name']}: {key} {error}") from None
        now = timestamp()
        before = None
        if experiment_id:
            row = get(storage, game_id, experiment_id)
            if row["status"] != "draft":
                raise HTTPException(409, "Only a draft can be edited; this test has started")
            before = _row(row)
        else:
            row = {
                "game_id": game_id,
                "id": new_id(),
                "status": "draft",
                "salt": uuid4().hex,
                "created_by": actor,
                "via": via,
                "created_at": now,
                **dict.fromkeys(
                    (
                        "layer_lo",
                        "layer_hi",
                        "ramp_until",
                        "started_at",
                        "started_by",
                        "ended_at",
                        "ended_by",
                        "end_reason",
                        "decision",
                        "weights",
                    )
                ),
            }
        after = _row(
            _write(
                storage,
                row,
                name=body.name,
                hypothesis=body.hypothesis,
                definition=json.dumps(definition),
                updated_at=now,
            )
        )
        audit(storage, game_id, actor, via, "experiment.save", row["id"], before, after)
        return after


def delete_draft(storage, game_id, experiment_id, actor):
    game_id = str(game_id)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        if row["status"] != "draft":
            raise HTTPException(409, "Only drafts can be deleted; end a started test instead")
        storage.records.write("experiments", [row], deleted=True)
        audit(storage, game_id, actor, "person", "experiment.delete", experiment_id, _row(row))


def _free_range(active, layer, size):
    taken = sorted(
        (row["layer_lo"], row["layer_hi"])
        for row in active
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
    game_id = str(game_id)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        definition = json.loads(row["definition"])
        if row["status"] == "paused":
            row = _write(storage, row, status="running", updated_at=timestamp(now))
            audit(
                storage,
                game_id,
                actor,
                "person",
                "experiment.resume",
                experiment_id,
                None,
                None,
                note,
            )
            remote_config.refresh(storage, game_id, actor, f"Test {row['name']} resumed")
            return {"experiment": _row(row), "warnings": []}
        if row["status"] != "draft":
            raise HTTPException(409, "This test has already run")
        published = (
            (remote_config.latest(storage, game_id) or {}).get("config", {}).get("variables", {})
        )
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
        if not any(
            set(keys) <= set(build["keys"])
            for build in remote_config.builds_list(storage, game_id, limit=remote_config.MAX_BUILDS)
        ):
            raise HTTPException(
                409,
                "No build of the game reads "
                + ", ".join(keys)
                + " yet. Ship a build that registers these variables first.",
            )
        active = _rows(storage, game_id, active=True)
        for other in active:
            other_definition = json.loads(other["definition"])
            other_keys = {key for v in other_definition["variants"] for key in v["values"]}
            if other_definition["layer"] != definition["layer"] and other_keys & set(keys):
                raise HTTPException(
                    409,
                    f"“{other['name']}” changes {', '.join(sorted(other_keys & set(keys)))} in "
                    f"layer {other_definition['layer']}; put this test in that layer or wait.",
                )
        if definition.get("audience_id"):
            audiences.require(storage, game_id, definition["audience_id"])
        size = max(1, round(definition["share_percent"] * BUCKETS / 100))
        found = _free_range(active, definition["layer"], size)
        if found is None:
            raise HTTPException(
                409,
                f"Layer {definition['layer']} has no room for {definition['share_percent']:g}% "
                "more players; lower the share or use another layer.",
            )
        _layer_salt(storage, game_id, definition["layer"])
        if not storage.records.one("experiment_cursor", game_id=game_id, name="config"):
            _save_cursor(storage, game_id, now - ENROL_LAG)
        row = _write(
            storage,
            row,
            status="running",
            layer_lo=found[0],
            layer_hi=found[1],
            ramp_until=(
                timestamp(now + timedelta(hours=RAMP_HOURS))
                if remote_config.settings(storage, game_id)["ramp_percent"] < 100
                else None
            ),
            started_at=timestamp(now),
            started_by=actor,
            updated_at=timestamp(now),
        )
        audit(
            storage, game_id, actor, "person", "experiment.start", experiment_id, None, None, note
        )
        remote_config.refresh(storage, game_id, actor, f"Test {row['name']} started")
        result = _row(row)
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
    game_id = str(game_id)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        if row["status"] != "running":
            raise HTTPException(409, "Only a running test can be paused")
        row = _write(storage, row, status="paused", updated_at=timestamp())
        audit(
            storage, game_id, actor, "person", "experiment.pause", experiment_id, None, None, note
        )
        remote_config.refresh(storage, game_id, actor, f"Test {row['name']} paused")
        return _row(row)


def end(storage, game_id, row, actor, reason, note="", via="person", now=None):
    """End a test under the game's lock."""
    if row["status"] not in ACTIVE:
        raise HTTPException(409, "This test isn't running")
    now = timestamp(now)
    row = _write(
        storage,
        row,
        status="ended",
        ended_at=now,
        ended_by=actor,
        end_reason=reason,
        updated_at=now,
    )
    audit(storage, game_id, actor, via, "experiment.end", row["id"], None, {"reason": reason}, note)
    remote_config.refresh(storage, game_id, actor, f"Test {row['name']} ended ({reason})")
    if reason != "decided":  # a decision writes its own, fuller learning
        from . import experiment_ai

        experiment_ai.learn_from_end(
            storage, game_id, _row(row), _result(storage, game_id, row["id"]), reason, note
        )
    return row


def stop(storage, game_id, experiment_id, actor, note=""):
    game_id = str(game_id)
    with game_lock(game_id):
        return _row(
            end(storage, game_id, get(storage, game_id, experiment_id), actor, "lead", note)
        )


def decide(storage, game_id, experiment_id, decision, actor):
    """Ship a variant to a published version, or record a decision to keep control."""
    game_id = str(game_id)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        if row["status"] not in (*ACTIVE, "ended"):
            raise HTTPException(409, "This test has no decision to make")
        definition = json.loads(row["definition"])
        variants = {variant["id"]: variant for variant in definition["variants"]}
        if decision.variant not in variants:
            raise HTTPException(400, "That variant isn't part of this test")
        control = definition["variants"][0]["id"]
        outcome = "kept_control"
        values = variants[decision.variant]["values"]
        shipment = None
        if decision.variant != control:
            outcome = "shipped_to_audience" if decision.audience_id else "shipped"
            if decision.audience_id:
                audiences.require(storage, game_id, decision.audience_id)
            if values:
                shipment = _prepare_ship(
                    storage, game_id, experiment_id, values, decision.audience_id, row["name"]
                )
        if row["status"] in ACTIVE:
            row = end(storage, game_id, row, actor, "decided", decision.note)
        if shipment:
            _ship(storage, game_id, actor, row["name"], values, decision.audience_id, shipment)
        record = {
            "outcome": outcome,
            "variant": decision.variant,
            "audience_id": decision.audience_id,
            "note": decision.note,
            "by": actor,
            "at": timestamp(),
        }
        audit(
            storage,
            game_id,
            actor,
            "person",
            "experiment.decide",
            experiment_id,
            None,
            record,
            decision.note,
        )
        item = _row(
            _write(
                storage, row, status="decided", decision=json.dumps(record), updated_at=timestamp()
            )
        )
    from . import experiment_ai

    result = _result(storage, game_id, experiment_id)
    experiment_ai.learn_from(
        storage, game_id, item, json.loads(result["result"]) if result else None
    )
    return item


def _prepare_ship(storage, game_id, experiment_id, values, audience_id, name):
    current = remote_config.latest(storage, game_id)
    if not current:
        raise HTTPException(409, "Publish the config first")
    config = current["config"]
    variables = []
    now = timestamp()
    for key, value in values.items():
        current_spec = config["variables"].get(key)
        draft = storage.records.one("rc_variables", game_id=game_id, key=key)
        if current_spec is None or draft is None or draft["archived_at"]:
            raise HTTPException(409, f"Publish {key} before shipping this variant")
        try:
            remote_config.check_spec(current_spec, value)
            remote_config.check_spec(remote_config._variable(draft), value)
        except ValueError as error:
            raise HTTPException(409, f"{key}: the value {error}") from None
        if not audience_id:
            config["variables"][key]["default"] = value
            variables.append({**draft, "default_value": json.dumps(value), "updated_at": now})
    if not audience_id:
        return config, "rc_variables", variables
    rows = remote_config._override_rows(storage, game_id)
    targeting = {
        "audience_id": audience_id,
        "platforms": [],
        "countries": [],
        "min_version": None,
        "max_version": None,
    }
    added = [
        {
            "game_id": game_id,
            "id": str(uuid5(NAMESPACE_OID, f"{game_id}:{experiment_id}:{key}")),
            "position": position,
            "key": key,
            "value": json.dumps(value),
            "targeting": json.dumps(targeting),
            "note": f"Shipped from test {name}",
            "enabled": True,
            "created_at": now,
            "updated_at": now,
        }
        for position, (key, value) in enumerate(reversed(list(values.items())))
    ]
    added_ids = {row["id"] for row in added}
    rows = [row for row in rows if row["id"] not in added_ids]
    new_rows = added + [{**row, "position": i} for i, row in enumerate(rows, len(added))]
    if len(new_rows) > remote_config.MAX_OVERRIDES:
        raise HTTPException(409, f"A game can have at most {remote_config.MAX_OVERRIDES} overrides")
    config["overrides"] = [
        {k: v for k, v in remote_config._override(row).items() if k not in ("note", "updated_at")}
        for row in added
    ] + [
        {**row, "position": i}
        for i, row in enumerate(
            (row for row in config["overrides"] if row["id"] not in added_ids), len(added)
        )
    ]
    return config, "rc_overrides", new_rows


def _ship(storage, game_id, actor, name, values, audience_id, shipment):
    config, table, rows = shipment
    version = remote_config.newest_version(storage, game_id)["version"] + 1
    snapshot = remote_config.compile_snapshot(storage, game_id, config)
    note = f"Shipped from test {name}"
    storage.records.write(table, rows)
    audit(
        storage,
        game_id,
        actor,
        "person",
        "publish",
        f"v{version}",
        None,
        {"shipped": values, "audience_id": audience_id},
        note,
    )
    remote_config._insert(storage, game_id, version, snapshot, actor, note)


def alerts_list(storage, game_id, unseen_only=False):
    seen = storage.records.one("experiment_alerts_seen", game_id=str(game_id))
    mark = seen["seen_through_id"] if seen else 0
    rows = storage.records.query(
        "SELECT id, experiment_id, at, kind, message FROM experiment_alerts "
        "WHERE game_id = %s AND id > %s ORDER BY id DESC LIMIT 100",
        [str(game_id), mark if unseen_only else 0],
    )
    return [{**row, "seen": int(row["id"] <= mark)} for row in rows]


def mark_alerts_seen(storage, game_id):
    with game_lock(str(game_id)):
        alerts = alerts_list(storage, game_id, unseen_only=True)
        if alerts:
            storage.records.write(
                "experiment_alerts_seen",
                [{"game_id": str(game_id), "seen_through_id": alerts[0]["id"]}],
            )


def _alert(storage, game_id, experiment_id, kind, message):
    storage.records.write(
        "experiment_alerts",
        [
            {
                "game_id": str(game_id),
                "id": stamp(),
                "experiment_id": experiment_id,
                "at": timestamp(),
                "kind": kind,
                "message": message,
            }
        ],
    )


def _save_cursor(storage, game_id, through):
    storage.records.write(
        "experiment_cursor",
        [
            {
                "game_id": str(game_id),
                "name": "config",
                "through_server_time": timestamp(through),
            }
        ],
    )


def _assignments(params):
    state = params.get("STATE")
    if state == "Exposed" or (state == "Applied" and params.get("EXPERIMENT")):
        yield params.get("EXPERIMENT"), params.get("VARIANT")
    if state == "Applied":
        for pair in params.get("EXPERIMENTS", "").split(","):
            experiment_id, sep, variant = pair.strip().partition(":")
            if sep:
                yield experiment_id, variant


def enrol_step(storage, game_id, now=None):
    """Read a receipt-time window. The overlap and aggregate writes make retries safe."""
    now = now or datetime.now(UTC)
    record = storage.records.one("experiment_cursor", game_id=str(game_id), name="config")
    if record is None:
        return False
    cursor = datetime.fromisoformat(record["through_server_time"])
    upper = min(now - ENROL_LAG, cursor + ENROL_WINDOW)
    if upper <= cursor:
        return False
    known = {
        row["id"]: (
            {variant["id"] for variant in json.loads(row["definition"])["variants"]},
            micros(row["started_at"]),
        )
        for row in _rows(storage, game_id)
        if row["started_at"]
    }
    applied = defaultdict(dict)
    exposed = defaultdict(dict)
    if not known:
        return False
    first_start = timestamp_text(min(started for _, started in known.values()))
    for event in experiment_reads.reports(storage, game_id, cursor - ENROL_LAG, upper, first_start):
        params = event["params"]
        at = event["client_us"]
        for experiment_id, variant in _assignments(params):
            if experiment_id not in known:
                continue
            variants, started = known[experiment_id]
            if variant not in variants or at < started:
                continue
            key = event["player"], experiment_id
            applied[key].setdefault(variant, at)
            if params.get("STATE") == "Exposed":
                exposed[key].setdefault(variant, at)
    identities = sorted({player for player, _ in applied})
    grouped = defaultdict(list)
    for key in applied:
        grouped[key[0]].append(key)
    changes = []
    for offset in range(0, len(identities), 2000):
        batch = identities[offset : offset + 2000]
        existing = {
            (row["player"], row["experiment_id"]): row["variant"]
            for row in experiment_reads.enrolments(storage, game_id, identities=batch)
        }
        for key in (key for player in batch for key in grouped[player]):
            times = applied[key]
            variant = existing.get(key) or min(times, key=times.get)
            if variant not in times:
                continue
            at = times[variant]
            shown = exposed[key].get(variant)
            changes.append(
                {
                    "game_id": str(game_id),
                    "player": key[0],
                    "experiment_id": key[1],
                    "variant": variant,
                    "applied_at": timestamp_text(at),
                    "exposed_at": timestamp_text(shown) if shown is not None else None,
                }
            )
        storage.records.write("experiment_enrolments", changes)
        changes.clear()
    _save_cursor(storage, game_id, upper)
    return bool(applied)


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


def compute(storage, game_id, experiment, now=None, prior=None, *, goal_arms=None):
    """Results of one test from its enrolments and deduplicated ClickHouse events."""
    now = now or datetime.now(UTC)
    now_us = int(now.timestamp() * 1_000_000)
    today = _day(now_us)
    variants = [variant["id"] for variant in experiment["variants"]]
    control = variants[0]
    rows = experiment_reads.enrolments(storage, game_id, experiment_id=experiment["id"])
    rows = [row for row in rows if micros(row["applied_at"]) <= now_us]
    enrolled = {row["player"]: (row["variant"], micros(row["applied_at"])) for row in rows}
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
    rows_by_player, levels, failures, launches, groups = experiment_reads.outcomes(
        storage, game_id, {player: at for player, (_, at) in enrolled.items()}, now, PROBLEM_REASONS
    )
    per_player = _player_metrics(rows_by_player, start_days, today, levels, failures, launches)
    guard_metrics = [guard["metric"] for guard in experiment["guardrails"]]
    wanted = [experiment["goal"], *guard_metrics]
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
        if goal_arms is not None and metric == experiment["goal"]:
            goal_arms.update(sides)
        comparisons = {}
        for variant in variants[1:]:
            result = experiment_stats.compare(
                sides[control],
                sides[variant],
                kind=kind,
                higher_is_better=higher,
                prior=prior
                if metric == experiment["goal"] and metric not in guard_metrics
                else None,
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
    slices = _slices(experiment, enrolled, per_player, groups)
    state, summary, recommended = _verdict(experiment, metrics, mismatch, now)
    return {
        **base,
        "available": True,
        "exposed": sum(
            row["exposed_at"] is not None and micros(row["exposed_at"]) <= now_us for row in rows
        ),
        "metrics": metrics,
        "sample_ratio": {"p_value": ratio_p, "mismatch": mismatch},
        "slices": slices,
        "state": state,
        "summary": summary,
        "recommended": recommended,
    }


def _slices(experiment, enrolled, per_player, groups):
    """The goal metric per platform and per country (top 5), to find winners in one group.
    Slices are for follow-up tests or per-audience shipping; one cut alone proves little."""
    goal = experiment["goal"]
    kind, higher, _h, _w = METRICS[goal]
    variants = [variant["id"] for variant in experiment["variants"]]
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
        if control_value is None:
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
    now = now or datetime.now(UTC)
    now_us = int(now.timestamp() * 1_000_000)
    kind, higher, horizon, words = METRICS[query.goal]
    values = remote_config.settings(storage, game_id)
    rules = {}
    if query.audience_id:
        rules = {
            **audiences.require(storage, game_id, query.audience_id)["rules"],
            "salt": query.audience_id,
        }
    players = audience_reads.recent_players(storage, game_id, now_us - 30 * DAY_US)
    sets = audience_reads.event_sets(storage, game_id, rules, now_us)
    matched = {
        player_id: player
        for player_id, player in players.items()
        if audiences.matches(rules, player_id, player, now_us, sets, static=True)
    }
    today = _day(now_us)
    cohorts = {
        player_id: player["first_us"]
        for player_id, player in matched.items()
        if today - 45 <= _day(player["first_us"]) < today
    }
    recent = {player: _day(at) for player, at in cohorts.items()}
    rows_by_player, _, failures, launches, _ = experiment_reads.outcomes(
        storage, game_id, cohorts, now, PROBLEM_REASONS
    )
    levels = {player_id: player["level"] for player_id, player in matched.items()}
    per_player = _player_metrics(rows_by_player, recent, today, levels, failures, launches)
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


def _store_result(storage, game_id, experiment_id, result, now):
    storage.records.write(
        "experiment_results",
        [
            {
                "game_id": str(game_id),
                "experiment_id": experiment_id,
                "computed_at": timestamp(now),
                "result": json.dumps(result),
            }
        ],
    )


def _repair_snapshot(storage, game_id):
    snapshot = remote_config.latest(storage, game_id)
    if snapshot is None:
        return False
    wanted = remote_config.compile_snapshot(storage, game_id, snapshot["config"])
    if wanted == {key: snapshot.get(key) for key in wanted}:
        return False
    note = "Restored the published test and audience settings"
    audit(storage, game_id, "system", "system", "experiment.reconcile", reason=note)
    remote_config._insert(storage, game_id, snapshot["version"] + 1, wanted, "system", note)
    return True


def step(storage, game_id, now=None, *, force=False):
    """Paced background pass. Work on the oldest due result first."""
    from . import experiment_ai

    game_id = str(game_id)
    now = now or datetime.now(UTC)
    with game_lock(game_id):
        if not features.enabled(storage, game_id, fresh=True):
            return False
        clock = time.monotonic()
        if not force and clock - _last_step.get(game_id, -1e9) < STEP_SECONDS:
            return False
        worked = audiences.refresh_step(storage, game_id, now, force=force)
        worked |= enrol_step(storage, game_id, now)
        worked |= _repair_snapshot(storage, game_id)
        remote_config._mark_live(storage, game_id)
        worked |= experiment_ai.weekly_review(storage, game_id, now)
        running = _rows(storage, game_id, active=True)
        results = {
            row["experiment_id"]: row
            for row in storage.records.rows("experiment_results", game_id=game_id)
        }
        for row in sorted(
            running, key=lambda row: results.get(row["id"], {}).get("computed_at", "")
        ):
            previous = results.get(row["id"])
            if (
                not force
                and previous
                and micros(now) - micros(previous["computed_at"]) < RESULTS_SECONDS * 1_000_000
            ):
                continue
            _run_result(storage, game_id, row, previous, now)
            worked = True
            if not force:
                break
        _last_step[game_id] = clock
        return worked


def _run_result(storage, game_id, row, previous, now):
    from . import experiment_ai

    experiment = _row(row)
    goal_arms = {}
    result = compute(
        storage,
        game_id,
        experiment,
        now,
        experiment_ai.prior_for(storage, game_id, experiment),
        goal_arms=goal_arms,
    )
    _store_result(storage, game_id, row["id"], result, now)
    old_state = json.loads(previous["result"]).get("state") if previous else None
    breaches = _breaches(experiment, result.get("metrics") or {})
    if breaches and row["status"] == "running":
        variant, _metric, words = breaches[0]
        names = {v["id"]: v["name"] for v in experiment["variants"]}
        message = (
            f"Stopped by a safety check: {names[variant]} was clearly worse on {words}. "
            "Every player is back on the control values."
        )
        end(storage, game_id, row, "safety check", "safety", message, via="system", now=now)
        _alert(storage, game_id, row["id"], "safety", message)
        experiment_ai.trigger(storage, game_id, "safety", message, experiment_id=row["id"])
        return
    if result.get("sample_ratio", {}).get("mismatch") and old_state != "broken":
        message = f"“{row['name']}”: players aren't splitting as planned."
        _alert(storage, game_id, row["id"], "sample_ratio", message)
        experiment_ai.trigger(storage, game_id, "sample_ratio", message, experiment_id=row["id"])
    elif (
        result.get("state") in ("winner", "control_wins", "inconclusive")
        and old_state != result["state"]
    ):
        message = f"“{row['name']}” is ready to decide: {result['summary']}"
        _alert(storage, game_id, row["id"], "decide", message)
        experiment_ai.trigger(storage, game_id, "decision", message, experiment_id=row["id"])
    if row["status"] != "running":
        return
    if _days_running(experiment, now) >= experiment["max_days"]:
        end(storage, game_id, row, "time limit", "max_days", via="system", now=now)
        _alert(
            storage,
            game_id,
            row["id"],
            "max_days",
            f"“{row['name']}” reached its {experiment['max_days']}-day limit.",
        )
    elif experiment.get("kind") == "bandit":
        _update_weights(storage, game_id, row, experiment, goal_arms)


def _update_weights(storage, game_id, row, experiment, goal_arms):
    """Move new traffic toward the best goal outcome, keeping some exploration."""
    if not goal_arms:
        return
    variants = experiment["variants"]
    kind, higher, _, _ = METRICS[experiment["goal"]]
    arms = [goal_arms[variant["id"]] for variant in variants]
    if sum(arm["players"] for arm in arms) < 50 or any(arm["n"] == 0 for arm in arms):
        return
    shares = experiment_stats.thompson_weights(
        arms, kind=kind, higher_is_better=higher, seed=experiment["id"]
    )
    weights = {
        variant["id"]: round(share * 100, 2)
        for variant, share in zip(variants, shares, strict=True)
    }
    if weights == experiment["weights"]:
        return
    _write(storage, row, weights=json.dumps(weights))
    audit(
        storage,
        game_id,
        "system",
        "system",
        "experiment.weights",
        row["id"],
        experiment["weights"],
        weights,
    )
    remote_config.refresh(
        storage, game_id, "self-adjusting test", f"Weights for {experiment['name']}"
    )


def refresh_results(storage, game_id, experiment_id, now=None):
    """Refresh results without applying automatic safety actions."""
    from . import experiment_ai

    game_id = str(game_id)
    now = now or datetime.now(UTC)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        if row["status"] == "draft":
            raise HTTPException(409, "A draft has no results yet")
        enrol_step(storage, game_id, now)
        experiment = _row(row)
        prior = experiment_ai.prior_for(storage, game_id, experiment)
        result = compute(storage, game_id, experiment, now, prior)
        _store_result(storage, game_id, experiment_id, result, now)
        return result
