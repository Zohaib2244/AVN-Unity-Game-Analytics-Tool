"""The ad widgets shared by the Ads page and a player's summary: every ad state per format, every
failure or block with how often and to whom it happened, and one failure in detail.

All three read the same `AD_ANALYSIS` events as ads.py (one temporary table of plain columns) and
take an optional `player`, so the widgets are the same for the whole game and for one player.

A failure has a kind: `load_failed` (STATE LoadFailed, the reason is the ad SDK's error text),
`show_failed` (STATE Failed, REASON NotReady, ShowFailed...) or `blocked` (STATE Blocked: the
game's own rules said no, REASON Cooldown, LevelGate...). "Sent late" is an event that reached the
server more than two minutes after the phone made it, which is what a phone without internet looks
like: no event says "offline", so this is stated as a reading, not as a fact.
"""

from . import ads

KINDS = {"LoadFailed": "load_failed", "Failed": "show_failed", "Blocked": "blocked"}
STATE_OF = {kind: state for state, kind in KINDS.items()}
LATE_SECONDS = 120
REASON_TEXT = ads.ERROR_TEXT
MAX_ROWS = 200_000


def states_answer(rows, total):
    """states()'s answer from its rows per format and its total row."""
    for row in rows:
        row["revenue"] = ads._money(row["revenue"])
    total["revenue"] = ads._money(total["revenue"])
    total["shown_share"] = ads._ratio(total["shown"], total["asked"])
    return {"available": True, "formats": rows, "total": total}


def failures_answer(rows, baseline):
    for row in rows:
        row["kind"] = KINDS[row.pop("state")]
        row["reason"] = row["reason"] or "(no reason sent)"
    return {"available": bool(rows), "rows": rows, "late_baseline": baseline}


def failure_state(kind):
    """The STATE of a failure kind (ValueError for an unknown kind)."""
    if kind not in STATE_OF:
        raise ValueError(f"kind is one of: {', '.join(STATE_OF)}.")
    return STATE_OF[kind]


def failure_answer(
    format, kind, reason, head, baseline, unit, when, groups, top, level_median, latest
):
    """failure()'s answer: `head` the counts, `groups` the top values by ad_unit, country,
    app_version and placement, `top` the players it happened to most."""
    return {
        "available": True,
        "format": format,
        "kind": kind,
        "reason": reason,
        "times": head["times"],
        "players": head["players"],
        "late": head["late"],
        "late_share": ads._ratio(head["late"], head["times"]),
        "late_baseline": baseline,
        "late_after_seconds": LATE_SECONDS,
        "first_seen": head["first_seen"],
        "last_seen": head["last_seen"],
        "load_seconds": round(head["load_ms"] / 1000, 1) if head["load_ms"] else None,
        "level_low": head["level_low"],
        "level_high": head["level_high"],
        "level_median": level_median,
        "when": {"unit": unit, "points": when},
        "ad_units": groups["ad_unit"],
        "countries": groups["country"],
        "versions": groups["app_version"],
        "placements": groups["placement"],
        "top_players": top,
        "latest": latest,
    }
