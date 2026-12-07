"""Live game dashboards: summary, funnels and player journeys, from a game's event database.

Everything here works on game time (client_ts). Player analysis prefers user_id and falls back to
device_id, which keeps account-linked players stable while still identifying anonymous installs.
Filters narrow every query to an environment, app version, build, country or platform.
"""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException

from . import (
    rules,
)
from .ch.per_game_records import tombstone
from .ch.records import game_lock, nocase, stamp
from .models import timestamp

# Environments the dashboard hides by default ("Hide editor & development data").
TEST_ENVIRONMENTS = ["editor", "development", "test", "debug"]


FILTER_FIELDS = {
    "environments": "environment",
    "app_versions": "app_version",
    "builds": "build",
    "countries": "country",
    "platforms": "platform",
}
# "Everything except": the same dimensions, kept out instead of kept in (environments differ).
EXCLUDE_FIELDS = {
    "exclude_app_versions": "app_version",
    "exclude_builds": "build",
    "exclude_countries": "country",
    "exclude_platforms": "platform",
}
HIDDEN_PARAMS = {"seq"}  # SDK bookkeeping, not something to analyze
# Sent automatically by the Unity SDK and documented in the skill itself.
SDK_EVENTS = {"first_open", "session_start", "session_end"}
PARAM_TYPES = {"text": "string", "integer": "number", "real": "number"}  # as json_each reports
STALE_DAYS = 30
# Most events one funnel or Levels read may go through (AVN_MAX_SCAN_EVENTS). Levels reads each
# active player's whole history, so a game with millions of events needs this raised.
MAX_FUNNEL_EVENTS = int(os.environ.get("AVN_MAX_SCAN_EVENTS") or 5_000_000)
MAX_JOURNEY_EVENTS = 5_000
DROPPED_SAMPLE = 50
BREAKDOWN_SEGMENTS = 12
RETENTION_DAYS = (1, 3, 7, 14, 30)


# The dimensions a page can be filtered and split by (ch/filters.py DIMENSIONS).
SCOPED_DIMENSIONS = ("environment", "app_version", "build", "country", "platform")


def _day_start(moment):
    return moment.strftime("%Y-%m-%dT00:00:00.000000+00:00")


def active_bounds(end):
    """(month, week): the first moments (UTC midnights) the MAU and WAU count from."""
    end_moment = datetime.fromisoformat(end)
    return tuple(_day_start(end_moment - timedelta(days=days)) for days in (30, 7))


def active_numbers(daily, wau, mau, end, timezone_offset_minutes=0):
    """active_users' answer from players per viewer's day ({"YYYY-MM-DD": players}), WAU, MAU."""
    end_moment = datetime.fromisoformat(end)
    local_end = end_moment + timedelta(minutes=timezone_offset_minutes)
    days = [(local_end - timedelta(days=n + 1)).date().isoformat() for n in range(30)]
    average = sum(daily.get(day, 0) for day in days) / 30
    return {
        "last_day": days[0],
        "dau": daily.get(days[0], 0),
        "dau_previous": daily.get(days[1], 0),
        "avg_dau_7": round(sum(daily.get(day, 0) for day in days[:7]) / 7, 1),
        "avg_dau_30": round(average, 1),
        "wau": wau,
        "mau": mau,
        "stickiness": round(100 * average / mau, 1) if mau else None,  # average DAU / MAU
    }


def summary_periods(start, end):
    """(previous_start, earliest): where the period before this one starts, and the earliest
    moment the overview reads (that period, or the 30 days active users look back over)."""
    start_moment, end_moment = datetime.fromisoformat(start), datetime.fromisoformat(end)
    previous_start = timestamp(start_moment - (end_moment - start_moment))
    return previous_start, min(previous_start, _day_start(end_moment - timedelta(days=30)))


def summary_answer(
    storage,
    game_id,
    start,
    end,
    timezone_offset_minutes,
    *,
    totals,
    previous,
    new_players,
    raw_events,
    days,
    breakdowns,
    top_events,
    active,
    playtime,
):
    """The overview's answer from its counts (shared by the SQLite and ClickHouse readers)."""
    session_totals = playtime
    thresholds = storage.analytics_thresholds(game_id)
    span = max(1, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days)
    peak = max(days, key=lambda day: day["players"], default=None)
    anomalies = []
    for metric, label in (("players", "Players"), ("sessions", "Sessions"), ("events", "Events")):
        before, current = previous[metric], totals[metric]
        if before:
            change = round(100 * (current - before) / before, 1)
            if abs(change) >= 25:
                anomalies.append(
                    {
                        "metric": metric,
                        "label": label,
                        "current": current,
                        "previous": before,
                        "change_percent": change,
                        "direction": "up" if change > 0 else "down",
                    }
                )
    return {
        **totals,
        "new_players": new_players,
        "context": {
            "timezone_offset_minutes": timezone_offset_minutes,
            "raw_events": raw_events,
            "excluded_events": max(0, raw_events - totals["events"]),
            "anonymous_events": totals["anonymous_events"],
            "identified_events": totals["identified_events"],
            "identified_players": totals["players"],
            "minimum_players": thresholds["retention_min_users"],
            "low_sample": 0 < totals["players"] < thresholds["retention_min_users"],
        },
        "active": {
            **active,
            "avg_dau": round(sum(day["players"] for day in days) / span, 1),
            "peak_dau": {"players": peak["players"], "day": peak["day"]} if peak else None,
        },
        "days": days,
        "breakdowns": breakdowns,
        "playtime": session_totals,
        "top_events": top_events,
        "anomalies": anomalies,
    }


def retention_names(definitions):
    """The event names a game's dictionary maps to the canonical session_start action."""
    return {
        name
        for name, definition in definitions.items()
        if any(rule.get("action") == "session_start" for rule in definition.get("canonical", []))
    }


def retention_answer(storage, game_id, cohorts, anonymous_events, mapped_names, offset_minutes):
    """The Retention page from its cohorts: {first day: {"players": n, "returned": {day: n}}},
    where returned[d] counts the cohort's players with a session start on day first + d."""
    offset = timedelta(minutes=offset_minutes)
    latest_complete_day = (datetime.now(UTC) + offset).date() - timedelta(days=1)
    threshold = storage.analytics_thresholds(game_id)["retention_min_users"]
    result = []
    for cohort_day in sorted(cohorts):
        cohort = cohorts[cohort_day]
        size = cohort["players"]
        retained = {}
        for day in RETENTION_DAYS:
            target = cohort_day + timedelta(days=day)
            count = cohort["returned"].get(day, 0)
            retained[str(day)] = (
                {
                    "players": count,
                    "percent": round(100 * count / size, 1) if size else 0,
                }
                if target <= latest_complete_day
                else None
            )
        result.append(
            {
                "day": cohort_day.isoformat(),
                "players": size,
                "low_sample": size < threshold,
                "retained": retained,
            }
        )

    aggregate = {}
    for day in RETENTION_DAYS:
        eligible = [row for row in result if row["retained"][str(day)] is not None]
        denominator = sum(row["players"] for row in eligible)
        retained = sum(row["retained"][str(day)]["players"] for row in eligible)
        aggregate[str(day)] = {
            "players": retained,
            "cohort_players": denominator,
            "percent": round(100 * retained / denominator, 1) if denominator else None,
        }
    total_players = sum(row["players"] for row in result)
    return {
        "days": list(RETENTION_DAYS),
        "cohorts": result,
        "aggregate": aggregate,
        "context": {
            "identified_players": total_players,
            "anonymous_events": anonymous_events,
            "minimum_players": threshold,
            "low_sample": 0 < total_players < threshold,
            "timezone_offset_minutes": offset_minutes,
            "qualifying_event": "session_start",
            "mapped_event_names": sorted(mapped_names),
            "latest_complete_day": latest_complete_day.isoformat(),
        },
    }


def discovery_answer(definitions, observed):
    """Dictionary gaps and stale events from typed parameter and event totals."""
    missing = []
    for name, event in observed.items():
        defined = definitions.get(name)
        if defined is None and name in SDK_EVENTS:
            continue
        undescribed = [
            param
            for key, param in event["params"].items()
            if key not in (defined or {}).get("params", {})
        ]
        # a definition that only carries a mapping or a label has no description yet
        described = bool(defined and (defined.get("description") or "").strip())
        if described and not undescribed:
            continue
        missing.append(
            {
                **{key: value for key, value in event.items() if key != "params"},
                "description": defined["description"] if defined else "",
                "defined": described,
                "params": sorted(undescribed, key=lambda item: -item["count"]),
            }
        )
    missing.sort(key=lambda item: (item["defined"], -item["count"]))
    cutoff = timestamp(datetime.now(UTC) - timedelta(days=STALE_DAYS))
    activity = {
        name: {"count": event["count"], "last_seen": event["last_seen"]}
        for name, event in observed.items()
        if name in definitions
    }
    return {
        "missing": missing,
        "events_seen": len(observed),
        "activity": activity,
        "stale": [
            name
            for name in definitions
            if name not in activity or activity[name]["last_seen"] < cutoff
        ],
        "stale_days": STALE_DAYS,
    }


# Sorts on what a player is worth (player_chips.player_values): worked out for the players that
# match, ordered here, and only the page asked for is read in full.
VALUE_SORTS = ("campaign", "earned", "paid_back")


def is_release_version(value):
    """True for a release number written x.y.z (digits only), how builds are numbered."""
    return re.fullmatch(r"\d+\.\d+\.\d+", str(value or "")) is not None


@lru_cache(maxsize=4096)
def version_key(value):
    """A string that sorts app versions the way people read them: 1.9 before 1.10.

    Digit groups are compared as numbers (padded to at least four, so 1.2 equals 1.2.0.0); the
    original text breaks ties, and text without digits sorts below every real version.
    """
    if value is None:
        return None
    text = str(value)
    numbers = [int(part) for part in re.findall(r"\d+", text)[:8]]
    numbers += [0] * (4 - len(numbers))
    return ".".join(f"{number:012d}" for number in numbers) + "~" + text.lower()


def last_event(name, values):
    """A listed player's last event as the Players page shows it (values: its parameters)."""
    level = values.get("LEVEL_NUMBER")
    return {
        "name": name,
        "state": values.get("STATE") if isinstance(values.get("STATE"), str) else None,
        "level": int(level) if isinstance(level, int | float) else None,
    }


def player_listing_answer(rows, total, anonymous_events, metrics, highest, last_events):
    """The Players answer from its listed rows and each one's highest level and last event
    (shared with ch/pages/players_list.py)."""
    result = []
    for row in rows:
        item = dict(row)
        item["highest_level"] = highest.get(item["player"])
        item["last_event"] = last_events.get(item["player"])
        for key in ("avg_session_seconds", "total_play_seconds"):
            if item[key] is not None:
                item[key] = round(item[key], 1)
        for n, metric in enumerate(metrics):
            value = item.pop(f"v{n}", None) if f"v{n}" in item else item.get(f"m{n}")
            if isinstance(value, float) and metric.get("agg") not in rules.VALUE_AGGS:
                value = round(value, 2)  # a value column shows the value as sent
            item[f"m{n}"] = value
        item["metrics"] = [item.pop(f"m{n}") for n in range(len(metrics))]
        result.append(item)
    return {
        "total": total,
        "players": result,
        "context": {"anonymous_events": anonymous_events},
    }


# The envelope fields a timeline shows, as the facts hold them.
ENVELOPE = ("session_id", "app_version", "build", "platform", "country")


MAX_ENVIRONMENT_FIXES = 30
SEEN_BUILDS = 60


_CH_REPORTED = """SELECT coalesce(lower(e.environment), nullIf(s.environment, ''),
                        if(e.platform = 'editor', 'editor', 'unknown')) AS environment,
                       e.app_version AS app_version, e.build AS build,
                       e.player AS player, e.client_time AS client_time
                FROM events e FINAL LEFT JOIN session_environments s FINAL
                  ON e.game_id = s.game_id AND e.session_id = s.session_id
                WHERE e.game_id = %s"""


def environment_fixes(storage, game_id):
    """The game's environment fixes, and what each build has reported (with the fix, if any)."""
    storage.get_game(game_id)
    fixes = storage.records.query(
        """SELECT * EXCEPT (game_id, row_version, is_deleted)
           FROM environment_fixes FINAL WHERE game_id = %s ORDER BY id""",
        [game_id],
    )
    seen = storage.records.query(
        f"""SELECT environment, app_version, build, count() AS events,
                   uniqExactIf(player, player != '') AS players,
                   min(client_time) AS first_seen, max(client_time) AS last_seen
            FROM ({_CH_REPORTED}) GROUP BY environment, app_version, build
            ORDER BY events DESC LIMIT %s""",
        [game_id, SEEN_BUILDS],
    )
    for row in seen:
        row["fix"] = next(
            (
                fix["id"]
                for fix in fixes
                if fix["from_environment"] == row["environment"]
                and fix["app_version"] in (None, row["app_version"])
                and fix["build"] in (None, row["build"])
            ),
            None,
        )
    return {"fixes": fixes, "seen": seen}


def add_environment_fix(storage, game_id, fix):
    """Add (or retarget) a fix; says how many events and players it re-counts."""
    storage.get_game(game_id)
    with game_lock(game_id):
        fields = ("from_environment", "app_version", "build")
        rows = storage.records.rows("environment_fixes", game_id=game_id)
        old = next((row for row in rows if all(row[key] == fix[key] for key in fields)), None)
        if old is None and len(rows) >= MAX_ENVIRONMENT_FIXES:
            raise HTTPException(400, "This game has too many environment fixes; remove some")
        if old is None:
            old = {"id": stamp(), "game_id": game_id, "created_at": timestamp()}
        storage.records.write("environment_fixes", [{**old, **fix}])
    counts = storage.records.query(
        f"""SELECT count() AS events, uniqExactIf(player, player != '') AS players
            FROM ({_CH_REPORTED}) WHERE environment = %s
              AND (isNull(%s) OR app_version = %s) AND (isNull(%s) OR build = %s)""",
        [
            game_id,
            fix["from_environment"],
            fix["app_version"],
            fix["app_version"],
            fix["build"],
            fix["build"],
        ],
    )[0]
    return {"id": old["id"], **fix, **dict(counts)}


def delete_environment_fix(storage, game_id, fix_id):
    storage.get_game(game_id)
    return tombstone(storage, "environment_fixes", game_id, id=fix_id, detail="Fix not found")


def saved_funnels(storage, game_id):
    storage.get_game(game_id)
    rows = storage.records.rows("funnels", game_id=game_id)
    return [
        {"id": row["id"], "name": row["name"], "updated_at": row["updated_at"]}
        | json.loads(row["definition"])
        for row in sorted(rows, key=lambda row: nocase(row["name"]))
    ]


def save_funnel(storage, game_id, funnel_id, saved):
    storage.get_game(game_id)
    funnel_id = funnel_id or str(uuid4())
    definition = {key: value for key, value in saved.items() if key != "name"}
    with game_lock(game_id):
        storage.records.write(
            "funnels",
            [
                {
                    "game_id": game_id,
                    "id": funnel_id,
                    "name": saved["name"],
                    "definition": json.dumps(definition),
                    "updated_at": timestamp(),
                }
            ],
        )
    return {"id": funnel_id, **saved}


def delete_funnel(storage, game_id, funnel_id):
    storage.get_game(game_id)
    return tombstone(storage, "funnels", game_id, id=funnel_id, detail="Funnel not found")
