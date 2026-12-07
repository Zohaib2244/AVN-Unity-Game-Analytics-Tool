"""Ad analysis: what ads earn, how healthy the ad networks are, and how ads are served.

Three reads over the events a game's ad plugin sends (the names are the AVN events standard's
`AD_ANALYSIS` plus the extra states and `AD_HEALTH_ANALYSIS` that some games send):

- `AD_ANALYSIS` with STATE Show, Closed, Revenue, Blocked or Failed. One ad is one AD_ID: it is
  asked for (Blocked when the game's own rules say no, Failed when no ad was available), shown
  (Show), dismissed (Closed) and, after that, paid (Revenue: NETWORK, REVENUE in USD, AD_UNIT).
  Revenue arrives after Closed and is not sent for every Show, so a show without revenue is
  counted, not hidden.
- `AD_HEALTH_ANALYSIS` Snapshot: counters per ad format over a short window (load requests,
  loaded, failed, shows, impressions...). Each snapshot covers its own window, so they add up.
- `LEVEL_ANALYSIS` results can carry BANNER_REVENUE and BANNER_IMPRESSIONS: banners are not
  AD_ANALYSIS events, so their money is read from there and reported apart.

A game that sends none of these gets `available: false` and a sentence saying so, never zeros.
Revenue is taken to be USD (only some networks say so).
"""

from collections import defaultdict

AD_EVENT = "AD_ANALYSIS"
HEALTH_EVENT = "AD_HEALTH_ANALYSIS"
LEVEL_EVENT = "LEVEL_ANALYSIS"
REVENUE_GROUPS = (
    "format",
    "placement",
    "network",
    "ad_unit",
    "country",
    "platform",
    "app_version",
    "day",
)
HEALTH_GROUPS = ("format", "country", "platform", "app_version", "day")
SERVING_GROUPS = ("placement", "format")
# The AD_HEALTH_ANALYSIS counters, each a parameter of the snapshot (lower-cased).
HEALTH_COUNTERS = (
    "load_requests",
    "loaded",
    "load_failed",
    "requests",
    "not_ready",
    "blocked",
    "show_calls",
    "show_calls_failed",
    "displayed",
    "impressions",
    "recovered",
    "timeouts",
)
# The newer plugin also reports each load (LoadSent, Loaded, LoadFailed) and the creative shown;
# those are not requests to show an ad, so "wanted" leaves them out.
LOAD_STATES = "('LoadSent', 'Loaded', 'LoadFailed', 'Creative')"
MIN_CREATIVE_SHOWS = 30  # below this a creative's "left after it" share is noise
MAX_LOAD_TIMES = 200_000
MAX_GAP_ROWS = 200_000
ERROR_TEXT = 100  # characters of a load error that identify it


def _ratio(part, whole, digits=4):
    return round(part / whole, digits) if whole else None


def _money(value):
    return round(value or 0.0, 6)


def _choice(value, allowed, default, what):
    value = value or default
    if value not in allowed:
        raise ValueError(f"{what} is one of: {', '.join(allowed)}.")
    return value


def _absent(what, sends):
    return {
        "available": False,
        "note": f"No {what} in this range. The game may not send {sends}, or nothing was "
        "recorded for these dates and filters.",
    }


def revenue_choices(group_by, then_by):
    """The revenue grouping asked for: (group_by, then_by or None), checked."""
    group_by = _choice(group_by, REVENUE_GROUPS, "format", "group_by")
    if then_by:
        then_by = _choice(then_by, REVENUE_GROUPS, "format", "then_by")
        then_by = None if then_by == group_by else then_by
    return group_by, then_by


def _ecpm(revenue, impressions):
    """Revenue per 1000 impressions to the cent, or None without impressions. The sum is cut to
    nine decimals first: added in another order (SQLite vs ClickHouse) it can differ in its last
    bit, which flipped a value sitting at half a cent (11.445 -> 11.44 or 11.45)."""
    if not impressions:
        return None
    return round(round(revenue or 0.0, 9) / impressions * 1000, 2)


def revenue_answer(data, group_by, then_by, limit):
    """revenue()'s answer from (counts, banner, active, groups, matrix), or None for no ads."""
    if not data:
        return _absent("ad events", "AD_ANALYSIS")
    counts, banner, activity, groups, matrix = data
    groups = groups[: max(1, min(int(limit), 40))]
    full = counts["revenue"] or 0.0
    banner_money = banner["revenue"] or 0.0
    total = full + banner_money
    result = {
        "available": True,
        "currency": "USD (assumed: only some networks state it)",
        "full_screen": {
            "impressions": counts["impressions"],
            "revenue": _money(full),
            "ecpm": _ecpm(full, counts["impressions"]),
            "players_paid_for": counts["players"],
        },
        "banner": {
            "impressions": banner["impressions"] or 0,
            "revenue": _money(banner_money),
            "ecpm": _ecpm(banner_money, banner["impressions"]),
            "note": "Banners are not AD_ANALYSIS events; this is read from the level results.",
        },
        "total_revenue": _money(total),
        "active_players": activity["players"],
        "revenue_per_active_player": round(total / activity["players"], 4)
        if activity["players"]
        else None,
        "arpdau": round(total / activity["player_days"], 4) if activity["player_days"] else None,
        "arpdau_means": "revenue per active player per day (total revenue / player-days)",
        "ads_shown": counts["shown"],
        "ads_shown_with_revenue_reported": counts["paid"],
        "share_of_shows_with_revenue": _ratio(counts["paid"], counts["shown"]),
        "group_by": group_by,
        "groups": [
            {
                "value": row["value"],
                "impressions": row["impressions"],
                "revenue": _money(row["revenue"]),
                "ecpm": _ecpm(row["revenue"], row["impressions"]),
                "players": row["players"],
                "share_of_full_screen_revenue": _ratio(row["revenue"] or 0, full),
            }
            for row in groups
        ],
    }
    if then_by:
        totals = defaultdict(float)
        for cell in matrix:
            totals[cell["then_value"]] += cell["revenue"] or 0.0
        result["then_by"] = then_by
        result["then_values"] = [
            value for value, _ in sorted(totals.items(), key=lambda item: -item[1])[:5]
        ]
        for group in result["groups"]:
            group["split"] = {
                str(cell["then_value"]): {
                    "impressions": cell["impressions"],
                    "revenue": _money(cell["revenue"]),
                    "ecpm": _ecpm(cell["revenue"], cell["impressions"]),
                }
                for cell in matrix
                if cell["value"] == group["value"]
            }
    if not counts["impressions"]:
        result["note"] = (
            "Ads were recorded but no Revenue events: this game may not send AD_ANALYSIS Revenue."
        )
    return result


def _health_row(row):
    row = dict(row)
    return {
        "snapshots": row["snapshots"],
        "players": row["players"],
        "load_requests": row["load_requests"],
        "loaded": row["loaded"],
        "load_failed": row["load_failed"],
        "load_success_rate": _ratio(row["loaded"], row["loaded"] + row["load_failed"]),
        "load_failure_rate": _ratio(row["load_failed"], row["loaded"] + row["load_failed"]),
        "ad_requests": row["requests"],
        "not_ready": row["not_ready"],
        "not_ready_rate": _ratio(row["not_ready"], row["requests"]),
        "blocked_by_game_rules": row["blocked"],
        "show_calls": row["show_calls"],
        "show_calls_failed": row["show_calls_failed"],
        "displayed": row["displayed"],
        "displayed_per_show_call": _ratio(row["displayed"], row["show_calls"]),
        "impressions": row["impressions"],
        "recovered": row["recovered"],
        "timeouts": row["timeouts"],
    }


def health_answer(total, groups, errors, group_by):
    """health()'s answer from its total row, group rows and last load errors."""
    return {
        "available": True,
        "means": (
            "Each snapshot covers a short window and its counts are added up here. "
            "load_success_rate = loaded / (loaded + load_failed): the plugin also counts loads "
            "the game did not ask for (refreshes, preloads), so load_requests can be lower than "
            "loaded and is shown only as a raw count."
        ),
        "total": _health_row(total),
        "group_by": group_by,
        "groups": [{"value": row["value"], **_health_row(row)} for row in groups],
        "last_load_errors": [dict(row) for row in errors],
    }


def serving_answer(rows, reasons, sessions, shows, gap_count, gap_median, group_by):
    """serving()'s answer from its group rows, Blocked/Failed reasons, the range's sessions, the
    ads shown, and the gaps between interstitials in one session (how many, their median)."""
    by_value = {}
    for row in reasons:
        by_value.setdefault(row["value"], {}).setdefault(row["state"], {})[row["reason"]] = row[
            "ads"
        ]
    return {
        "available": True,
        "means": (
            "wanted = ads the game tried to show; shown = the ad started; blocked = the game's "
            "own rules held it back (cooldown, level gate...); failed = no ad was available. "
            "closed = the player dismissed it; with_revenue = a Revenue event followed."
        ),
        "group_by": group_by,
        "groups": [
            {
                "value": row["value"],
                "wanted": row["wanted"],
                "shown": row["shown"],
                "shown_share": _ratio(row["shown"], row["wanted"]),
                "blocked": row["blocked"],
                "blocked_by": by_value.get(row["value"], {}).get("Blocked", {}),
                "failed": row["failed"],
                "failed_by": by_value.get(row["value"], {}).get("Failed", {}),
                "closed": row["closed"],
                "with_revenue": row["paid"],
                "reward_given_share": _ratio(row["rewarded"], row["rewarded_asked"])
                if row["rewarded_asked"]
                else None,
                "average_seconds_on_screen": round(row["seconds"], 1) if row["seconds"] else None,
            }
            for row in rows
        ],
        "pacing": {
            "sessions": sessions,
            "ads_shown_per_session": round(shows / sessions, 2) if sessions else None,
            "interstitials_in_same_session_gaps": gap_count,
            "median_seconds_between_interstitials": round(gap_median, 1)
            if gap_median is not None
            else None,
        },
    }


# --- does ad exposure hurt the game? -------------------------------------------------------------


def delivery_answer(served, healthy, times, errors):
    return {
        "available": bool(served.get("available") or healthy.get("available")),
        "serving": served,
        "health": healthy,
        "load_times": times,
        "load_times_sent": bool(times),
        "load_failures": errors,
    }


def creatives_answer(total, rows, judged):
    """creatives()'s answer from the totals, the judged creatives' rows and how many there are."""
    if not total["shown"]:
        return {
            "available": False,
            "note": "No shown ad in this range names its creative (CREATIVE_ID).",
        }
    return {
        "available": True,
        "means": (
            "left_share is the share of a creative's shows after which the player played no "
            "level in that session; usual_share is the same over every creative."
        ),
        "shown_with_creative": total["shown"],
        "creatives": total["creatives"],
        "creatives_judged": judged,
        "minimum_shows": MIN_CREATIVE_SHOWS,
        "usual_share": _ratio(total["left_after"], total["shown"]),
        "rows": [{**row, "left_share": _ratio(row["left_after"], row["shown"])} for row in rows],
    }
