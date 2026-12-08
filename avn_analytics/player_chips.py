"""Player groups as chips: plain conditions such as "came from D7 WW or HIT33", "earned at least
$0.50" or "highest level 20 to 40", all of which must hold.

Each chip becomes a segment condition (segments.py): "players who, over everything they ever sent,
match this". So a group keeps the same players whatever days a page shows, and every read that goes
through insights.where honours it. Two kinds of condition come out of here:

- event conditions ({"event", "param", "values", "missing"}), like install-source segments;
- aggregate conditions ({"aggregate": ...}): a per-player sum, count or extreme over some events,
  between a minimum and a maximum (see segments.clause);
- player lists ({"players": [...]}) for what SQL alone can't say: whether a player has paid back
  what they cost, which needs the cost service's numbers (costs.py), or has gone quiet longer than
  their own habit (churn_risk.py).

The chip shapes are checked here; anything unexpected is a ValueError with a sentence for people.
"""

import math
from datetime import UTC, date, datetime, timedelta

from . import segments

ATTRIBUTION = "ATTRIBUTION_ANALYSIS"
AD = "AD_ANALYSIS"
LEVEL = "LEVEL_ANALYSIS"
MAX_CHIPS = 8
MAX_VALUES = 50
NAME_LIMIT = 128

KINDS = (
    "campaign",
    "media_source",
    "install_type",
    "installed",
    "ad_format",
    "ad_network",
    "ad_creative",
    "ad_failed",
    "earned",
    "paid_back",
    "cost",
    "highest_level",
    "stopped_on",
    "days_active",
    "sessions",
    "last_seen",
    "churn_risk",
    "event",
)


def _values(chip):
    values = chip.get("values")
    if not isinstance(values, list) or not values or len(values) > MAX_VALUES:
        raise ValueError(f"Pick 1 to {MAX_VALUES} values.")
    return [str(value)[:NAME_LIMIT] for value in values]


def _number(chip, key):
    value = chip.get(key)
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number.") from None
    if not math.isfinite(number) or number < 0 or number > 1e9:
        raise ValueError(f"{key} is out of range.")
    return number


def _range(chip):
    low, high = _number(chip, "min"), _number(chip, "max")
    if low is None and high is None:
        raise ValueError("Give a lowest or a highest value.")
    if low is not None and high is not None and high < low:
        raise ValueError("The highest value is below the lowest.")
    return low, high


def _aggregate(measure, low, high, **extra):
    return {"aggregate": measure, "min": low, "max": high, **extra}


def _day(value):
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValueError("Days are written YYYY-MM-DD.") from None


def conditions(chips, now=None):
    """The segment conditions for a list of chips, all of which must hold. Cost chips are
    returned as {"cost": ...} placeholders for `resolve_costs` to turn into player lists."""
    if not chips:
        return []
    if not isinstance(chips, list) or len(chips) > MAX_CHIPS:
        raise ValueError(f"Use at most {MAX_CHIPS} conditions in a group.")
    now = now or datetime.now(UTC)
    found = []
    for chip in chips:
        if not isinstance(chip, dict) or chip.get("kind") not in KINDS:
            raise ValueError("Unknown kind of condition.")
        kind = chip["kind"]
        if kind == "campaign":
            found.append({"event": ATTRIBUTION, "param": "CAMPAIGN", "values": _values(chip)})
        elif kind == "media_source":
            found.append({"event": ATTRIBUTION, "param": "MEDIA_SOURCE", "values": _values(chip)})
        elif kind == "install_type":
            value = chip.get("value")
            if value == "paid":
                found.append(
                    {"event": ATTRIBUTION, "param": "AF_STATUS", "values": ["Non-organic"]}
                )
            elif value == "organic":
                found.append({"event": ATTRIBUTION, "param": "AF_STATUS", "values": ["Organic"]})
            elif value == "none":
                found.append(
                    {"event": ATTRIBUTION, "param": "STATE", "values": ["Install"], "missing": True}
                )
            else:
                raise ValueError("Install type is paid, organic or none.")
        elif kind == "installed":
            first = _day(chip.get("from")) if chip.get("from") else None
            last = _day(chip.get("to")) if chip.get("to") else None
            if not first and not last:
                raise ValueError("Give the first or last install day.")
            found.append(
                _aggregate(
                    "first_seen",
                    first,
                    (date.fromisoformat(last) + timedelta(days=1)).isoformat() if last else None,
                    events=["first_open"],
                )
            )
        elif kind == "ad_format":
            found.append(
                _aggregate(
                    "count",
                    1,
                    None,
                    events=[AD],
                    tests=[["STATE", ["Show"]], ["FORMAT", _values(chip)]],
                )
            )
        elif kind == "ad_network":
            found.append(
                _aggregate(
                    "count",
                    1,
                    None,
                    events=[AD],
                    tests=[["STATE", ["Revenue"]], ["NETWORK", _values(chip)]],
                )
            )
        elif kind == "ad_creative":
            found.append(
                _aggregate(
                    "count",
                    1,
                    None,
                    events=[AD],
                    tests=[["STATE", ["Revenue"]], ["CREATIVE_ID", _values(chip)]],
                )
            )
        elif kind == "ad_failed":
            tests = [["STATE", ["Failed", "LoadFailed"]]]
            if chip.get("values"):
                tests.append(["FORMAT", _values(chip)])
            low = _number(chip, "min") or 1
            found.append(_aggregate("count", low, None, events=[AD], tests=tests))
        elif kind == "earned":
            low, high = _range(chip)
            found.append(
                _aggregate(
                    "sum",
                    low,
                    high,
                    events=[AD, LEVEL],
                    params=["REVENUE", "BANNER_REVENUE"],
                    tests=[],
                    zero_when_missing=True,
                )
            )
        elif kind in ("paid_back", "cost"):
            found.append({"cost": kind, "min": _range(chip)[0], "max": _range(chip)[1]})
        elif kind == "highest_level":
            low, high = _range(chip)
            found.append(
                _aggregate(
                    "max",
                    low,
                    high,
                    events=[LEVEL],
                    params=["LEVEL_NUMBER"],
                    tests=[["STATE", ["Started"]]],
                )
            )
        elif kind == "stopped_on":
            level = _number(chip, "level")
            if level is None:
                raise ValueError("Give the level they stopped on.")
            found.append(
                _aggregate(
                    "max",
                    level,
                    level,
                    events=[LEVEL],
                    params=["LEVEL_NUMBER"],
                    tests=[["STATE", ["Started"]]],
                )
            )
        elif kind == "days_active":
            low, high = _range(chip)
            found.append(_aggregate("days", low, high))
        elif kind == "sessions":
            low, high = _range(chip)
            found.append(_aggregate("sessions", low, high))
        elif kind == "last_seen":
            within, beyond = _number(chip, "within_days"), _number(chip, "more_than_days")
            if within is None and beyond is None:
                raise ValueError("Say how many days ago.")
            stamp = lambda days: (now - timedelta(days=days)).isoformat()  # noqa: E731
            found.append(
                _aggregate(
                    "last_seen",
                    stamp(within) if within is not None else None,
                    stamp(beyond) if beyond is not None else None,
                )
            )
        elif kind == "churn_risk":
            from .churn_risk import CHOICES

            value = chip.get("value") or "any"
            if value not in CHOICES:
                raise ValueError("At risk is slipping, gone or either.")
            found.append({"churn": value})
        elif kind == "event":
            event = str(chip.get("event") or "")[:NAME_LIMIT]
            if not event:
                raise ValueError("Choose an event.")
            tests = []
            rule = None
            if chip.get("param") and ("op" in chip or "rule_value" in chip):
                from .ch.filters import Binder, rule_test_sql
                from .models import FunnelStep

                rule = FunnelStep.model_validate(
                    {
                        "event": event,
                        "param": chip["param"],
                        "op": chip.get("op", "eq"),
                        "value": str(chip.get("rule_value", "")),
                    }
                ).model_dump()
                # Reject invalid numeric comparisons before saving.
                rule_test_sql(Binder(), rule["param"], rule["op"], rule["value"])
            elif chip.get("param"):
                tests.append([str(chip["param"])[:80], _values(chip)])
            if chip.get("never"):
                found.append(
                    {
                        "aggregate": "count",
                        "min": 1,
                        "max": None,
                        "events": [event],
                        "tests": tests,
                        "missing": True,
                        "rule": rule,
                    }
                )
            else:
                found.append(
                    _aggregate(
                        "count",
                        _number(chip, "min") or 1,
                        None,
                        events=[event],
                        tests=tests,
                        rule=rule,
                    )
                )
    return found


def resolve_costs(storage, game_id, found, *, members, cost_values):
    """Turn {"cost": ...} and {"churn": ...} placeholders into lists of the players who meet them:
    their campaign's cost per install on their install day (cost), their ad revenue over it
    (paid_back, in %), or those who have gone quiet longer than usual (churn_risk).

    members(which) and cost_values() read them (ch/pages/players_chips.py)."""
    if not any("cost" in item or "churn" in item for item in found):
        return found

    value = None
    resolved = []
    for item in found:
        if "churn" in item:
            resolved.append({"players": members(item["churn"])})
            continue
        if "cost" not in item:
            resolved.append(item)
            continue
        if value is None:
            value = cost_values()
        low, high = segments.money(item["min"]), segments.money(item["max"])
        keep = sorted(
            pid
            for pid, numbers in value.items()
            if (low is None or numbers[item["cost"]] >= low)
            and (high is None or numbers[item["cost"]] <= high)
        )
        resolved.append({"players": keep})
    return resolved


def _cost_values(storage, game_id, *, loader):
    from . import acquisition_report, costs

    game = storage.get_game(game_id)
    data = loader(storage, game_id, "1900-01-01T00:00:00Z", "2299-12-31T00:00:00Z", {})
    players = data.get("players") or []
    days = sorted({item["cday"] for item in players})
    rows = []
    if days:
        state = costs.ensure(storage, game, days[0], days[-1])
        if state["state"] in ("ok", "failed"):
            rows = costs.rows(storage, game, days[0], days[-1])
    spend, bought = {}, {}
    for row in rows:
        key = (row["network"], row["campaign"], row["day"])
        spend[key] = spend.get(key, 0.0) + row["cost"]
        bought[key] = bought.get(key, 0) + row["installs"]
    value = {}
    for item in players:
        if acquisition_report._updated(item, data["first_day"]):
            continue
        key = (item["media_source"], item["campaign"], item["cday"])
        if not bought.get(key) or not spend.get(key):
            continue
        cpi = spend[key] / bought[key]
        earned = segments.money(sum(item["days"].values()))
        value[item["pid"]] = {
            "cost": segments.money(cpi),
            "paid_back": segments.money(100 * earned / cpi),
        }
    return value


TOP_CREATIVES = 60


def _campaign_sources(pairs):
    """{campaign: media source}: the source most of a campaign's players installed through, so a
    campaign can be shown under its media source."""
    best = {}
    for row in sorted(pairs, key=lambda row: (-row["players"], str(row["source"]))):
        if row["source"] is not None:
            best.setdefault(str(row["campaign"]), str(row["source"]))
    return best


def _option_lists(values):
    return {
        "campaign": values(ATTRIBUTION, "CAMPAIGN", (("STATE", "Install"),)),
        "media_source": values(ATTRIBUTION, "MEDIA_SOURCE", (("STATE", "Install"),)),
        "ad_format": values(AD, "FORMAT", (("STATE", "Show"),)),
        "ad_network": values(AD, "NETWORK", (("STATE", "Revenue"),)),
        "ad_creative": values(AD, "CREATIVE_ID", (("STATE", "Revenue"),), TOP_CREATIVES),
    }


def cost_per_install(storage, game, first_day, last_day):
    """Paid install cost keyed by network, campaign and ISO UTC day."""
    from . import costs

    if not first_day or not storage.settings.cost_api_url:
        return {}
    costs.ensure(storage, game, first_day, last_day)
    spend, bought = {}, {}
    for row in costs.rows(storage, game, first_day, last_day):
        key = (row["network"], row["campaign"], row["day"])
        spend[key] = spend.get(key, 0.0) + row["cost"]
        bought[key] = bought.get(key, 0) + row["installs"]
    return {key: cost / bought[key] for key, cost in spend.items() if cost and bought[key]}


def values_answer(storage, game, found):
    """player_values from {pid: {campaign, cday, earned}} (shared with ch/pages/players_chips)."""
    days = sorted({item["cday"] for item in found.values() if item["cday"]})
    costs = cost_per_install(storage, game, days[0], days[-1]) if days else {}
    result = {}
    for pid, item in found.items():
        key = (item["source"], item["campaign"], item["cday"])
        cpi = costs.get(key)
        earned = round(segments.money(item["earned"] or 0.0), 4)
        result[pid] = {
            "source": item["source"],
            "campaign": item["campaign"],
            "install_day": item["cday"],
            "earned": earned,
            "cost": round(cpi, 4) if cpi else None,
            "paid_back": round(earned / cpi, 4) if cpi else None,
        }
    return result
