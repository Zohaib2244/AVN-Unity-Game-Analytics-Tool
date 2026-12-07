"""What separates players who stay (or pay) from those who don't: their first-day behaviour.

The cohort is the players whose first open (`first_open`) is in the range, like Acquisition. An
outcome splits them in two:

- `day_1`, `day_3`, `day_7`: came back, meaning any event on exactly that day after the first-open
  day. Only players whose day is already over in the data are counted (the others are left out,
  not counted as lost);
- `pays`: bought something (`IAP_ANALYSIS` Purchased) within the first 7 days. Purchases and
  everything the player did after their first one are kept out of what is compared.

What is compared is what each player did in their first `window_days` days: whether they sent each
kind of event (name and STATE) and sent it at least a few times, whether they played two sessions,
and who they are (country, platform, app version, device tier, RAM, model, OS, install source).

Each such fact splits the cohort into players with it and without it. It is reported only when both
sides have at least MIN_GROUP players and the gap is both at least MIN_POINTS and clear after a
generous allowance for the many facts tried (a wide 99.9% interval). Players who have the fact
are not necessarily the cause of the outcome: this is association, never cause.
"""

from . import (
    insights,
    player_groups,
)

IAP_EVENT = "IAP_ANALYSIS"
ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
OUTCOMES = {
    "day_1": ("came back on day 1", 1),
    "day_3": ("came back on day 3", 3),
    "day_7": ("came back on day 7", 7),
    "pays": ("paid in their first 7 days", 7),
}
PAY_DAYS = 7
MAX_PLAYERS = 100_000
MAX_WINDOW = 3
MIN_GROUP = 30  # players on each side of a fact
MIN_POINTS = 5.0  # percentage points between the sides
Z = 3.29  # 99.9%: many facts are tried, so only a clear gap is reported
MAX_KEYS = 80  # kinds of event tried, most common first
MAX_SHOWN = 8  # findings per direction
CATEGORIES = {
    "country": "from {}",
    "platform": "on {}",
    "app_version": "on version {}",
    "tier": "on a {} device",
    "ram_band": "with {} of RAM",
    "model": "on a {}",
    "os_version": "on {}",
    "media_source": "from the {} install source",
}


def _pct(value):
    return f"{value * 100:.1f}%"


def _times(window_days):
    return "on their first day" if window_days == 1 else f"in their first {window_days} days"


def _event_label(labeler, key, window_days, at_least=1):
    """ "had “Level · Completed” at least 2 times on their first day": the game's own dictionary
    names the event when it has one."""
    name, _, state = key.partition(" ")
    human = labeler.label(name, {"STATE": state} if state else {}) or key
    count = "" if at_least <= 1 else f" at least {at_least} times"
    return f"had “{human}”{count} {_times(window_days)}", human


def _chip(feature):
    """The Players-group chip that holds these players, when one says it exactly (or nearly: an
    event chip means 'ever sent', not 'sent in the first days')."""
    kind = feature["kind"]
    if kind == "event" and feature.get("at_least", 1) <= 1:
        name, _, state = feature["key"].partition(" ")
        chip = {"kind": "event", "event": name}
        if state:
            chip |= {"param": "STATE", "values": [state]}
        return chip
    if kind == "media_source":
        return {"kind": "media_source", "values": [feature["value"]]}
    return None


COUNTS = ("players", "count", "reached", "signature")


def ranked(features, reached, total, signature, opposite, min_group=None, min_points=None, z=None):
    """Pure: the findings from counted features: each has `count` (eligible players with it) and
    `reached` (of those, who met the outcome); `reached` and `total` are the same for everyone.
    `signature(feature)` is equal for two features exactly when they hold the same players, and
    `opposite(signature)` is the signature of the other eligible players. The limits default to
    MIN_GROUP, MIN_POINTS and Z."""
    min_group = MIN_GROUP if min_group is None else min_group
    min_points = MIN_POINTS if min_points is None else min_points
    z = Z if z is None else z
    candidates = []
    for feature in features:
        players = feature["count"]
        if players < min_group or total - players < min_group:
            continue
        a = {"reached": feature["reached"], "players": players}
        b = {"reached": reached - a["reached"], "players": total - players}
        gap = player_groups.difference(a, b, z)
        if gap is None or gap["includes_zero"] or abs(gap["percentage_points"]) < min_points:
            continue
        item = {
            **{k: v for k, v in feature.items() if k not in COUNTS},
            "with": {**a, "rate": round(a["reached"] / a["players"], 4)},
            "without": {**b, "rate": round(b["reached"] / b["players"], 4)},
            "points": gap["percentage_points"],
            "interval": gap["interval"],
        }
        candidates.append((item, signature(feature)))
    # The same players, or exactly the opposite players ("completed" and "failed"), say the same
    # thing twice: keep the one that reads as "more likely", else the first.
    candidates.sort(
        key=lambda pair: (pair[0]["points"] < 0, -abs(pair[0]["points"]), pair[0]["label"])
    )
    found, seen = [], set()
    for item, signed in candidates:
        if signed in seen or opposite(signed) in seen:
            continue
        seen.add(signed)
        found.append(item)
    found.sort(key=lambda item: (-abs(item["points"]), item["label"]))
    return found


def _words(item, verb):
    return (
        f"{_pct(item['with']['rate'])} of the {item['with']['players']:,} players who "
        f"{item['label']} {verb}, against {_pct(item['without']['rate'])} of the "
        f"{item['without']['players']:,} who didn't"
    )


def checked(outcome, window_days):
    """(the outcome's words, its day, the window) after checking the question."""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome is one of: {', '.join(OUTCOMES)}.")
    window_days = int(window_days or 1)
    if not 1 <= window_days <= MAX_WINDOW:
        raise ValueError(f"window_days is a whole number from 1 to {MAX_WINDOW}.")
    label, day = OUTCOMES[outcome]
    if window_days > day and outcome != "pays":
        raise ValueError(
            f"To look at {window_days} days of play, ask about day {window_days} or later."
        )
    return label, day, window_days


NO_PURCHASES = {
    "available": False,
    "note": "The game sends no purchases (IAP_ANALYSIS Purchased), so there is "
    "nobody to compare payers with.",
}
NO_COHORT = {
    "available": False,
    "note": "No player opened the game for the first time in this range (with these filters).",
}


def too_few(eligible, met, label):
    """The answer when the two sides are too small to compare, else None."""
    if eligible < 2 * MIN_GROUP or not met or met == eligible:
        return {
            "available": False,
            "note": f"Too few players to compare: {eligible:,} first-time players "
            f"with their day over, {met:,} of whom {label}. Pick a wider range.",
        }
    return None


def skipped_names(outcome):
    """SDK bookkeeping says nothing about play (sessions have their own fact); attribution
    arrives whenever; purchases are the outcome when the question is who pays."""
    return sorted({*insights.SDK_EVENTS, ATTRIBUTION, *([IAP_EVENT] if outcome == "pays" else [])})


def event_feature(labeler, key, window_days, at_least=1):
    """An event fact (without its players): sent `key` (at least `at_least` times)."""
    fact_label, human = _event_label(labeler, key, window_days, at_least)
    if at_least <= 1:
        return {"kind": "event", "key": key, "human": human, "label": fact_label}
    return {"kind": "event", "key": key, "human": human, "at_least": at_least, "label": fact_label}


def sessions_feature(window_days):
    return {"kind": "sessions", "label": f"played two or more sessions {_times(window_days)}"}


def category_feature(name, value):
    return {"kind": name, "value": value, "label": CATEGORIES[name].format(value)}


def answer(found, outcome, window_days, eligible, met, facts_tried):
    """The page from the ranked findings and the counts."""
    label = OUTCOMES[outcome][0]
    for item in found:
        item["words"] = _words(item, label)
        chip = _chip(item)
        if chip:
            item["chip"] = chip
    more = [item for item in found if item["points"] > 0][:MAX_SHOWN]
    fewer = [item for item in found if item["points"] < 0][:MAX_SHOWN]
    base = met / eligible
    window = _times(window_days)
    if found:
        top = max(found, key=lambda item: abs(item["points"]))
        summary = (
            f"{_pct(base)} of {eligible:,} new players {label}. The biggest gap: {top['words']}."
        )
    else:
        summary = (
            f"{_pct(base)} of {eligible:,} new players {label}. Nothing they did {window} "
            "separates the two groups clearly."
        )
    return {
        "available": True,
        "outcome": outcome,
        "outcome_label": label,
        "window_days": window_days,
        "summary": summary,
        "means": (
            f"Players whose first open is in the range and whose day is over. Outcome: {label}"
            + (
                " (any event that day)."
                if outcome != "pays"
                else " (IAP_ANALYSIS Purchased; the purchase and what followed are not compared)."
            )
            + f" Each fact is what the player did {window} or who they are; a fact is listed "
            f"only with at least {MIN_GROUP} players on each side and a gap of at least "
            f"{MIN_POINTS:g} points that holds up under a wide margin (99.9%), because many "
            "facts are tried. This is association, not cause."
        ),
        "players": eligible,
        "outcome_players": met,
        "rate": round(base, 4),
        "facts_tried": facts_tried,
        "more_likely": more,
        "less_likely": fewer,
    }


def compare(features, outcome_set, eligible, min_group=None, min_points=None, z=None):
    """Pure: `features` is a list of {"label", "kind", "players": set}; `outcome_set` the eligible
    players who met the outcome; `eligible` all players counted. Returns the findings (ranked by
    the gap), each with both sides' counts and a sentence."""

    def counted():
        for feature in features:
            with_ = feature["players"] & eligible
            yield {
                **feature,
                "players": with_,
                "count": len(with_),
                "reached": len(with_ & outcome_set),
            }

    everyone = frozenset(eligible)
    return ranked(
        counted(),
        len(outcome_set),
        len(eligible),
        lambda feature: frozenset(feature["players"]),
        lambda signature: everyone - signature,
        min_group,
        min_points,
        z,
    )
