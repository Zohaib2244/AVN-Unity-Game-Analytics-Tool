"""One player's numbers at a glance: ads seen, levels cleared and how fast, coins and powerups,
sessions and habits. Counted from the AVN events standard (LEVEL_ANALYSIS, AD_ANALYSIS,
ECONOMY_ANALYSIS, POWERUP_ANALYSIS, ...) over everything the player ever sent, so a game that sends
none of an event simply gets an empty section. Nothing is stored."""

from collections import Counter
from datetime import date
from statistics import median

# The standard's events this page reads; everything else is only counted for session lengths.
READ_EVENTS = (
    "LEVEL_ANALYSIS",
    "AD_ANALYSIS",
    "ECONOMY_ANALYSIS",
    "POWERUP_ANALYSIS",
    "PLAYER_ANALYSIS",
    "SCREEN_ANALYSIS",
    "TUTORIAL_ANALYSIS",
    "IAP_ANALYSIS",
    "APP_ANALYSIS",
    "ATTRIBUTION_ANALYSIS",
    "REMOTE_CONFIG_ANALYSIS",
    "first_open",
)
FAILURES_SHOWN = 40
MAX_ROWS = 120_000
LONGEST_LEVEL_SECONDS = 3600  # a clear that took longer is a level left open, not a real time
BALANCE_POINTS = 70
PACE_LEVELS = 120
DAYS_SHOWN = 30
HARDEST = 5
SETTING_CHANGES_SHOWN = 30
FETCHES_SHOWN = 8
FETCH_SOURCES = ("fresh", "cached", "default")
FETCH_REASONS = ("timeout", "offline", "http_4xx", "http_5xx", "bad_response")


def _number(value):
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _mean(values):
    return round(sum(values) / len(values), 1) if values else None


def _median(values):
    return round(median(values), 1) if values else None


def sessions_summary(spans):
    """spans: [(first_ts, last_ts)] of each session, oldest first. Lengths are not repeated here:
    the player page already shows play time the way sessions are measured (session_state.py)."""
    per_day = Counter(first[:10] for first, _ in spans)
    return {
        "count": len(spans),
        "active_days": len(per_day),
        "per_day": [[day, per_day[day]] for day in sorted(per_day)[-DAYS_SHOWN:]],
    }


def _ads(events):
    """Shown, closed, failed and earned per format; earnings per network; and each failure with
    when it happened, on which level and why. LoadFailed (newer plugins) counts as a failed load,
    not a failed show."""
    formats = {}
    networks = {}
    on_screen = []
    failures = []
    for event in events:
        if event["name"] != "AD_ANALYSIS":
            continue
        params = event["params"]
        state = params.get("STATE")
        entry = formats.setdefault(
            str(params.get("FORMAT", "Unknown")),
            {
                "shown": 0,
                "closed": 0,
                "failed": 0,
                "load_failed": 0,
                "rewarded": 0,
                "revenue": 0.0,
                "placements": {},
                "reasons": {},
            },
        )
        if state == "Show":
            entry["shown"] += 1
            place = str(params.get("PLACEMENT", "Unknown"))
            entry["placements"][place] = entry["placements"].get(place, 0) + 1
        elif state == "Closed":
            entry["closed"] += 1
            if str(params.get("REWARDED")) == "1":
                entry["rewarded"] += 1
            if _number(params.get("SECONDS_ON_SCREEN")) is not None:
                on_screen.append(params["SECONDS_ON_SCREEN"])
        elif state == "Revenue":
            money = _number(params.get("REVENUE")) or 0.0
            entry["revenue"] += money
            network = str(params.get("NETWORK") or "Unknown")
            seen = networks.setdefault(network, {"shown": 0, "revenue": 0.0})
            seen["shown"] += 1
            seen["revenue"] += money
        elif state in ("Failed", "LoadFailed"):
            entry["failed" if state == "Failed" else "load_failed"] += 1
            reason = str(params.get("REASON") or params.get("ERROR") or "Unknown")
            entry["reasons"][reason] = entry["reasons"].get(reason, 0) + 1
            failures.append(
                {
                    "at": event["ts"],
                    "format": str(params.get("FORMAT", "Unknown")),
                    "kind": "show" if state == "Failed" else "load",
                    "placement": params.get("PLACEMENT"),
                    "reason": reason[:160],
                    "level": _number(params.get("LEVEL_NUMBER")),
                }
            )
    for entry in formats.values():
        entry["revenue"] = round(entry["revenue"], 6)
    return {
        "formats": formats,
        "networks": {
            name: {**item, "revenue": round(item["revenue"], 6)}
            for name, item in sorted(networks.items(), key=lambda pair: -pair[1]["revenue"])
        },
        "shown": sum(entry["shown"] for entry in formats.values()),
        "failed": sum(entry["failed"] for entry in formats.values()),
        "load_failed": sum(entry["load_failed"] for entry in formats.values()),
        "revenue": round(sum(entry["revenue"] for entry in formats.values()), 6),
        "average_seconds_on_screen": _mean(on_screen),
        "failures": failures[-FAILURES_SHOWN:][::-1],  # newest first
        "failures_total": len(failures),
    }


def _money(events):
    """Ad revenue per day (full-screen Revenue plus the banner revenue level results carry)."""
    per_day = Counter()
    for event in events:
        params = event["params"]
        if event["name"] == "AD_ANALYSIS" and params.get("STATE") == "Revenue":
            per_day[event["ts"][:10]] += _number(params.get("REVENUE")) or 0.0
        elif event["name"] == "LEVEL_ANALYSIS":
            per_day[event["ts"][:10]] += _number(params.get("BANNER_REVENUE")) or 0.0
    return {
        "total": round(sum(per_day.values()), 6),
        "per_day": [[day, round(per_day[day], 6)] for day in sorted(per_day)],
    }


def _install(events):
    """Where the player came from (the attribution result, whenever it arrived) and the day they
    first opened the game."""
    opened = next((event["ts"][:10] for event in events if event["name"] == "first_open"), None)
    record = next(
        (
            event["params"]
            for event in events
            if event["name"] == "ATTRIBUTION_ANALYSIS" and event["params"].get("STATE") == "Install"
        ),
        None,
    )
    if record is None:
        return {"first_open": opened, "attributed": False}
    return {
        "first_open": opened,
        "attributed": True,
        "media_source": record.get("MEDIA_SOURCE"),
        "campaign": record.get("CAMPAIGN"),
        "channel": record.get("CHANNEL"),
        "status": record.get("AF_STATUS"),
        "click_time": record.get("CLICK_TIME"),
    }


def _levels(events):
    by_level = {}
    choices = Counter()
    clear_seconds, moves = [], []
    revives = 0
    for event in events:
        if event["name"] != "LEVEL_ANALYSIS":
            continue
        params = event["params"]
        state = params.get("STATE")
        level = _number(params.get("LEVEL_NUMBER"))
        if state == "Choice":
            choices[str(params.get("ACTION", ""))] += 1
            continue
        if level is None:
            continue
        entry = by_level.setdefault(
            level, {"started": 0, "cleared": 0, "failed": 0, "left": 0, "seconds": None}
        )
        if state == "Started":
            entry["started"] += 1
        elif state == "Completed":
            entry["cleared"] += 1
            seconds = _number(params.get("SECONDS"))
            if seconds is not None and 0 < seconds < LONGEST_LEVEL_SECONDS:
                clear_seconds.append(seconds)
                if entry["seconds"] is None:
                    entry["seconds"] = round(seconds, 1)
            if _number(params.get("MOVES")) is not None:
                moves.append(params["MOVES"])
        elif state == "Failed":
            entry["failed"] += 1
        elif state == "Left":
            entry["left"] += 1
        if state in ("Completed", "Failed") and _number(params.get("REVIVES")) is not None:
            revives += params["REVIVES"]
    cleared = sorted(level for level, entry in by_level.items() if entry["cleared"])
    first_try = sum(
        1
        for level in cleared
        if not by_level[level]["failed"]
        and not by_level[level]["left"]
        and by_level[level]["started"] <= 1
    )

    def bad_attempts(entry):
        retries = entry["started"] - 1 if entry["cleared"] else entry["started"]
        return entry["failed"] + entry["left"] + max(0, retries)

    hardest = sorted(by_level.items(), key=lambda item: -bad_attempts(item[1]))[:HARDEST]
    return {
        "cleared": len(cleared),
        "highest": int(max(by_level)) if by_level else None,
        "clears": sum(entry["cleared"] for entry in by_level.values()),
        "fails": sum(entry["failed"] for entry in by_level.values()),
        "left": sum(entry["left"] for entry in by_level.values()),
        "first_try_clears": first_try,
        "average_seconds": _mean(clear_seconds),
        "median_seconds": _median(clear_seconds),
        "fastest_seconds": round(min(clear_seconds), 1) if clear_seconds else None,
        "slowest_seconds": round(max(clear_seconds), 1) if clear_seconds else None,
        "average_moves": _mean(moves),
        "restarts": choices["Restart"],
        "revives": revives,
        "pace": [
            [int(level), by_level[level]["seconds"]]
            for level in cleared
            if by_level[level]["seconds"] is not None
        ][-PACE_LEVELS:],
        "hardest": [
            {
                "level": int(level),
                "bad_attempts": bad_attempts(entry),
                "cleared": bool(entry["cleared"]),
            }
            for level, entry in hardest
            if bad_attempts(entry) > 0
        ],
    }


def _economy(events):
    earned, spent = Counter(), Counter()
    balance = []
    latest_snapshot = {}
    for event in events:
        params = event["params"]
        if event["name"] == "ECONOMY_ANALYSIS":
            amount = _number(params.get("AMOUNT")) or 0
            if params.get("STATE") == "Earned":
                earned[str(params.get("SOURCE", "Unknown"))] += amount
            elif params.get("STATE") == "Spent":
                spent[str(params.get("DETAIL") or params.get("SOURCE") or "Unknown")] += amount
            if _number(params.get("BALANCE")) is not None:
                balance.append([event["ts"], params["BALANCE"]])
        elif event["name"] == "PLAYER_ANALYSIS" and params.get("STATE") == "Snapshot":
            latest_snapshot = params
    if len(balance) > BALANCE_POINTS:
        balance = balance[:: len(balance) // BALANCE_POINTS + 1] + [balance[-1]]
    inventory = {
        key[len("POWERUP_") :].lower(): value
        for key, value in latest_snapshot.items()
        if key.startswith("POWERUP_")
    }
    currencies = {
        key[len("BALANCE_") :].lower(): value
        for key, value in latest_snapshot.items()
        if key.startswith("BALANCE_")
    }
    return {
        "balances": currencies,
        "balance_history": balance,
        "earned": dict(earned.most_common()),
        "spent": dict(spent.most_common()),
        "inventory": inventory,
        "flags": {
            key.lower(): latest_snapshot[key]
            for key in ("HAS_PURCHASED", "SUB_ACTIVE", "ADS_REMOVED")
            if key in latest_snapshot
        },
        "save_level": latest_snapshot.get("HIGHEST_LEVEL"),
    }


def _powerups(events):
    used, got = Counter(), Counter()
    for event in events:
        if event["name"] != "POWERUP_ANALYSIS":
            continue
        params = event["params"]
        name = str(params.get("POWERUP", "Unknown"))
        if params.get("STATE") == "Used":
            used[name] += 1
        elif params.get("STATE") == "Obtained":
            got[(name, str(params.get("SOURCE", "Unknown")))] += 1
    return {
        "used": dict(used),
        "obtained": [
            {"powerup": name, "source": source, "count": count}
            for (name, source), count in got.items()
        ],
    }


def _habits(events):
    screens, background = Counter(), Counter()
    tutorials = Counter()
    shop_taps = killed = 0
    for event in events:
        params = event["params"]
        state = params.get("STATE")
        if event["name"] == "SCREEN_ANALYSIS" and state == "Opened":
            screens[str(params.get("SCREEN", "Unknown"))] += 1
        elif event["name"] == "APP_ANALYSIS" and state == "Background":
            background[str(params.get("CAUSE", "Unknown"))] += 1
        elif event["name"] == "TUTORIAL_ANALYSIS" and state in ("Shown", "Completed"):
            tutorials[state] += 1
        elif event["name"] == "IAP_ANALYSIS" and state == "Clicked":
            shop_taps += 1
        elif (
            event["name"] == "LEVEL_ANALYSIS"
            and state == "Left"
            and params.get("REASON") == "Killed"
        ):
            killed += 1
    return {
        "screens": dict(screens.most_common(8)),
        "background": dict(background.most_common()),
        "tutorials": {"shown": tutorials["Shown"], "completed": tutorials["Completed"]},
        "shop_taps": shop_taps,
        "levels_ended_by_kill": killed,
    }


def _settings(events):
    """What the player did in the game's settings screen (SCREEN_ANALYSIS, SCREEN settings, STATE
    Interaction with an ACTION such as vibration_off) and the remote config the game fetched for
    them (REMOTE_CONFIG_ANALYSIS carrying RC_ keys). An action ending _on or _off is a switch; any
    other action (home) is only a tap and is counted, not shown as a switch."""
    opened, changes, switches, taps = 0, [], {}, Counter()
    config = {}
    for event in events:
        params = event["params"]
        if event["name"] == "SCREEN_ANALYSIS" and params.get("SCREEN") == "settings":
            if params.get("STATE") == "Opened":
                opened += 1
            elif params.get("STATE") == "Interaction" and params.get("ACTION"):
                action = str(params["ACTION"])
                changes.append(
                    {
                        "at": event["ts"],
                        "action": action,
                        "level": _number(params.get("LEVEL_NUMBER")),
                    }
                )
                name, _, end = action.rpartition("_")
                if name and end in ("on", "off"):
                    switches[name] = end
                else:
                    taps[action] += 1
        elif event["name"] == "REMOTE_CONFIG_ANALYSIS":
            found = {key: value for key, value in params.items() if key.startswith("RC_")}
            if found:
                config = found
    return {
        "opened": opened,
        "switches": switches,
        "taps": dict(taps),
        "changes": changes[-SETTING_CHANGES_SHOWN:][::-1],  # newest first
        "changes_total": len(changes),
        "remote_config": config,
    }


def _count(value):
    """A number the SDK may have sent as text ("12") or as a number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _config_fetch(events):
    """Did the game get this player's remote config: each launch's REMOTE_CONFIG_ANALYSIS Applied
    (SOURCE fresh, cached or the build's default; the ads plugin's own Applied carries no
    CONFIG_VERSION and is not a config report) and each FetchFailed with its reason."""
    sources, reasons, rejected = Counter(), Counter(), 0
    version, times, recent = None, [], []
    for event in events:
        if event["name"] != "REMOTE_CONFIG_ANALYSIS":
            continue
        params, state = event["params"], event["params"].get("STATE")
        if state == "Applied" and params.get("CONFIG_VERSION"):
            source = str(params.get("SOURCE") or "unknown")
            sources[source] += 1
            number = _count(params["CONFIG_VERSION"])
            version = int(number) if number is not None else version
            # A cached or default launch fetched nothing (FETCH_MS 0): no time to show.
            ms = _count(params.get("FETCH_MS")) if source == "fresh" else None
            if ms is not None:
                times.append(ms)
            recent.append({"at": event["ts"], "result": source, "version": version, "ms": ms})
        elif state == "FetchFailed" and params.get("REASON") in FETCH_REASONS:
            reasons[params["REASON"]] += 1
            recent.append({"at": event["ts"], "result": "failed", "reason": params["REASON"]})
        elif state == "Rejected":
            rejected += 1
    launches, failed = sum(sources.values()), sum(reasons.values())
    return {
        "launches": launches,
        "sources": {name: sources[name] for name in (*FETCH_SOURCES, "unknown") if sources[name]},
        "failed": failed,
        "failure_reasons": dict(reasons.most_common()),
        "rejected_values": rejected,
        "config_version": version,
        "median_ms": round(median(times), 1) if times else None,
        "last_at": recent[-1]["at"] if recent else None,
        "recent": recent[-FETCHES_SHOWN:][::-1],  # newest first
    }


def summarize(events, spans):
    """events: [{name, ts, params}] oldest first; spans: [(first_ts, last_ts)] per session."""
    return {
        "sessions": sessions_summary(spans),
        "ads": _ads(events),
        "money": _money(events),
        "install": _install(events),
        "levels": _levels(events),
        "economy": _economy(events),
        "powerups": _powerups(events),
        "settings": _settings(events),
        "config_fetch": _config_fetch(events),
        **_habits(events),
    }


def answer(storage, game_id, player, events, spans, partial, first_day):
    """The page from one player's events (READ_EVENTS, oldest first, the newest MAX_ROWS) and
    session spans; `first_day()` gives the game's first day of data (shared with
    ch/pages/players_summary.py)."""
    summary = summarize(events, spans)
    summary["cost"] = _cost(
        storage, game_id, summary, spans[0][0][:10] if spans else None, first_day
    )
    return {
        "player": player,
        "events_counted": len(events),
        "partial": partial,
        "first_seen": spans[0][0] if spans else None,
        "last_seen": spans[-1][1] if spans else None,
        **summary,
    }


def _cost(storage, game_id, summary, first_seen_day, first_day):
    """What this player cost: their campaign's cost per install on their install day (the cost
    service's cost / its installs that day), and how much of it their ad revenue has paid back.
    Organic players and players with no install record cost nothing we know of; a player whose ad
    click is older than the game's first data updated into this build rather than installed it."""
    from . import acquisition_report, costs

    install = summary["install"]
    day = install.get("first_open") or first_seen_day
    if not install.get("attributed"):
        return {"state": "no_record"}
    if str(install.get("media_source") or "").lower() == "organic" or not install.get("campaign"):
        return {"state": "organic"}
    game = storage.get_game(game_id)
    first_day = first_day()
    probe = {"cday": day, "click": install.get("click_time")}
    if day and first_day and acquisition_report._updated(probe, first_day):
        return {"state": "updated", "campaign": install["campaign"]}
    fetched = costs.ensure(storage, game, day, day)
    if fetched["state"] not in ("ok", "failed"):
        return {"state": fetched["state"], "campaign": install["campaign"], "install_day": day}
    rows = [
        row
        for row in costs.rows(storage, game, day, day)
        if row["campaign"] == install["campaign"] and row["network"] == install.get("media_source")
    ]
    spent = sum(row["cost"] for row in rows)
    bought = sum(row["installs"] for row in rows)
    if not bought or not spent:
        return {"state": "no_cost", "campaign": install["campaign"], "install_day": day}
    cpi = spent / bought
    earned, paid_back_day = 0.0, None
    for when, money in summary["money"]["per_day"]:
        earned += money
        if paid_back_day is None and earned >= cpi:
            paid_back_day = (date.fromisoformat(when) - date.fromisoformat(day)).days
    return {
        "state": "ok",
        "campaign": install["campaign"],
        "install_day": day,
        "cost": round(cpi, 4),
        "earned": round(summary["money"]["total"], 4),
        "paid_back_share": round(summary["money"]["total"] / cpi, 4),
        "paid_back_day": paid_back_day,
    }
