"""Stability: how the previous run of the game ended, read from the next launch.

A launch (`APP_ANALYSIS` with STATE Launch) says how the run before it ended: PREV_EXIT_REASON
(the Android ApplicationExitInfo name such as UserRequested, Anr, LowMemory, CrashNative),
PREV_EXIT_IMPORTANCE, PREV_EXIT (Background, Killed or Quit) and PREV_EXIT_AD (the ad format on
screen at the time, or None). The first launch has no previous run and carries none of these.

A "problem exit" is a reason that means the game failed or was killed for resources (see
PROBLEM_REASONS). Signaled is reported but not counted: it is ambiguous (the system and the
player's swipe-away can both look like it). Level exits that were Killed (`LEVEL_ANALYSIS`
STATE Left, REASON Killed) are counted apart, with how many were recovered.
"""

from .ads import _ratio

APP_EVENT = "APP_ANALYSIS"
DEVICE_EVENT = "DEVICE_ANALYSIS"
SESSION_EVENT = "session_start"
GROUPS = ("none", "app_version", "country", "platform", "device_tier", "ram_band", "device_model")
PROBLEM_REASONS = (
    "Anr",
    "Crash",
    "CrashNative",
    "DependencyDied",
    "ExcessiveResourceUsage",
    "InitializationFailure",
    "LowMemory",
)
RAM_BANDS = (  # MB below which a device is in the band
    (3072, "under 3 GB"),
    (5120, "3-5 GB"),
    (8192, "5-8 GB"),
)
TOP_REASONS = 3


def _row(row, reasons):
    known = row["known"]
    return {
        "launches": row["launches"],
        "launches_with_known_previous_exit": known,
        "problem_exits": row["problems"],
        "problem_exit_rate": _ratio(row["problems"], known),
        "problem_exits_with_ad_on_screen": row["problems_on_ad"],
        "previous_exit_reasons": reasons,
    }


def _reasons(rows, known, top=None):
    """{reason: {launches, share}} biggest first, from (reason, launches) rows."""
    ranked = sorted(rows, key=lambda item: (-item[1], item[0]))[:top]
    return {reason: {"launches": n, "share": _ratio(n, known)} for reason, n in ranked}


def killed_answer(row):
    if not row["left_events"]:
        return {"available": False, "note": "No level exits (LEVEL_ANALYSIS Left) in this range."}
    return {
        "available": True,
        "left_level_events": row["left_events"],
        "killed": row["killed"],
        "killed_share_of_left": _ratio(row["killed"], row["left_events"]),
        "killed_and_recovered": row["recovered"],
        "recovered_share_of_killed": _ratio(row["recovered"], row["killed"]),
        "means": "Level exits where the game was killed mid-level, and how many of those the "
        "game recovered (RECOVERED = 1). Not split by group_by.",
    }


def stability_answer(total, by_reason, by_exit, killed, group_by, groups):
    known = total["known"]
    result = {
        "available": True,
        "means": (
            "Each launch reports how the run before it ended. A problem exit is a previous "
            "exit whose reason is one of problem_reasons (a crash, an ANR, the system killing "
            "the game for memory or resources); Signaled is shown but not counted because it "
            "is ambiguous. problem_exit_rate = problem exits / launches whose previous exit "
            "is known (the first launch of an install has none). Shares are of those known "
            "exits. An ad on screen means the format was named in PREV_EXIT_AD."
        ),
        "problem_reasons": sorted(PROBLEM_REASONS),
        "all": _row(total, _reasons(by_reason, known)),
        "previous_exit_kinds": by_exit,
        "killed_in_a_level": killed,
        "group_by": group_by,
        "groups": groups,
    }
    if not known:
        result["note"] = (
            "No launch carries a previous exit reason: this game may not send PREV_EXIT_REASON."
        )
    if group_by in ("device_tier", "ram_band", "device_model"):
        result["groups_note"] = (
            "Device groups come from the player's latest device snapshot (DEVICE_ANALYSIS) or "
            "session device model; players without one are 'unknown'. ram_band edges are "
            "3072, 5120 and 8192 MB."
        )
    return result
