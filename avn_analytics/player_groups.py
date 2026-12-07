"""Compare early experiences among first-observed players with complete follow-up windows.

Population filters apply to the first observed event. Later version/country changes do not
remove follow-up events. Only environment filters continue to apply to the history. Raw
records are never changed; temporary tables and the standard read source serve this read.
"""

import math

REASONS = {
    "earlier_history": "First observed before the chosen dates",
    "baseline_filters": "First observed event does not match population filters",
    "excluded_player": "Excluded player ID",
    "excluded_event": "Matched an exclusion before the entry level",
    "no_entry": "No recorded start of the entry level",
    "advanced_save": "First recorded progression is not a start of the entry level",
}


def wilson(reached, players, z=1.959963984540054):
    """Wilson score interval (95% unless `z` says otherwise), in proportions; undefined for an
    empty group."""
    if not players:
        return None
    p = reached / players
    denominator = 1 + z * z / players
    center = (p + z * z / (2 * players)) / denominator
    half = z * math.sqrt(p * (1 - p) / players + z * z / (4 * players * players)) / denominator
    return max(0, center - half), min(1, center + half)


def difference(a, b, z=1.959963984540054):
    """Newcombe interval for the independent A-minus-B difference, using Wilson limits."""
    if not a["players"] or not b["players"]:
        return None
    pa, pb = a["reached"] / a["players"], b["reached"] / b["players"]
    la, ua = wilson(a["reached"], a["players"], z)
    lb, ub = wilson(b["reached"], b["players"], z)
    delta = pa - pb
    low = max(-1, delta - math.hypot(pa - la, ub - pb))
    high = min(1, delta + math.hypot(ua - pa, pb - lb))
    return {
        "percentage_points": round(delta * 100, 2),
        "interval": [round(low * 100, 2), round(high * 100, 2)],
        "includes_zero": low <= 0 <= high,
        "method": "Newcombe 95% interval, independent groups",
    }


def _labels(behavior):
    if behavior["kind"] == "saved_groups":
        return f"A · {behavior['group_a']['name']} only", f"B · {behavior['group_b']['name']} only"
    if behavior["kind"] == "parameter" and behavior["comparison"] == "equals":
        return f"A · equals {behavior['value']}", "B · other recorded values"
    unit = (
        " s"
        if behavior["kind"] == "level_duration"
        else " events"
        if behavior["kind"] == "event_count"
        else ""
    )
    return f"A · ≤ {behavior['split']:g}{unit}", f"B · > {behavior['split']:g}{unit}"
