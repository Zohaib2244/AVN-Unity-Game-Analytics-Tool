"""Audiences: named groups of players that config overrides and tests are aimed at.

An audience has two kinds of rules (experiment_models.AudienceRules):

- static rules (platform, country, version range, device tier, RAM, days since install, a stable
  random slice) are checked from what the game sends with each config request, so they apply at
  once, even to a player the server has never seen;
- behaviour rules (payer, lifetime revenue, level reached, active days, last seen, install
  source, "sent this event") need the player's history. The worker works them out from the kept
  per-player rows (player_lifetime.py) and stores the players who match in `audience_members`;
  the config endpoint then needs one indexed lookup per request.

The worker also keeps the protected players (remote_config.PROTECTED): payers, recent paid
installs and members of audiences marked protected. No test enrols them.

Only players seen in the last MEMBER_DAYS days are stored: the others aren't asking for config.
"""

import json
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException

from . import player_lifetime
from .experiment_models import STATIC_RULES, AudienceRules
from .models import timestamp
from .remote_config import PROTECTED, audit, bucket, settings, version_tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS audiences (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    rules TEXT NOT NULL,
    protected INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    via TEXT NOT NULL DEFAULT 'person',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS audiences_name ON audiences(name) WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS audience_members (
    audience_id TEXT NOT NULL,
    player TEXT NOT NULL,
    PRIMARY KEY (audience_id, player)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS audience_members_player ON audience_members(player);
CREATE TABLE IF NOT EXISTS audience_state (
    audience_id TEXT PRIMARY KEY,
    computed_at TEXT NOT NULL,
    size INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
"""

MEMBER_DAYS = 30
REFRESH_SECONDS = 600
MAX_AUDIENCES = 100
DAY_US = 86_400_000_000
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


def install(connection):
    connection.executescript(SCHEMA)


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


def require(connection, audience_id):
    row = connection.execute(
        "SELECT * FROM audiences WHERE id=? AND deleted_at IS NULL", (audience_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(400, "That audience doesn't exist")
    return _audience(row)


def list_audiences(storage, game_id):
    from . import experiments

    with storage.connect(storage.game_path(game_id)) as connection:
        states = {
            row["audience_id"]: row for row in connection.execute("SELECT * FROM audience_state")
        }
        used = in_use(connection)
        running = experiments.audiences_running(connection)
        return [
            {
                **_audience(row, states.get(row["id"])),
                "used_by_overrides": row["id"] in used,
                "used_by_tests": running.get(row["id"], []),
            }
            for row in connection.execute(
                "SELECT * FROM audiences WHERE deleted_at IS NULL ORDER BY name"
            )
        ]


def in_use(connection):
    used = set()
    for row in connection.execute("SELECT targeting FROM rc_overrides"):
        audience_id = json.loads(row[0]).get("audience_id")
        if audience_id:
            used.add(audience_id)
    return used


def _live(connection, audience_id):
    from . import experiments

    return audience_id in in_use(connection) or audience_id in experiments.audiences_running(
        connection
    )


def save(storage, game_id, body, principal_email, *, manages, audience_id=None, via="person"):
    """Create or change an audience. One that a published override or a running test uses
    changes what players get, so only a lead may change it (and it applies at once)."""
    from . import remote_config

    rules = body.rules.model_dump(exclude_none=True, exclude_defaults=True)
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        now = timestamp()
        before = None
        if audience_id:
            row = connection.execute(
                "SELECT * FROM audiences WHERE id=? AND deleted_at IS NULL", (audience_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Audience not found")
            before = _audience(row)
            live = _live(connection, audience_id)
            if live and not manages:
                raise HTTPException(403, "This audience is in use; only a lead can change it")
            if (body.protected or before["protected"]) and not manages:
                raise HTTPException(403, "Only a lead can change protected audiences")
            _unique(connection, body.name, audience_id)
            connection.execute(
                "UPDATE audiences SET name=?, description=?, rules=?, protected=?, updated_at=? "
                "WHERE id=?",
                (
                    body.name,
                    body.description,
                    json.dumps(rules),
                    int(body.protected),
                    now,
                    audience_id,
                ),
            )
            connection.execute("DELETE FROM audience_state WHERE audience_id=?", (audience_id,))
        else:
            if body.protected and not manages:
                raise HTTPException(403, "Only a lead can mark an audience protected")
            count = connection.execute(
                "SELECT count(*) FROM audiences WHERE deleted_at IS NULL"
            ).fetchone()[0]
            if count >= MAX_AUDIENCES:
                raise HTTPException(409, f"A game can have at most {MAX_AUDIENCES} audiences")
            _unique(connection, body.name, None)
            audience_id = str(uuid4())
            live = False
            connection.execute(
                "INSERT INTO audiences VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    audience_id,
                    body.name,
                    body.description,
                    json.dumps(rules),
                    int(body.protected),
                    principal_email,
                    via,
                    now,
                    now,
                ),
            )
        after = _audience(
            connection.execute("SELECT * FROM audiences WHERE id=?", (audience_id,)).fetchone()
        )
        audit(connection, principal_email, via, "audience.save", audience_id, before, after)
        if live:
            remote_config.refresh(connection, principal_email, f"Audience {body.name} changed")
        return after


def _unique(connection, name, audience_id):
    row = connection.execute(
        "SELECT id FROM audiences WHERE name=? AND deleted_at IS NULL", (name,)
    ).fetchone()
    if row is not None and row["id"] != audience_id:
        raise HTTPException(409, "Another audience has that name")


def delete(storage, game_id, audience_id, actor):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _live(connection, audience_id):
            raise HTTPException(409, "Remove the overrides and finish the tests that use it first")
        changed = connection.execute(
            "UPDATE audiences SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
            (timestamp(), audience_id),
        ).rowcount
        if not changed:
            raise HTTPException(404, "Audience not found")
        connection.execute("DELETE FROM audience_members WHERE audience_id=?", (audience_id,))
        connection.execute("DELETE FROM audience_state WHERE audience_id=?", (audience_id,))
        audit(connection, actor, "person", "audience.delete", audience_id)


def static_rules(connection, ids):
    """What a snapshot needs of these audiences to check them per request."""
    found = {}
    for audience_id in ids:
        row = connection.execute("SELECT * FROM audiences WHERE id=?", (audience_id,)).fetchone()
        if row is None:
            continue
        rules = json.loads(row["rules"])
        static = {name: rules[name] for name in STATIC_RULES if name in rules}
        static["salt"] = audience_id
        found[audience_id] = {
            "static": static,
            "behaviour": has_behaviour(rules),
            "protected": bool(row["protected"]),
        }
    return found


# ---- working out who matches


def _players(connection, view, now_us):
    """Every player seen in the last MEMBER_DAYS days with what the rules test."""
    since = now_us - MEMBER_DAYS * DAY_US
    players = {}
    for row in connection.execute(
        f"""SELECT player, first_us, last_us, purchases, ad_revenue, banner_revenue,
                   completed_level, media_source, campaign, status
            FROM {view.summary} WHERE last_us >= ? AND player IS NOT NULL""",
        (since,),
    ):
        players[row["player"]] = {
            "first_us": row["first_us"],
            "last_us": row["last_us"],
            "purchases": row["purchases"] or 0,
            "revenue": (row["ad_revenue"] or 0) + (row["banner_revenue"] or 0),
            "level": row["completed_level"] or 0,
            "media_source": row["media_source"],
            "campaign": row["campaign"],
            "organic": None if row["status"] is None else str(row["status"]).lower() == "organic",
            "days": set(),
            "latest": None,
        }
    day_since = since // DAY_US
    for row in connection.execute(
        f"""SELECT player, day, country, platform, app_version FROM {view.days}
            WHERE day >= ? AND player IS NOT NULL ORDER BY day""",
        (day_since,),
    ):
        player = players.get(row["player"])
        if player is None:
            continue
        player["days"].add(row["day"])
        player["latest"] = (row["country"], row["platform"], row["app_version"])
    return players


def _event_sets(connection, rules, since_us):
    sets = []
    for condition in rules.get("events") or []:
        sql = "SELECT DISTINCT player FROM analytics_facts WHERE name=? AND player IS NOT NULL"
        args = [condition["event"]]
        if condition.get("param"):
            marks = ",".join("?" * len(condition["values"]))
            sql += f" AND CAST(json_extract(params, ?) AS TEXT) IN ({marks})"
            args += ["$." + condition["param"], *condition["values"]]
        found = {row[0] for row in connection.execute(sql, args)}
        sets.append((found, bool(condition.get("missing"))))
    return sets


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
    if not _within(len(player["days"]), rules.get("active_days")):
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
    with storage.connect(storage.game_path(game_id)) as connection:
        with player_lifetime.reading(connection, storage.settings) as view:
            if view is None:
                return {
                    "available": False,
                    "reason": "The player summaries are still being built; try again shortly.",
                }
            players = _players(connection, view, now_us)
            sets = _event_sets(connection, rules, now_us - MEMBER_DAYS * DAY_US)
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


def refresh_step(storage, connection, now=None, *, force=False):
    """Recompute the members of audiences that are due, plus the protected players. Returns
    True when it did some work. Runs inside the worker on an open game connection."""
    now_us = _now_us(now)
    stamp = timestamp(now)
    rows = connection.execute("SELECT * FROM audiences WHERE deleted_at IS NULL").fetchall()
    states = {
        row["audience_id"]: row["computed_at"]
        for row in connection.execute("SELECT audience_id, computed_at FROM audience_state")
    }
    cutoff = timestamp(datetime.fromtimestamp(now_us / 1_000_000 - REFRESH_SECONDS, UTC))
    due = [
        row for row in rows if force or states.get(row["id"]) is None or states[row["id"]] < cutoff
    ]
    protected_due = force or states.get(PROTECTED) is None or states[PROTECTED] < cutoff
    due_ids = {row["id"] for row in due}
    if not due and not protected_due:
        return False
    with player_lifetime.reading(connection, storage.settings) as view:
        if view is None:
            return False
        players = _players(connection, view, now_us)
        computed = {}
        for row in rows:
            rules = {**json.loads(row["rules"]), "salt": row["id"]}
            if row["id"] not in due_ids and not (row["protected"] and protected_due):
                continue
            sets = _event_sets(connection, rules, now_us - MEMBER_DAYS * DAY_US)
            computed[row["id"]] = (
                rules,
                {
                    player_id
                    for player_id, player in players.items()
                    if matches(
                        rules, player_id, player, now_us, sets, static=bool(row["protected"])
                    )
                },
            )
    connection.execute("BEGIN IMMEDIATE")
    try:
        for row in due:
            rules, members = computed[row["id"]]
            connection.execute("DELETE FROM audience_members WHERE audience_id=?", (row["id"],))
            if has_behaviour(rules):
                connection.executemany(
                    "INSERT INTO audience_members VALUES (?, ?)",
                    ((row["id"], player) for player in members),
                )
            connection.execute(
                "INSERT OR REPLACE INTO audience_state VALUES (?, ?, ?, '')",
                (row["id"], stamp, len(members)),
            )
        if protected_due:
            values = settings(connection)
            protected = set()
            paid_days = int(values.get("protect_new_paid_days") or 0)
            for player_id, player in players.items():
                if values.get("protect_payers") and player["purchases"] > 0:
                    protected.add(player_id)
                elif (
                    paid_days
                    and player["organic"] is False
                    and now_us - player["first_us"] < paid_days * DAY_US
                ):
                    protected.add(player_id)
            for row in rows:
                if row["protected"] and row["id"] in computed:
                    protected |= computed[row["id"]][1]
            connection.execute("DELETE FROM audience_members WHERE audience_id=?", (PROTECTED,))
            connection.executemany(
                "INSERT INTO audience_members VALUES (?, ?)",
                ((PROTECTED, player) for player in protected),
            )
            connection.execute(
                "INSERT OR REPLACE INTO audience_state VALUES (?, ?, ?, '')",
                (PROTECTED, stamp, len(protected)),
            )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return True


def protected_summary(connection):
    row = connection.execute(
        "SELECT size, computed_at FROM audience_state WHERE audience_id=?", (PROTECTED,)
    ).fetchone()
    return {"players": row["size"], "computed_at": row["computed_at"]} if row else None
