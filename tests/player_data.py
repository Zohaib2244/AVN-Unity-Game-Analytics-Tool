"""A game for the player-row parity tests: the SDK-shaped synthetic game plus the events it lacks.

The synthetic SDK game has no `first_open`, no purchases, no banner revenue and every event
declares its environment. This adds players that open the game (some twice, as a reinstall would),
get an install record (some two, and some none), pay, click the store, earn banner revenue, play
around midnight, send events that declare no environment (they inherit their session's), and carry
different versions, builds and countries, so every reader has an edge case to disagree on.
"""

import random
from datetime import timedelta
from uuid import UUID

from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk

from avn_analytics.models import Batch

SOURCES = ("unityads_int", "applovin_int", "organic", "googleadwords_int")
COUNTRIES = ("US", "IN", "DE", None)
LEVELS = ("Started", "Completed", "Failed")


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def extra_batches(seed=7, players=45, days=16):
    """(country, batch) pairs of extra players, deterministic for a seed."""
    rng = random.Random(seed)
    batches = []
    for number in range(players):
        device = f"extra-{number:03d}"
        user = f"user-{number:03d}" if number % 7 == 0 else None
        country = COUNTRIES[number % len(COUNTRIES)]
        environment = ("production", "production", "development", None)[number % 4]
        first = rng.randrange(days - 1)
        version = f"1.{rng.randrange(3)}.0"
        sessions = []
        day = first
        for visit in range(1 + rng.randrange(6)):
            hour = rng.choice((0, 1, 5, 12, 22, 23))
            moment = ANCHOR - timedelta(days=days - day, hours=-hour, minutes=rng.randrange(60))
            session = f"{device}-s{visit}"
            context = {
                "device_id": device,
                "session_id": session,
                "app_version": version if visit < 3 else "1.3.0",
                "build": "100" if visit < 3 else "103",
                "platform": "android",
            }
            if user:
                context["user_id"] = user
            if environment:
                context["environment"] = environment
            events = []

            def emit(name, params, seconds=2, *, events=events, **fields):
                nonlocal moment
                moment += timedelta(seconds=seconds, microseconds=rng.randrange(999_999))
                events.append(
                    {
                        "event_id": str(UUID(int=rng.getrandbits(128), version=4)),
                        "name": name,
                        "params": params,
                        "client_ts": _stamp(moment),
                        **fields,
                    }
                )

            start = {"session_number": visit + 1}
            if environment is None:  # the session says it, the events don't
                start["environment"] = "development" if number % 8 == 3 else "production"
            emit("session_start", start, 0)
            if visit == 0:
                emit("first_open", {})
                source = rng.choice(SOURCES)
                if number % 5 != 4:  # nothing for the one in five without an install record
                    emit(
                        "ATTRIBUTION_ANALYSIS",
                        {
                            "STATE": "Install",
                            "MEDIA_SOURCE": source,
                            **(
                                {}
                                if source == "organic"
                                else {"CAMPAIGN": f"camp_{rng.randrange(3)}"}
                            ),
                            "CHANNEL": "unity",
                            "AF_STATUS": "Organic" if source == "organic" else "Non-organic",
                        },
                        5,
                    )
                    if number % 11 == 0:  # a second record with another campaign, later
                        emit(
                            "ATTRIBUTION_ANALYSIS",
                            {"STATE": "Install", "MEDIA_SOURCE": "late_int", "CAMPAIGN": "camp_9"},
                            50,
                        )
            if visit == 2 and number % 9 == 0:  # a reinstall sends it again, some days later
                emit("first_open", {}, 1)
            level = 1 + visit * 2
            for state in LEVELS[: 2 + rng.randrange(2)]:
                params = {"STATE": state, "LEVEL_NUMBER": level}
                if state == "Completed":
                    params["BANNER_REVENUE"] = round(rng.uniform(0.001, 0.01), 6)
                emit("LEVEL_ANALYSIS", params, 20)
            if rng.random() < 0.7:
                ad = f"{device}-ad{visit}"
                format_ = rng.choice(("Interstitial", "Rewarded", "Banner"))
                emit("AD_ANALYSIS", {"STATE": "Show", "FORMAT": format_, "AD_ID": ad})
                emit(
                    "AD_ANALYSIS",
                    {
                        "STATE": "Revenue",
                        "FORMAT": format_,
                        "AD_ID": ad,
                        "NETWORK": rng.choice(("AppLovin", "Unity")),
                        "CREATIVE_ID": f"cr{rng.randrange(4)}",
                        "REVENUE": round(rng.uniform(0.0001, 0.03), 6),
                    },
                )
            if rng.random() < 0.15:
                emit("IAP_ANALYSIS", {"STATE": "Clicked", "PRODUCT": "coins"})
            if rng.random() < 0.1:
                emit("IAP_ANALYSIS", {"STATE": "Purchased", "PRODUCT": "coins"})
            emit("session_end", {"end_reason": "background"})
            rows = [{**context, **event} for event in events]
            batches.append((country, {"events": rows}))
            sessions.append(session)
            day += rng.choice((0, 1, 1, 2, 3, 7))
            if day >= days:
                break
    return batches


def ingest_game(storage, game_id, *, events=2500, seed=5, days=20, extras=True, players=45):
    """The SDK synthetic game, then the extra players."""
    for country, batch in generate_sdk(events, seed=seed, days=days, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)
    if extras:
        for country, batch in extra_batches(seed=seed + 2, players=players, days=days - 4):
            storage.ingest(game_id, Batch.model_validate(batch), country=country)
