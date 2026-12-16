"""Named groups with request-time static rules and periodically computed behaviour."""

import json
from datetime import UTC, datetime
from uuid import NAMESPACE_OID, uuid4, uuid5

from fastapi import HTTPException

from .ch import audience_reads
from .ch.records import game_lock, nocase, stamp
from .experiment_models import STATIC_RULES, AudienceRules
from .models import timestamp
from .remote_config import BUYERS, PROTECTED, audit, bucket, settings, version_tuple

MEMBER_DAYS = 30
REFRESH_SECONDS = 600
MAX_AUDIENCES = 100
DAY_US = 86_400_000_000
# The audience every game starts with (add_buyers). Buyers stay out of tests until one adds them.
BUYERS_NAME = "Players who buy"
BUYERS_ABOUT = (
    "Everyone who has bought something and played in the last 30 days. Tests leave them out "
    "unless you choose this audience or turn on Include players who buy."
)
BEHAVIOUR_RULES = (
    "payer",
    "lifetime_revenue",
    "level_completed",
    "active_days",
    "days_since_seen",
    "media_sources",
    "campaigns",
    "organic",
    "events",
)


def _set(value):
    return value is not None and value != [] and value != ""


def has_behaviour(rules):
    return any(_set(rules.get(name)) for name in BEHAVIOUR_RULES)


def _audience(row, state=None):
    rules = json.loads(row["rules"])
    item = {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "rules": rules,
        "protected": bool(row["protected"]),
        "created_by": row["created_by"],
        "via": row["via"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "behaviour": has_behaviour(rules),
    }
    if state is not None:
        item["members"] = state["size"] if item["behaviour"] else None
        item["computed_at"] = state["computed_at"]
    return item


def _rows(storage, game_id):
    return storage.records.query(
        "SELECT * FROM audiences FINAL WHERE game_id = %s AND deleted_at IS NULL",
        [str(game_id)],
    )


def require(storage, game_id, audience_id):
    row = next((r for r in _rows(storage, game_id) if r["id"] == audience_id), None)
    if row is None:
        raise HTTPException(400, "That audience doesn't exist")
    return _audience(row)


def list_audiences(storage, game_id):
    states = _states(storage, game_id)
    used = in_use(storage, game_id)
    running = _running(storage, game_id)
    return [
        {
            **_audience(row, _current_state(states, row)),
            "used_by_overrides": row["id"] in used,
            "used_by_tests": running.get(row["id"], []),
        }
        for row in sorted(_rows(storage, game_id), key=lambda row: nocase(row["name"]))
    ]


def only_buyers(audience):
    """Whether an audience holds buyers only: a test aimed at it lets them in."""
    return bool(audience) and audience["rules"].get("payer") is True


def buyer_audiences(storage, game_id):
    """Ids of the audiences that hold buyers only."""
    return {row["id"] for row in _rows(storage, game_id) if only_buyers(_audience(row))}


def add_buyers(storage, game_id, at):
    """Give a game its ready-made "Players who buy" audience, once: never beside one that says the
    same, and never again after someone deleted it."""
    rows = _rows(storage, game_id)
    if len(rows) >= MAX_AUDIENCES or any(
        json.loads(row["rules"]) == {"payer": True} or nocase(row["name"]) == nocase(BUYERS_NAME)
        for row in rows
    ):
        return False
    audience_id = str(uuid5(NAMESPACE_OID, f"buyers:{game_id}"))
    if storage.records.one("audiences", game_id=game_id, id=audience_id):
        return False
    row = {
        "game_id": game_id,
        "id": audience_id,
        "name": BUYERS_NAME,
        "description": BUYERS_ABOUT,
        "rules": json.dumps({"payer": True}),
        "protected": False,
        "created_by": "system",
        "via": "system",
        "created_at": at,
        "updated_at": at,
        "deleted_at": None,
    }
    storage.records.write("audiences", [row])
    audit(storage, game_id, "system", "system", "audience.save", audience_id, None, _audience(row))
    return True


def in_use(storage, game_id):
    from . import remote_config

    current = remote_config.latest(storage, game_id) or {}
    overrides = remote_config.overrides(storage, game_id) + current.get("config", {}).get(
        "overrides", []
    )
    return {row["audience_id"] for row in overrides if row.get("audience_id")}


def _running(storage, game_id):
    from . import experiments

    return experiments.audiences_running(storage, game_id)


def _live(storage, game_id, audience_id):
    return audience_id in in_use(storage, game_id) or audience_id in _running(storage, game_id)


def save(storage, game_id, body, principal_email, *, manages, audience_id=None, via="person"):
    from . import remote_config

    game_id = str(game_id)
    rules = body.rules.model_dump(exclude_none=True, exclude_defaults=True)
    with game_lock(game_id):
        rows = _rows(storage, game_id)
        existing = next((row for row in rows if row["id"] == audience_id), None)
        live = False
        if audience_id:
            if existing is None:
                raise HTTPException(404, "Audience not found")
            live = _live(storage, game_id, audience_id)
            if live and not manages:
                raise HTTPException(403, "This audience is in use; only a lead can change it")
            if (body.protected or existing["protected"]) and not manages:
                raise HTTPException(403, "Only a lead can change protected audiences")
        else:
            if body.protected and not manages:
                raise HTTPException(403, "Only a lead can mark an audience protected")
            if len(rows) >= MAX_AUDIENCES:
                raise HTTPException(409, f"A game can have at most {MAX_AUDIENCES} audiences")
        if not body.description.strip() and (existing is None or existing["description"].strip()):
            raise HTTPException(
                400, "Say what this audience is for, so tests and agents can tell when to use it"
            )
        if any(r["id"] != audience_id and nocase(r["name"]) == nocase(body.name) for r in rows):
            raise HTTPException(409, "Another audience has that name")
        now = timestamp()
        row = {
            "game_id": game_id,
            "id": audience_id or str(uuid4()),
            "name": body.name,
            "description": body.description,
            "rules": json.dumps(rules),
            "protected": body.protected,
            "created_by": existing["created_by"] if existing else principal_email,
            "via": existing["via"] if existing else via,
            "created_at": existing["created_at"] if existing else now,
            "updated_at": now,
            "deleted_at": None,
        }
        storage.records.write("audiences", [row])
        before = _audience(existing) if existing else None
        after = _audience(row)
        audit(storage, game_id, principal_email, via, "audience.save", row["id"], before, after)
        if live or row["protected"] or (existing and existing["protected"]):
            remote_config.refresh(
                storage, game_id, principal_email, f"Audience {body.name} changed"
            )
        return after


def delete(storage, game_id, audience_id, actor):
    from . import remote_config

    game_id = str(game_id)
    with game_lock(game_id):
        row = storage.records.one("audiences", game_id=game_id, id=audience_id)
        if row is None or row["deleted_at"]:
            raise HTTPException(404, "Audience not found")
        if _live(storage, game_id, audience_id):
            raise HTTPException(409, "Remove the overrides and finish the tests that use it first")
        storage.records.write("audiences", [{**row, "deleted_at": timestamp()}])
        audit(storage, game_id, actor, "person", "audience.delete", audience_id)
        if row["protected"]:
            remote_config.refresh(storage, game_id, actor, f"Audience {row['name']} removed")


def static_rules(storage, game_id, ids):
    """Include all protected audiences so new players can be checked from their request."""
    return {
        row["id"]: {
            "static": {
                **{
                    key: value
                    for key, value in json.loads(row["rules"]).items()
                    if key in STATIC_RULES
                },
                "salt": row["id"],
            },
            "behaviour": has_behaviour(json.loads(row["rules"])),
            "protected": bool(row["protected"]),
            "rules_version": row["row_version"],
        }
        for row in _rows(storage, game_id)
        if row["id"] in ids or row["protected"]
    }


def _within(value, limits):
    if not limits:
        return True
    if value is None:
        return False
    low, high = limits.get("min"), limits.get("max")
    return (low is None or value >= low) and (high is None or value <= high)


def matches(rules, player_id, player, now_us, event_sets, *, static=False):
    """Behaviour rules for one player (and, with static=True, the static rules that history can
    answer: country, platform, version, days since install, random slice)."""
    if rules.get("payer") is not None and (player["purchases"] > 0) != rules["payer"]:
        return False
    if not _within(player["revenue"], rules.get("lifetime_revenue")):
        return False
    if not _within(player["level"], rules.get("level_completed")):
        return False
    if not _within(player["active_days"], rules.get("active_days")):
        return False
    if not _within((now_us - player["last_us"]) / DAY_US, rules.get("days_since_seen")):
        return False
    if rules.get("media_sources") and player["media_source"] not in rules["media_sources"]:
        return False
    if rules.get("campaigns") and player["campaign"] not in rules["campaigns"]:
        return False
    if rules.get("organic") is not None and player["organic"] != rules["organic"]:
        return False
    for found, missing in event_sets:
        if (player_id in found) == missing:
            return False
    if static:
        country, platform, version = player["latest"] or (None, None, None)
        if rules.get("countries") and (country or "").upper() not in rules["countries"]:
            return False
        if rules.get("platforms") and (platform or "").lower() not in rules["platforms"]:
            return False
        low, high = rules.get("min_version"), rules.get("max_version")
        if low or high:
            if not version:
                return False
            value = version_tuple(version)
            if (low and value < version_tuple(low)) or (high and value > version_tuple(high)):
                return False
        if not _within((now_us - player["first_us"]) // DAY_US, rules.get("days_since_install")):
            return False
        percent = rules.get("random_percent")
        if percent and bucket(rules.get("salt", ""), player_id) >= percent * 100:
            return False
    return True


def _now_us(now=None):
    return int((now or datetime.now(UTC)).timestamp() * 1_000_000)


def preview(storage, game_id, rules: AudienceRules, now=None):
    """How many players an audience would hold, from their history (static device rules can
    only be checked when the game asks, so they are named, not counted)."""
    rules = rules.model_dump(exclude_none=True, exclude_defaults=True)
    rules.setdefault("salt", "preview")
    now_us = _now_us(now)
    players = audience_reads.recent_players(storage, game_id, now_us - MEMBER_DAYS * DAY_US)
    sets = audience_reads.event_sets(storage, game_id, rules, now_us)
    week = now_us - 7 * DAY_US
    fortnight = now_us - 14 * DAY_US
    matched = seen_week = new = payers = 0
    for player_id, player in players.items():
        if not matches(rules, player_id, player, now_us, sets, static=True):
            continue
        matched += 1
        seen_week += player["last_us"] >= week
        new += player["first_us"] >= fortnight
        payers += player["purchases"] > 0
    unchecked = [name for name in ("device_tiers", "ram_mb") if rules.get(name)]
    return {
        "available": True,
        "players_30d": matched,
        "players_7d": seen_week,
        "new_per_day": round(new / 14, 1),
        "payers": payers,
        "of_players_30d": len(players),
        "unchecked": unchecked,
        "note": (
            "Device rules are checked when the game asks for config, so fewer players may match."
            if unchecked
            else ""
        ),
    }


def _states(storage, game_id):
    return {r["audience_id"]: r for r in storage.records.rows("audience_state", game_id=game_id)}


def _current_state(states, row):
    state = states.get(row["id"])
    return state if state and state["rules_version"] == row["row_version"] else None


def _replace_members(storage, game_id, audience_id, version, at, players, size):
    generation = stamp()
    for offset in range(0, len(players), 10_000):
        storage.records.write(
            "audience_members",
            [
                {
                    "game_id": game_id,
                    "player": player,
                    "audience_id": audience_id,
                    "generation": generation,
                }
                for player in players[offset : offset + 10_000]
            ],
        )
    storage.records.write(
        "audience_state",
        [
            {
                "game_id": game_id,
                "audience_id": audience_id,
                "generation": generation,
                "rules_version": version,
                "computed_at": at,
                "size": size,
                "note": "",
            }
        ],
    )
    storage.records.delete(
        "audience_members",
        "game_id = %s AND audience_id = %s AND generation < %s",
        [game_id, audience_id, generation],
    )


def refresh_step(storage, game_id, now=None, *, force=False):
    """Refresh stale or due generations. The admin process is the sole writer."""
    game_id = str(game_id)
    now_us = _now_us(now)
    at = timestamp(now)
    cutoff = timestamp(datetime.fromtimestamp(now_us / 1_000_000 - REFRESH_SECONDS, UTC))
    add_buyers(storage, game_id, at)
    rows = _rows(storage, game_id)
    states = _states(storage, game_id)

    def due(state):
        return force or state is None or state["computed_at"] < cutoff

    pending = [row for row in rows if due(_current_state(states, row))]
    values = settings(storage, game_id)
    version = protection_version(values)
    previous = states.get(PROTECTED)
    protected_due = (
        due(previous)
        or previous["rules_version"] != version
        or BUYERS not in states
        or any(row["protected"] for row in pending)
    )
    orphaned = states.keys() - {PROTECTED, BUYERS, *(row["id"] for row in rows)}
    for audience_id in orphaned:
        storage.records.write(
            "audience_state", [{"game_id": game_id, "audience_id": audience_id}], deleted=True
        )
        storage.records.delete(
            "audience_members", "game_id = %s AND audience_id = %s", [game_id, audience_id]
        )
    if not pending and not protected_due:
        return bool(orphaned)
    players = audience_reads.recent_players(storage, game_id, now_us - MEMBER_DAYS * DAY_US)
    protected = set()
    pending_ids = {row["id"] for row in pending}
    for row in rows:
        audience_id = row["id"]
        if audience_id not in pending_ids and not (row["protected"] and protected_due):
            continue
        rules = {**json.loads(row["rules"]), "salt": audience_id}
        event_sets = audience_reads.event_sets(storage, game_id, rules, now_us)
        matching = [
            player
            for player, data in players.items()
            if matches(rules, player, data, now_us, event_sets)
        ]
        if protected_due and row["protected"]:
            protected.update(
                player
                for player in matching
                if matches(rules, player, players[player], now_us, (), static=True)
            )
        if audience_id in pending_ids:
            _replace_members(
                storage,
                game_id,
                audience_id,
                row["row_version"],
                at,
                matching if has_behaviour(rules) else [],
                len(matching),
            )
    if protected_due:
        paid_days = int(values.get("protect_new_paid_days") or 0)
        buyers = [
            player
            for player, data in players.items()
            if values.get("protect_payers") and data["purchases"] > 0
        ]
        new_paid = [
            player
            for player, data in players.items()
            if paid_days
            and data["organic"] is False
            and now_us - data["first_us"] < paid_days * DAY_US
        ]
        protected.update(buyers, new_paid)
        # Buyers first: until the second write, PROTECTED still holds its last generation.
        _replace_members(storage, game_id, BUYERS, version, at, buyers, len(buyers))
        _replace_members(
            storage,
            game_id,
            PROTECTED,
            version,
            at,
            new_paid,
            len(protected),
        )
    return True


def protection_version(values):
    return 2 * int(values.get("protect_new_paid_days") or 0) + int(
        bool(values.get("protect_payers"))
    )


def protected_summary(storage, game_id):
    row = storage.records.one("audience_state", game_id=str(game_id), audience_id=PROTECTED)
    return {"players": row["size"], "computed_at": row["computed_at"]} if row else None


def memberships(storage, game_id, snapshot, player):
    versions = [
        (audience_id, audience["rules_version"])
        for audience_id, audience in snapshot["audiences"].items()
        if audience.get("behaviour")
    ]
    version = protection_version(snapshot["settings"])
    if snapshot.get("experiments") and version:
        versions.extend([(PROTECTED, version), (BUYERS, version)])
    if not versions:
        return set()
    return audience_reads.memberships(storage, game_id, player, versions)
