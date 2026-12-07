"""Acquisition: where players came from, what they did afterwards and what they earned.

The cohort is the players whose first open (`first_open`, sent by the SDK) falls in the range.
Each is matched to the attribution result the game sent for them, `ATTRIBUTION_ANALYSIS` with
STATE Install (MEDIA_SOURCE, CAMPAIGN, CHANNEL, AD, SITE_ID, AF_STATUS), whenever it arrived; a
player with none is "Unattributed", kept apart from "organic" (a source the service named). Days
are UTC days counted from the first-open day, and a day only counts for a player once it is over
in the data: a player who opened yesterday has no day-7 answer yet, and is left out of day 7's
numbers instead of counted as lost.

Money is ad revenue: the Revenue events of `AD_ANALYSIS` plus the banner revenue that level
results carry, taken to be USD.
"""

from collections import defaultdict
from datetime import date, timedelta
from statistics import median

ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
AD_EVENT = "AD_ANALYSIS"
LEVEL_EVENT = "LEVEL_ANALYSIS"
IAP_EVENT = "IAP_ANALYSIS"
GROUPS = ("media_source", "campaign", "channel", "creative", "site", "status")
RETENTION_DAYS = (1, 3, 7)
LTV_DAYS = (0, 1, 3, 7, 14, 30)
MAX_LTV_DAY = 90
MAX_PLAYERS = 200_000
UNATTRIBUTED = "Unattributed"


def _ratio(part, whole, digits=4):
    return round(part / whole, digits) if whole else None


def _day_after(day, offset):
    return (date.fromisoformat(day) + timedelta(days=offset)).isoformat()


def _over(player, offset, last_day):
    """Whether the day `offset` days after this player's first open is over in the data."""
    return _day_after(player["cday"], offset) < last_day


UNDER_SOURCE = ("campaign", "channel", "creative", "site")  # only mean something under a source


def _groups(players, group_by, limit):
    """[(value, members, media source or None)]: a campaign, channel, creative or site is one
    value under one media source, since the same name can run on two networks."""
    grouped = defaultdict(list)
    for player in players:
        under = player["media_source"] if group_by in UNDER_SOURCE else None
        grouped[(player[group_by], under)].append(player)
    ranked = sorted(grouped.items(), key=lambda item: (-len(item[1]), str(item[0])))
    cut = ranked[: max(1, min(int(limit), 40))]
    return [(value, members, under) for (value, under), members in cut]


def _named(row, under):
    return {**row, "media_source": under} if under is not None else row


def _choice(value, allowed, default, what):
    value = value or default
    if value not in allowed:
        raise ValueError(f"{what} is one of: {', '.join(allowed)}.")
    return value


def _retention(players, last_day):
    result = {}
    for offset in RETENTION_DAYS:
        eligible = [item for item in players if _over(item, offset, last_day)]
        returned = sum(1 for item in eligible if _day_after(item["cday"], offset) in item["days"])
        result[f"day_{offset}"] = {
            "eligible_players": len(eligible),
            "returned": returned,
            "rate": _ratio(returned, len(eligible)),
        }
    return result


def _row(value, players, total, last_day):
    reached = [item["level"] for item in players if item["level"] is not None]
    return {
        "value": value,
        "installs": len(players),
        "share_of_installs": _ratio(len(players), total),
        "retention": _retention(players, last_day),
        "completed_a_level_share": _ratio(len(reached), len(players)),
        "median_highest_level_completed": median(reached) if reached else None,
        "clicked_a_store_button_share": _ratio(
            sum(1 for i in players if i["clicked"]), len(players)
        ),
    }


def acquisition(storage, game_id, start, end, filters, group_by=None, limit=15, *, loader):
    """Installs by source, campaign, channel, creative or site, with what each group did."""
    group_by = _choice(group_by, GROUPS, "media_source", "group_by")
    data = loader(storage, game_id, start, end, filters)
    if "players" not in data:
        return data
    players, last_day = data["players"], data["last_day"]
    result = {
        "available": True,
        "cohort": "players whose first open was in the range",
        "means": (
            "Retention is the share who came back on exactly that day after their first open; "
            "only players whose day is already over are counted. 'Unattributed' players have "
            "no attribution record (it may not have arrived); 'organic' is a source the "
            "attribution service named. For revenue by source use get_ltv."
        ),
        "group_by": group_by,
        "installs": len(players),
        "all": _row("all", players, len(players), last_day),
        "groups": [
            _named(_row(value, members, len(players), last_day), under)
            for value, members, under in _groups(players, group_by, limit)
        ],
    }
    if len(players) >= MAX_PLAYERS:
        result["note"] = f"Only the first {MAX_PLAYERS} players are counted. Use a shorter range."
    return result


def ltv(storage, game_id, start, end, filters, group_by=None, days=None, limit=15, *, loader):
    """Cumulative ad revenue per player by day since first open, by install source."""
    group_by = _choice(group_by, GROUPS, "media_source", "group_by")
    days = sorted({int(day) for day in days or LTV_DAYS})
    if not days or days[0] < 0 or days[-1] > MAX_LTV_DAY:
        raise ValueError(f"days are whole numbers from 0 to {MAX_LTV_DAY}.")
    data = loader(storage, game_id, start, end, filters)
    if "players" not in data:
        return data
    players, last_day = data["players"], data["last_day"]

    def row(value, members):
        ltv_by_day = {}
        for offset in days:
            eligible = [item for item in members if _over(item, offset, last_day)]
            earned = sum(
                money
                for item in eligible
                for day, money in item["days"].items()
                if day <= _day_after(item["cday"], offset)
            )
            ltv_by_day[f"day_{offset}"] = {
                "eligible_players": len(eligible),
                "revenue_per_player": round(earned / len(eligible), 4) if eligible else None,
            }
        return {"value": value, "installs": len(members), "ltv": ltv_by_day}

    return {
        "available": True,
        "currency": "USD (assumed: only some networks state it)",
        "means": (
            "Cumulative ad revenue (full-screen ads plus banners) per player from the first-open "
            "day up to and including day N, for players whose day N is already over. The "
            "eligible_players count says how many players each number rests on."
        ),
        "group_by": group_by,
        "all": row("all", players),
        "groups": [
            _named(row(value, members), under)
            for value, members, under in _groups(players, group_by, limit)
        ],
    }
