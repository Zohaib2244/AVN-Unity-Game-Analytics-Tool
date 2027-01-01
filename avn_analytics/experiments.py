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

# Live on players: they keep their variant. A finishing test reached its longest length: it takes
# no new players and waits for the last ones' goal window, so it no longer holds their place.
ACTIVE = ("running", "paused", "finishing")
HOLDING = ("running", "paused")  # takes a share of the players and one of tests_at_once
MAX_DAYS = 180
LAYER = "main"  # every test shares one set of buckets: a player is in one test at a time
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
    if row["status"] in ACTIVE:
        item["ends_at"], item["results_at"] = _ends(row["started_at"], definition)
    if result is not None:
        item["summary"] = result.get("summary")
        item["state"] = result.get("state")
        item["players"] = result.get("players")
    return item


def _ends(started_at, definition):
    """(when a started test stops taking players, when its final verdict comes), both UTC.

    A player's goal is known once the UTC day `horizon` days after the day they joined is over, so
    the verdict waits that long after the last join. Goals without a window end at once."""
    closes = datetime.fromisoformat(started_at) + timedelta(days=definition["max_days"])
    horizon = METRICS[definition["goal"]][2]
    if not horizon:
        return timestamp(closes), timestamp(closes)
    day = closes.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return timestamp(closes), timestamp(day + timedelta(days=horizon + 1))


def _holding(rows):
    return [row for row in rows if row["status"] in HOLDING]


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
    from . import experiment_queue

    rows = sorted(_rows(storage, game_id), key=lambda row: row["updated_at"], reverse=True)
    order = ["running", "finishing", "paused", "draft", "ended", "decided"]
    rows.sort(key=lambda row: order.index(row["status"]))
    return {
        "experiments": [_row(row, results.get(row["id"])) for row in rows],
        "alerts": alerts_list(storage, game_id, unseen_only=True),
        "queue": experiment_queue.state(storage, game_id),
    }


def read(storage, game_id, experiment_id):
    from . import experiment_queue

    item = _row(get(storage, game_id, experiment_id))
    item["queue"] = experiment_queue.place(storage, game_id, experiment_id)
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
    """{audience id: names of the tests that reach players with it, or will by themselves}."""
    from . import experiment_queue

    found = defaultdict(list, experiment_queue.audience_names(storage, game_id))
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
    buyers = audiences.buyer_audiences(storage, game_id)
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
                "enrol": definition["enrol"] if row["status"] == "running" else "none",
                "variants": variants,
                "keys": sorted({key for variant in variants for key in variant["values"]}),
                "remove_when_protected": definition.get("remove_when_protected", True),
                "include_buyers": bool(definition.get("include_buyers"))
                or definition.get("audience_id") in buyers,
            }
        )
        if row["status"] == "finishing":
            found[-1]["finishing"] = True  # the history tells it apart from a pause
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


def _change_queued(storage, game_id, experiment_id, manages):
    """A queued test starts by itself, so only someone who may start it can change it."""
    from . import experiment_queue

    if not manages and experiment_queue.holds(storage, game_id, experiment_id):
        raise HTTPException(403, "This test is in the queue; only a lead can change it")


def save(storage, game_id, body, actor, *, experiment_id=None, via="person", manages=True):
    """Create or update a draft without changing the published snapshot."""
    game_id = str(game_id)
    if not body.hypothesis.strip():
        raise HTTPException(
            400,
            "Say what you expect and why (the idea). Everyone who reads this test later, "
            "people and agents, starts from it.",
        )
    definition = {**body.model_dump(exclude={"name", "hypothesis"}), "layer": LAYER}
    with game_lock(game_id):
        if body.audience_id:
            audience = audiences.require(storage, game_id, body.audience_id)
            if body.enrol == "new" and audiences.only_buyers(audience):
                raise HTTPException(
                    400,
                    f"{audience['name']} are known only after they buy, so a test of them takes "
                    "all players, not new players",
                )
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
            _change_queued(storage, game_id, experiment_id, manages)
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


def delete_draft(storage, game_id, experiment_id, actor, *, manages=True):
    from . import experiment_queue

    game_id = str(game_id)
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        if row["status"] != "draft":
            raise HTTPException(409, "Only drafts can be deleted; end a started test instead")
        _change_queued(storage, game_id, experiment_id, manages)
        experiment_queue.drop(storage, game_id, experiment_id)
        storage.records.write("experiments", [row], deleted=True)
        audit(storage, game_id, actor, "person", "experiment.delete", experiment_id, _row(row))


def _buckets(percent):
    return max(1, round(percent * BUCKETS / 100))


def _even_shares(wanted):
    """Split 100% of players between tests: equal parts, and a test that wanted less than its
    part leaves the rest to the others. Rounded down to 0.1 so the parts never pass 100."""
    shares, left = {}, 100.0
    for index, (key, percent) in enumerate(sorted(wanted.items(), key=lambda item: item[1])):
        part = min(percent, left / (len(wanted) - index))
        shares[key] = math.floor(part * 10 + 1e-6) / 10 if part >= 0.1 else part
        left -= shares[key]
    return shares


def _split_for(active, row):
    """The split that makes room for `row` beside the active tests, or None when it fits."""
    definition = json.loads(row["definition"])
    taken = sum(other["layer_hi"] - other["layer_lo"] for other in active)
    if taken + _buckets(definition["share_percent"]) <= BUCKETS:
        return None
    wanted = {other["id"]: json.loads(other["definition"])["share_percent"] for other in active}
    return _even_shares({**wanted, row["id"]: definition["share_percent"]})


def _repack(storage, active, shares, actor, now):
    """Put the active tests side by side from bucket 0 with their new shares. Players already in
    a test keep their variant and join no other (remote_config.serve), so only who may still join
    changes."""
    position = 0
    packed = []
    for row in sorted(active, key=lambda row: (row["layer_lo"], row["id"])):
        before = json.loads(row["definition"])
        share = shares.get(row["id"], before["share_percent"])
        size = _buckets(share)
        definition = {**before, "share_percent": share, "layer": LAYER}
        changed = _write(
            storage,
            row,
            definition=json.dumps(definition),
            layer_lo=position,
            layer_hi=position + size,
            updated_at=timestamp(now),
        )
        if share != before["share_percent"]:
            audit(
                storage,
                row["game_id"],
                actor,
                "person",
                "experiment.share",
                row["id"],
                {"share_percent": before["share_percent"]},
                {"share_percent": share},
                "Split with another test",
            )
        packed.append(changed)
        position += size
    return packed


def room(storage, game_id, experiment_id, now=None):
    """Can this draft start beside the running tests? If not, the split that makes room, with the
    days each test still needs before and after it. `same_variable` names an undecided test that
    changes the same variable: shipping that one later would move this one's values. `estimate`
    says how many players a draft can expect per variant within its longest length, at the share
    it would start with."""
    from . import experiment_queue

    row = get(storage, game_id, experiment_id)
    rows = _rows(storage, game_id)
    active = _holding(rows)
    same = experiment_queue.undecided_on_same(rows, row) if row["status"] == "draft" else None
    same = same and same["name"]
    shares = _split_for(active, row) if row["status"] == "draft" else None
    plans = {}
    found = {"fits": shares is None, "tests": [], "same_variable": same}
    if row["status"] == "draft":
        definition = json.loads(row["definition"])
        share = (shares or {}).get(row["id"], definition["share_percent"])
        found["estimate"] = _estimate(storage, game_id, row, share, now, plans)
    if shares is None:
        return found
    tests = found["tests"]
    for item in (*active, row):
        definition = json.loads(item["definition"])
        share = definition["share_percent"]
        days = _days_left(storage, game_id, item, now, plans)
        after = days(shares[item["id"]])
        tests.append(
            {
                "id": item["id"],
                "name": item["name"],
                "status": item["status"],
                "share_percent": share,
                "split_percent": shares[item["id"]],
                "days": days(share),
                "split_days": after,
                "max_days": definition["max_days"],
                "split_too_long": after is not None
                and _length_needed(after, definition["goal"]) > definition["max_days"],
            }
        )
    return found


def _days_left(storage, game_id, row, now=None, plans=None):
    """share percent -> days until this test has the players its plan needs, or None. `plans`
    keeps the estimates of one answer: tests with the same goal and players share theirs."""
    item = _row(row)
    estimate = _full_plan(storage, game_id, item, now, plans)
    ramp = _ramp(storage, game_id) if row["status"] == "draft" else 1.0
    if not estimate["available"] or not estimate["players_needed_per_variant"]:
        return lambda share: None
    result = _result(storage, game_id, row["id"])
    joined = (json.loads(result["result"]).get("players") or 0) if result else 0
    total = estimate["players_needed_per_variant"] * len(item["variants"])
    return lambda share: _days_needed(
        item["enrol"],
        max(0, total - joined),
        estimate["new_players_per_day"],
        estimate["active_players_7d"],
        estimate["share_after_holdout"] * share / 100,
        METRICS[item["goal"]][2],
        ramp,
    )


def _full_plan(storage, game_id, item, now, plans):
    """The plan of a test at all the players. `plans` keeps the estimates of one answer."""
    plans = {} if plans is None else plans
    same = (item["goal"], item["audience_id"], len(item["variants"]), item["enrol"])
    if same not in plans:
        plans[same] = plan_for(storage, game_id, {**item, "share_percent": 100}, now)
    return plans[same]


def _ramp(storage, game_id):
    """The share of a new test's players let in on its first day, 0-1."""
    return remote_config.settings(storage, game_id)["ramp_percent"] / 100


def _length_needed(days_needed, goal):
    """The longest length a test needs to get its players: the days until the verdict, less the
    follow-up a finishing test gets after it."""
    horizon = METRICS[goal][2]
    return days_needed - horizon - 1 if horizon else days_needed


def _estimate(storage, game_id, row, share, now, plans):
    item = _row(row)
    found = _full_plan(storage, game_id, item, now, plans)
    if not found["available"]:
        return {"available": False, "reason": found["reason"]}
    weights = {variant["id"]: variant["weight"] for variant in item["variants"]}
    return {
        "available": True,
        "players_needed_per_variant": found["players_needed_per_variant"],
        **_expected(
            item["enrol"],
            item["goal"],
            weights,
            found["new_players_per_day"],
            found["active_players_7d"],
            found["share_after_holdout"] * share / 100,
            _ramp(storage, game_id),
            item["max_days"],
        ),
    }


def _joined(enrol, days, new_per_day, active_week, keep, ramp):
    """Players expected to have joined after `days` days, the first of them at `ramp`."""
    if days <= 0:
        return 0
    full_days = days - 1 + ramp
    if enrol == "new":
        return new_per_day * keep * full_days
    return active_week * keep * min(1, full_days / 7)


def _expected(enrol, goal, weights, new_per_day, active_week, keep, ramp, max_days):
    """Per variant: who has a complete goal by the end date (joins of the last `horizon` days
    don't yet), and who has one at the final verdict, once the last players finished."""
    horizon = METRICS[goal][2]
    total = sum(weights.values())

    def split(days):
        joined = _joined(enrol, days, new_per_day, active_week, keep, ramp)
        return {variant: int(joined * weight / total) for variant, weight in weights.items()}

    return {
        "ramp_percent": round(ramp * 100),
        "max_days": max_days,
        "players_per_variant_by_end": split(max_days - horizon),
        "players_per_variant_at_verdict": split(max_days),
    }


def _free_range(active, size):
    taken = sorted((row["layer_lo"], row["layer_hi"]) for row in active)
    start = 0
    for low, high in taken:
        if low - start >= size:
            return start, start + size
        start = max(start, high)
    if BUCKETS - start >= size:
        return start, start + size
    return None


class Ready:
    """Can a draft's values really reach players? Reads the published config and the builds once,
    so a whole queue can be checked."""

    def __init__(self, storage, game_id):
        self.storage = storage
        self.game_id = game_id
        self.published = (
            (remote_config.latest(storage, game_id) or {}).get("config", {}).get("variables", {})
        )
        self.builds = [
            set(build["keys"])
            for build in remote_config.builds_list(storage, game_id, limit=remote_config.MAX_BUILDS)
        ]

    def check(self, row):
        definition = json.loads(row["definition"])
        keys = sorted({key for v in definition["variants"] for key in v["values"]})
        missing = [key for key in keys if key not in self.published]
        if missing:
            raise HTTPException(
                409,
                f"Publish the config first: {', '.join(missing)} isn't published yet",
            )
        for variant in definition["variants"]:
            for key, value in variant["values"].items():
                try:
                    remote_config.check_spec(self.published[key], value)
                except ValueError as error:
                    raise HTTPException(409, f"{variant['name']}: {key} {error}") from None
        if not any(set(keys) <= build for build in self.builds):
            raise HTTPException(
                409,
                "No build of the game reads "
                + ", ".join(keys)
                + " yet. Ship a build that registers these variables first.",
            )
        if definition.get("audience_id"):
            audiences.require(self.storage, self.game_id, definition["audience_id"])


def start(storage, game_id, experiment_id, actor, now=None, note="", split=None, via="person"):
    """Start (or resume) a test after checking it can run. Returns warnings to show.

    A player is in one test at a time, so running tests share 100% of players. When there is no
    room, `split` is the split the person accepted (from `room`); without it the start is refused.
    """
    from . import experiment_queue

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
        Ready(storage, game_id).check(row)
        active = _holding(_rows(storage, game_id))
        shares = _split_for(active, row)
        if shares is not None and split is None:
            names = ", ".join(f"“{other['name']}”" for other in active)
            raise HTTPException(
                409,
                f"{names} already uses these players, and a player is only in one test at a time. "
                "Start this test from its own page to split the players, or wait.",
            )
        if split is not None and split != shares:
            raise HTTPException(409, "The running tests changed. Check the split again.")
        definition = {**definition, "layer": LAYER}
        if shares is not None:
            definition["share_percent"] = shares[experiment_id]
        size = _buckets(definition["share_percent"])
        _layer_salt(storage, game_id, LAYER)
        elsewhere = any(json.loads(other["definition"])["layer"] != LAYER for other in active)
        if shares is not None or elsewhere or _free_range(active, size) is None:
            active = _repack(storage, active, shares or {}, actor, now)
        found = _free_range(active, size)
        if not storage.records.one("experiment_cursor", game_id=game_id, name="config"):
            _save_cursor(storage, game_id, now - ENROL_LAG)
        row = _write(
            storage,
            row,
            status="running",
            definition=json.dumps(definition),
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
        audit(storage, game_id, actor, via, "experiment.start", experiment_id, None, None, note)
        experiment_queue.drop(storage, game_id, experiment_id)
        remote_config.refresh(storage, game_id, actor, f"Test {row['name']} started")
        result = _row(row)
    try:
        estimate = plan_for(storage, game_id, result)
    except Exception:  # noqa: BLE001 - the plan is advice; a failure must not undo a start
        logger.exception("Planner failed for test %s", experiment_id)
        estimate = None
    if estimate and estimate.get("available") and estimate.get("days_needed"):
        length = _length_needed(estimate["days_needed"], definition["goal"])
        if length > definition["max_days"]:
            warnings.append(
                "At the current traffic this test needs about "
                f"{figure(length)} days, "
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


def extend(storage, game_id, experiment_id, max_days, actor, why, via="person", now=None):
    """Give a running test a longer longest length. Nothing else changes: the config players get,
    their groups, the first-day ramp and the results stay as they are."""
    game_id = str(game_id)
    now = now or datetime.now(UTC)
    why = str(why or "").strip()
    if not why:
        raise HTTPException(400, "Say why the test needs to run longer")
    with game_lock(game_id):
        row = get(storage, game_id, experiment_id)
        status = row["status"]
        if status in ("ended", "decided"):
            raise HTTPException(409, "This test has ended, so it can't be extended")
        if status == "finishing":
            raise HTTPException(
                409,
                "This test reached its length and takes no new players any more, so it can't "
                "be extended",
            )
        if status != "running":
            hint = " Edit the draft instead." if status == "draft" else ""
            raise HTTPException(409, f"Only a running test can be extended.{hint}")
        definition = json.loads(row["definition"])
        old = definition["max_days"]
        if max_days <= old:
            raise HTTPException(
                400, f"The test already runs up to {old} days; give a longer length than that"
            )
        if max_days > MAX_DAYS:
            raise HTTPException(400, f"A test can run at most {MAX_DAYS} days")
        row = _write(
            storage,
            row,
            definition=json.dumps({**definition, "max_days": max_days}),
            updated_at=timestamp(now),
        )
        audit(
            storage,
            game_id,
            actor,
            via,
            "experiment.extend",
            experiment_id,
            {"max_days": old},
            {"max_days": max_days},
            why[:2000],
        )
        item = _row(row)
    return {
        "experiment_id": experiment_id,
        "old_max_days": old,
        "max_days": max_days,
        "ends_at": item["ends_at"],
        "results_at": item["results_at"],
    }


def _finish(storage, game_id, row, now):
    """Close a test that reached its longest length to new players, when its goal has a window
    the last ones still need. Under the game's lock. Returns the row as it now is."""
    experiment = _row(row)
    if (
        row["status"] != "running"
        or not METRICS[experiment["goal"]][2]
        or _days_running(experiment, now) < experiment["max_days"]
    ):
        return row
    row = _write(storage, row, status="finishing", updated_at=timestamp(now))
    audit(
        storage,
        game_id,
        "system",
        "system",
        "experiment.finishing",
        row["id"],
        None,
        None,
        f"Reached its {experiment['max_days']}-day limit; the players in it finish their goal.",
    )
    remote_config.refresh(
        storage, game_id, "system", f"Test {row['name']} stopped taking new players"
    )
    return row


def _final_due(row, now):
    return row["status"] == "finishing" and now >= datetime.fromisoformat(_row(row)["results_at"])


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
    results_at = experiment.get("results_at")
    waiting = experiment["status"] == "finishing" and now < datetime.fromisoformat(results_at)
    if waiting and state != "broken":
        day = datetime.fromisoformat(results_at)
        state, recommended = "finishing", None
        summary = f"No new players join. Final verdict on {day.day} {day:%B} (UTC)."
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


def plan_for(storage, game_id, experiment, now=None):
    from .experiment_models import PlanQuery

    query = PlanQuery(
        goal=experiment["goal"],
        audience_id=experiment.get("audience_id"),
        share_percent=experiment["share_percent"],
        variants=len(experiment["variants"]),
        enrol=experiment["enrol"],
        include_buyers=bool(experiment.get("include_buyers")),
        max_days=experiment["max_days"],
    )
    return plan(storage, game_id, query, now)


def _days_needed(enrol, players, new_per_day, active_week, keep, horizon, ramp=1.0):
    """Days until `players` joined (keep: the share of players let in; ramp: the share of those
    let in on the first day) and had their follow-up."""
    if enrol == "new":
        inflow = new_per_day * keep
        enrol_days = players / inflow if inflow else None
        if enrol_days is not None:
            enrol_days = enrol_days / ramp if enrol_days <= ramp else enrol_days + 1 - ramp
    else:
        enough = active_week * keep and active_week * keep >= players
        enrol_days = 8 - ramp if enough else None
    return None if enrol_days is None else int(round(enrol_days + horizon + 1))


def plan(storage, game_id, query, now=None):
    """How long a test of this goal would take at the game's current traffic, the players it can
    expect within `max_days`, and the smallest change it could detect in 42 days."""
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
    # Players who already bought can't join unless the test adds them; new players haven't yet.
    out = values["protect_payers"] and not query.include_buyers and rules.get("payer") is not True
    active_week = sum(
        1
        for player in matched.values()
        if player["last_us"] >= now_us - 7 * DAY_US and not (out and player["purchases"] > 0)
    )
    ramp = values["ramp_percent"] / 100
    needed = experiment_stats.players_needed(
        kind=kind,
        baseline=baseline,
        change=query.change_percent / 100,
        sd=sd,
        variants=query.variants,
    )
    days_needed = (
        _days_needed(
            query.enrol, needed * query.variants, new_per_day, active_week, keep, horizon, ramp
        )
        if needed
        else None
    )
    reachable = (
        _joined("new", 42, new_per_day, active_week, keep, ramp) / query.variants
        if query.enrol == "new"
        else active_week * keep / query.variants
    )
    detectable = experiment_stats.detectable_change(
        kind=kind, baseline=baseline, players_per_variant=reachable, sd=sd
    )
    expected = _expected(
        query.enrol,
        query.goal,
        dict.fromkeys(("per_variant",), 1),
        new_per_day,
        active_week,
        keep,
        ramp,
        query.max_days,
    )
    # An even split: one figure per variant.
    for key in ("players_per_variant_by_end", "players_per_variant_at_verdict"):
        expected[key] = int(expected[key]["per_variant"] / query.variants)
    length = None if days_needed is None else _length_needed(days_needed, query.goal)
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
        "length_needed": length,
        **expected,
        "detectable_change_in_42_days": detectable,
        "summary": _plan_words(query, words, baseline, kind, needed, days_needed, detectable)
        + _expected_words(expected, horizon),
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


def _expected_words(expected, horizon):
    days, ramp = expected["max_days"], expected["ramp_percent"]
    total = expected["players_per_variant_at_verdict"]
    text = f" In {days} days about {total:,} players per variant can join"
    if ramp < 100:
        text += f" (day one lets in {ramp}%)"
    if horizon:
        complete = expected["players_per_variant_by_end"]
        text += f"; {complete:,} of them have a complete goal by day {days}"
    return text + "."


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
    from . import experiment_ai, experiment_queue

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
        running = [
            _finish(storage, game_id, row, now) for row in _rows(storage, game_id, active=True)
        ]
        results = {
            row["experiment_id"]: row
            for row in storage.records.rows("experiment_results", game_id=game_id)
        }
        throttled = False
        for row in sorted(
            running,
            key=lambda row: (
                not _final_due(row, now),
                results.get(row["id"], {}).get("computed_at", ""),
            ),
        ):
            previous = results.get(row["id"])
            final = _final_due(row, now)
            if not final and throttled:
                continue
            if (
                not force
                and not final
                and previous
                and micros(now) - micros(previous["computed_at"]) < RESULTS_SECONDS * 1_000_000
            ):
                continue
            _run_result(storage, game_id, row, previous, now)
            worked = True
            throttled = not force and not final
        worked |= experiment_queue.step(storage, game_id, now)
        _last_step[game_id] = clock
        return worked


def _run_result(storage, game_id, row, previous, now):
    from . import experiment_ai, experiment_queue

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
    if breaches and row["status"] in ("running", "finishing"):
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
    if row["status"] not in ("running", "finishing"):
        return
    # A finishing test ends when its last players are done; one whose goal has no window, at once.
    if _final_due(row, now) or (
        row["status"] == "running" and _days_running(experiment, now) >= experiment["max_days"]
    ):
        end(storage, game_id, row, "time limit", "max_days", via="system", now=now)
        _alert(
            storage,
            game_id,
            row["id"],
            "max_days",
            f"“{row['name']}” reached its {experiment['max_days']}-day limit.",
        )
    elif row["status"] == "finishing":
        return
    elif experiment_queue.makes_room(storage, game_id, row, result):
        end(
            storage,
            game_id,
            row,
            "test queue",
            "answered",
            "It had its answer and the next test in the queue was waiting.",
            via="system",
            now=now,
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
