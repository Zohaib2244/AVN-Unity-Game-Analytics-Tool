"""Game systems: the economy, power-ups, onboarding and the store.

Each reads the analysis events a game's own code sends (the AVN events standard names):

- `ECONOMY_ANALYSIS`: CURRENCY, STATE Earned or Spent, SOURCE, AMOUNT, BALANCE, DETAIL,
  LEVEL_NUMBER.
- `POWERUP_ANALYSIS`: STATE Obtained or Used, POWERUP, SOURCE, TRIGGER, AMOUNT, LEVEL_NUMBER.
- `TUTORIAL_ANALYSIS`: STATE Shown, Completed or Interrupted, TUTORIAL, SECONDS.
- `SCREEN_ANALYSIS`: SCREEN, STATE Opened, Interaction or Closed, ACTION, CLOSED_BY, SECONDS_OPEN.
- `IAP_ANALYSIS`: STATE Clicked, Purchased, Failed or SubActivated, PRODUCT, PRICE, PRICE_CURRENCY.

A game that doesn't send what a read needs gets `available: false` and a sentence, never zeros.
Money in the store is reported per currency and never converted. Everything here is read-only.
"""

from collections import defaultdict
from statistics import median

from .ads import _absent, _money, _ratio

ECONOMY_EVENT = "ECONOMY_ANALYSIS"
POWERUP_EVENT = "POWERUP_ANALYSIS"
TUTORIAL_EVENT = "TUTORIAL_ANALYSIS"
SCREEN_EVENT = "SCREEN_ANALYSIS"
IAP_EVENT = "IAP_ANALYSIS"
LEVEL_EVENT = "LEVEL_ANALYSIS"
ECONOMY_VIEWS = ("currency", "powerups")
REACHED_LEVELS = (1, 3, 5, 10)
DEFAULT_BAND = 25
MAX_BAND = 1000
MAX_BANDS = 40
MAX_CURRENCIES = 10


def _limit(value, default=15):
    return max(1, min(int(value or default), 40))


def _by(rows):
    """Group (key, value) pairs into {key: [values]}."""
    grouped = defaultdict(list)
    for key, value in rows:
        grouped[key].append(value)
    return grouped


# --- economy -------------------------------------------------------------------------------------


def flow_answer(total, sources, details):
    amount = total["amount"]
    return {
        "amount": _money(amount),
        "events": total["events"],
        "players": total["players"],
        "by_source": [
            {
                "source": row["source"],
                "amount": _money(row["amount"]),
                "events": row["events"],
                "share": _ratio(row["amount"], amount),
            }
            for row in sources
        ],
        "top_details": [
            {"detail": row["detail"], "amount": _money(row["amount"]), "events": row["events"]}
            for row in details
        ],
    }


def currencies_answer(currencies, band):
    return {
        "available": True,
        "view": "currency",
        "means": (
            "Per currency: what players earned and spent (total amount, events, distinct "
            "players), split by SOURCE with its share of the total and the most common DETAIL "
            "values. share_of_earned_from_rewarded_ads is the part of everything earned whose "
            f"source is rewarded_ad. median_balance_by_level_band is the median of the BALANCE "
            f"readings the events carry, by bands of {band} levels (LEVEL_NUMBER)."
        ),
        "band": band,
        "currencies": currencies,
    }


def powerups_answer(rows, breakdown, players):
    found = defaultdict(lambda: {"obtained": None, "used": None})
    for row in rows:
        found[row["powerup"]][row["state"].lower()] = row
    result = []
    for name, states in found.items():
        entry = {"powerup": name, "players": players[name]}
        for state, label in (("obtained", "by_source"), ("used", "by_trigger")):
            row = states[state]
            entry[state] = {
                "amount": _money(row["amount"]) if row else 0,
                "events": row["events"] if row else 0,
                "players": row["players"] if row else 0,
                label: {
                    item["how"]: _money(item["amount"])
                    for item in breakdown
                    if item["powerup"] == name and item["state"] == state.capitalize()
                },
            }
        result.append(entry)
    # POWERUP can be sent as 1 and as "1": compare the text, never an int with a str.
    result.sort(key=lambda e: (-(e["obtained"]["events"] + e["used"]["events"]), str(e["powerup"])))
    return {"available": True, "powerups": result}


def completion_answer(rows):
    if not rows:
        return {
            "available": False,
            "note": "No level results carry POWERUPS_USED in this range, so completion can't be "
            "compared with and without power-ups.",
        }
    found = {bool(row["with_powerups"]): row for row in rows}

    def side(key):
        row = found.get(key)
        results = row["results"] if row else 0
        completed = row["completed"] if row else 0
        return {
            "level_results": results,
            "completed": completed,
            "completed_share": _ratio(completed, results),
        }

    return {
        "available": True,
        "with_powerups": side(True),
        "without_powerups": side(False),
        "means": (
            "Among level results (Completed or Failed) that report POWERUPS_USED: the share "
            "completed when power-ups were used in the attempt against when none were. This "
            "shows association, not cause: players reach for power-ups on harder levels."
        ),
    }


def economy_answer(powerups, completion):
    if not powerups["available"] and not completion["available"]:
        return _absent("power-up events", "POWERUP_ANALYSIS or POWERUPS_USED on level results")
    return {
        "available": True,
        "view": "powerups",
        "means": (
            "Per power-up: how many were obtained (amount by SOURCE: Coins, Gift, RewardedAd) "
            "and used (amount by TRIGGER: Tutorial or Player), with the distinct players. An "
            "event with no AMOUNT counts as one."
        ),
        "powerups": powerups["powerups"],
        **({"powerups_note": powerups["note"]} if not powerups["available"] else {}),
        "completion_with_and_without_powerups": completion,
    }


# --- onboarding ----------------------------------------------------------------------------------


def tutorials_answer(rows, seconds):
    return {
        "available": True,
        "means": (
            "Per tutorial: players it was shown to, players who completed it, players who were "
            "interrupted, and completion_rate = players completed / players shown. "
            "median_seconds_to_complete is the median SECONDS of its Completed events."
        ),
        "tutorials": [
            {
                "tutorial": row["tutorial"],
                "players_shown": row["shown"],
                "players_completed": row["completed"],
                "players_interrupted": row["interrupted"],
                "completion_rate": _ratio(row["completed"], row["shown"]),
                "median_seconds_to_complete": round(median(seconds[row["tutorial"]]), 1)
                if seconds.get(row["tutorial"])
                else None,
            }
            for row in rows
        ],
    }


def first_session_answer(cohort, rows):
    levels = [row["level"] for row in rows if row["level"] is not None]
    seconds = [round(row["seconds"], 1) for row in rows if row["seconds"] is not None]
    return {
        "available": True,
        "means": (
            "Players whose first open (first_open) was in the range, followed through that "
            "first session only (the session of the first open). reached_level_share is the "
            "share of the whole cohort whose highest Completed level in that session was at "
            "least that number."
        ),
        "cohort_players": cohort,
        "completed_a_level_share": _ratio(len(levels), cohort),
        "reached_level_share": {
            f"level_{number}": {
                "players": sum(1 for level in levels if level >= number),
                "share": _ratio(sum(1 for level in levels if level >= number), cohort),
            }
            for number in REACHED_LEVELS
        },
        "median_seconds_to_first_completed_level": round(median(seconds), 1) if seconds else None,
    }


def onboarding_answer(tutorials, first):
    if not tutorials["available"] and not first["available"]:
        return _absent("tutorial events or first opens", "TUTORIAL_ANALYSIS or first_open")
    return {"available": True, "tutorials": tutorials, "first_session": first}


# --- store ---------------------------------------------------------------------------------------


def screens_answer(rows, seconds, closed, actions, active):
    result = []
    for row in rows:
        name = row["screen"]
        ends = sum(count for _, count in closed.get(name, []))
        result.append(
            {
                "screen": name,
                "opens": row["opens"],
                "players": row["players"],
                "share_of_active_players": _ratio(row["players"], active),
                "median_seconds_open": round(median(seconds[name]), 1)
                if seconds.get(name)
                else None,
                "closed_by": {
                    how: {"closes": count, "share": _ratio(count, ends)}
                    for how, count in closed.get(name, [])
                },
                "top_actions": [
                    {"action": action, "events": count, "players": players}
                    for action, count, players in actions.get(name, [])[:5]
                ],
            }
        )
    return {"available": True, "screens": result}


def purchases_answer(rows, money, totals, reasons, counts):
    result = {
        "available": True,
        "products": [
            {
                "product": row["product"],
                "clicks": row["clicks"],
                "players_clicking": row["clicking"],
                "purchases": row["purchases"],
                "players_purchasing": row["buyers"],
                "purchases_per_click": _ratio(row["purchases"], row["clicks"]),
                "failures": row["failures"],
                "top_failure_reasons": {
                    reason: count for reason, count in reasons.get(row["product"], [])[:3]
                },
                "subscriptions_activated": row["subscriptions"],
                "revenue_by_currency": money.get(row["product"], {}),
            }
            for row in rows
        ],
        "revenue_by_currency": {key: _money(value) for key, value in sorted(totals.items())},
    }
    if counts[0] and not counts[1]:
        result["note"] = (
            "There are store clicks but no Purchased events in this range: the game may only "
            "send clicks so far, so purchases and revenue are not measured."
        )
    return result


def store_answer(screens, purchases, active):
    if not screens["available"] and not purchases["available"]:
        return _absent("screen or purchase events", "SCREEN_ANALYSIS or IAP_ANALYSIS")
    return {
        "available": True,
        "means": (
            "screens: opens, distinct players who opened it and their share of all active "
            "players (anyone with an event in the range), the median SECONDS_OPEN, how closes "
            "split by CLOSED_BY (for example Dismissed or Purchased) and the most common "
            "ACTION values. purchases: per product the clicks, purchases, failures (with the "
            "usual REASON) and activated subscriptions; revenue is the sum of PRICE of "
            "Purchased events per PRICE_CURRENCY and is never converted between currencies."
        ),
        "active_players": active,
        "screens": screens,
        "purchases": purchases,
    }
