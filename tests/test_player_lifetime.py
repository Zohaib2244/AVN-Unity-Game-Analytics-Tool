"""The kept player rows (player_lifetime.py) are what the facts say, at every cursor state."""

import json
from collections import defaultdict

import pytest
from parity import make_storage
from player_data import extra_batches, ingest_game
from summary_parity import assert_summary_parity

from avn_analytics import cleanup
from avn_analytics import player_lifetime as pl
from avn_analytics.models import Batch, GameCreate


def _game(storage, name="lifetime"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _p(params, key):
    return params.get(key)


def _text(value):
    return None if value is None else str(value)


def _number(value):
    """CAST(value AS REAL) as SQLite does for what JSON gave: numbers and numeric text."""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            return 0.0
    return 0.0


def oracle(connection):
    """The three tables worked out from every fact in Python, normalised for comparison."""
    summary, days, values = {}, defaultdict(lambda: defaultdict(float)), set()
    rows = connection.execute(
        "SELECT id, name, client_us, server_us, player, app_version, build, country, platform,"
        " environment, session_id, params FROM analytics_facts ORDER BY id"
    ).fetchall()
    for row in rows:
        params = json.loads(row["params"] or "{}") if row["params"] else {}
        name, us, player = row["name"], row["client_us"], row["player"]
        state = _text(params.get("STATE"))
        revenue = _number(params.get("REVENUE")) if params.get("REVENUE") is not None else 0.0
        banner = (
            _number(params.get("BANNER_REVENUE"))
            if params.get("BANNER_REVENUE") is not None
            else 0.0
        )
        is_revenue = name == "AD_ANALYSIS" and state == "Revenue"
        is_purchase = name == "IAP_ANALYSIS" and state == "Purchased"
        day = us // pl.D
        key = (
            player,
            day,
            row["app_version"],
            row["build"],
            row["country"],
            row["platform"],
            row["environment"],
            row["session_id"] if row["environment"] is None else None,
        )
        d = days[key]
        d["any_first"] = min(d["any_first"], us) if d["any_first"] else us
        d["events"] += 1
        if name == "session_start":
            d["starts"] += 1
            d["hours"] = int(d["hours"]) | (1 << ((us % pl.D) // pl.H))
            d["first"] = min(d["first"], us) if d["first"] else us
            d["last"] = max(d["last"], us)
        d["ad_revenue"] += revenue if is_revenue else 0.0
        d["banner_revenue"] += banner if name == "LEVEL_ANALYSIS" else 0.0
        d["purchases"] += 1 if is_purchase else 0
        d["ad_shows"] += 1 if name == "AD_ANALYSIS" and state == "Show" else 0
        if player is None:
            continue
        s = summary.setdefault(
            player,
            {
                "first_us": us,
                "last_us": us,
                "first_server_us": row["server_us"],
                "last_server_us": row["server_us"],
                "events": 0,
                "opens": 0,
                "installs": 0,
                "ad_revenue": 0.0,
                "banner_revenue": 0.0,
                "earned": None,
                "started_level": None,
                "completed_level": None,
                "purchases": 0,
                "purchase_us": None,
                "iap_clicked": 0,
                "ad_shows": 0,
                "campaign_max": None,
                "_open": None,
                "_install": None,
            },
        )
        s["first_us"] = min(s["first_us"], us)
        s["last_us"] = max(s["last_us"], us)
        s["first_server_us"] = min(s["first_server_us"], row["server_us"])
        s["last_server_us"] = max(s["last_server_us"], row["server_us"])
        s["events"] += 1
        s["ad_revenue"] += revenue if is_revenue else 0.0
        s["banner_revenue"] += banner if name == "LEVEL_ANALYSIS" else 0.0
        if name in ("AD_ANALYSIS", "LEVEL_ANALYSIS"):
            s["earned"] = (s["earned"] or 0.0) + revenue + banner
        if name == "LEVEL_ANALYSIS" and state == "Started":
            level = _number(params.get("LEVEL_NUMBER")) if "LEVEL_NUMBER" in params else None
            if level is not None:
                s["started_level"] = max(s["started_level"] or level, level)
        if name == "LEVEL_ANALYSIS" and state == "Completed" and "LEVEL_NUMBER" in params:
            level = int(_number(params["LEVEL_NUMBER"]))
            s["completed_level"] = max(
                s["completed_level"] if s["completed_level"] is not None else level, level
            )
        if is_purchase:
            s["purchases"] += 1
            s["purchase_us"] = us if s["purchase_us"] is None else min(s["purchase_us"], us)
        if name == "IAP_ANALYSIS" and state == "Clicked":
            s["iap_clicked"] = 1
        s["ad_shows"] += 1 if name == "AD_ANALYSIS" and state == "Show" else 0
        if name == "first_open":
            s["opens"] += 1
            candidate = (
                us,
                row["id"],
                row["app_version"],
                row["build"],
                row["country"],
                row["platform"],
                row["environment"],
                row["session_id"] if row["environment"] is None else None,
            )
            if s["_open"] is None or candidate[:2] < s["_open"][:2]:
                s["_open"] = candidate
        if name == "ATTRIBUTION_ANALYSIS" and state == "Install":
            s["installs"] += 1
            campaign = (
                params.get("CAMPAIGN")
                if params.get("CAMPAIGN") is not None
                else params.get("MEDIA_SOURCE")
            )
            if campaign is not None:
                s["campaign_max"] = (
                    campaign if s["campaign_max"] is None else max(s["campaign_max"], campaign)
                )
            candidate = (
                us,
                row["id"],
                *(
                    params.get(k)
                    for k in (
                        "MEDIA_SOURCE",
                        "CAMPAIGN",
                        "CHANNEL",
                        "AD",
                        "SITE_ID",
                        "AF_STATUS",
                        "CLICK_TIME",
                    )
                ),
            )
            if s["_install"] is None or candidate[:2] < s["_install"][:2]:
                s["_install"] = candidate
        if name == "ATTRIBUTION_ANALYSIS":
            for key in pl.ATTRIBUTION_PARAMS:
                if params.get(key) is not None:
                    values.add((player, name, state or "", key, str(params[key])))
        if name == "AD_ANALYSIS" and state in pl.AD_STATES:
            for key in pl.AD_PARAMS:
                if params.get(key) is not None:
                    values.add((player, name, state, key, str(params[key])))
    return summary, days, values


def _normal(number):
    return None if number is None else round(float(number), 9)


def kept(connection):
    """The same rows, read through the view (kept rows plus the live tail)."""
    with pl.reading(connection) as view:
        if view is None:
            return None
        summary = {
            row["player"]: dict(row) for row in connection.execute(f"SELECT * FROM {view.summary}")
        }
        days = [dict(row) for row in connection.execute(f"SELECT * FROM {view.days}")]
        values = {
            tuple(row)
            for row in connection.execute(
                f"SELECT player, src, state, param, value FROM {view.values}"
            )
        }
    return summary, days, values


def _shape(summary, days, values):
    """Comparable forms: floats rounded, day rows added up by their key."""
    out = {}
    for player, row in summary.items():
        row = dict(row)
        if "open_us" in row:  # a kept row
            open_ = (
                (
                    row["open_us"],
                    row["open_id"],
                    row["open_version"],
                    row["open_build"],
                    row["open_country"],
                    row["open_platform"],
                    row["open_environment"],
                    row["open_session"],
                )
                if row["open_us"] is not None
                else None
            )
            install = (
                (
                    row["install_us"],
                    row["install_id"],
                    row["media_source"],
                    row["campaign"],
                    row["channel"],
                    row["creative"],
                    row["site"],
                    row["status"],
                    row["click"],
                )
                if row["install_us"] is not None
                else None
            )
        else:
            open_, install = row["_open"], row["_install"]
            install = (install[0], install[1], *install[2:]) if install else None
        out[player] = {
            **{
                k: row[k]
                for k in (
                    "first_us",
                    "last_us",
                    "first_server_us",
                    "last_server_us",
                    "events",
                    "opens",
                    "installs",
                    "purchases",
                    "purchase_us",
                    "iap_clicked",
                    "ad_shows",
                    "completed_level",
                    "campaign_max",
                )
            },
            **{
                k: _normal(row[k])
                for k in ("ad_revenue", "banner_revenue", "earned", "started_level")
            },
            "open": open_,
            "install": install,
        }
    return out


def _day_shape(days):
    merged = defaultdict(lambda: defaultdict(float))
    for row in days:
        if isinstance(row, dict):
            key = (
                row["player"],
                row["day"],
                row["app_version"],
                row["build"],
                row["country"],
                row["platform"],
                row["environment"],
                row["session_id"],
            )
            d = merged[key]
            d["any_first"] = (
                min(d["any_first"], row["first_us"]) if d["any_first"] else row["first_us"]
            )
            d["events"] += row["events"]
            d["starts"] += row["starts"]
            d["ad_revenue"] += row["ad_revenue"]
            d["banner_revenue"] += row["banner_revenue"]
            d["purchases"] += row["purchases"]
            d["ad_shows"] += row["ad_shows"]
            if row["start_first_us"] is not None:
                d["first"] = (
                    min(d["first"], row["start_first_us"]) if d["first"] else row["start_first_us"]
                )
                d["last"] = max(d["last"], row["start_last_us"])
            d["hours_set"] = d.get("hours_set") or set()
            d["hours_set"] |= {h for h in range(24) if row["start_hours"] >> h & 1}
    out = {}
    for key, d in merged.items():
        out[key] = (
            int(d["any_first"]),
            int(d["events"]),
            int(d["starts"]),
            round(d["ad_revenue"], 9),
            round(d["banner_revenue"], 9),
            int(d["purchases"]),
            int(d["ad_shows"]),
            d.get("first") or None,
            d.get("last") or None,
            tuple(sorted(d["hours_set"])),
        )
    return out


def _oracle_days(days):
    out = {}
    for key, d in days.items():
        hours = tuple(sorted({h for h in range(24) if int(d["hours"]) >> h & 1}))
        out[key] = (
            int(d["any_first"]),
            int(d["events"]),
            int(d["starts"]),
            round(d["ad_revenue"], 9),
            round(d["banner_revenue"], 9),
            int(d["purchases"]),
            int(d["ad_shows"]),
            d.get("first") or None,
            d.get("last") or None,
            hours,
        )
    return out


def _answer_kept(storage, game_id, fallbacks=None):
    with storage.connect(storage.game_path(game_id)) as connection:
        found = kept(connection)
    if found is None:  # what a reader does: it reads the facts instead
        fallbacks.append(1)
        return _answer_live(storage, game_id)
    summary, days, values = found
    return _shape(summary, {}, values), _day_shape(days), values


def _answer_live(storage, game_id):
    with storage.connect(storage.game_path(game_id)) as connection:
        summary, days, values = oracle(connection)
    return _shape(summary, {}, values), _oracle_days(days), values


@pytest.fixture
def game(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = _game(storage)
    ingest_game(storage, game_id, events=1500, seed=5, days=20)
    return storage, game_id


def test_rows_match_the_facts_at_every_cursor_state(game):
    storage, game_id = game

    def ingest_more():
        for country, batch in extra_batches(seed=31, players=12, days=14):
            storage.ingest(game_id, Batch.model_validate(batch), country=country)

    def delete_facts():
        with storage.connect(storage.game_path(game_id)) as connection:
            version = connection.execute(
                "SELECT app_version FROM analytics_facts WHERE app_version IS NOT NULL LIMIT 1"
            ).fetchone()[0]
        cleanup.delete(storage, game_id, [version])

    fallbacks = []
    assert_summary_parity(
        storage,
        game_id,
        pl.SUMMARY,
        kept_answer=lambda: _answer_kept(storage, game_id, fallbacks),
        live_answer=lambda: _answer_live(storage, game_id),
        ingest_more=ingest_more,
        delete_facts=delete_facts,
        partial_rows=401,
        chunk_rows=97,
    )
    assert len(fallbacks) == 1  # only the stale state reads the facts; every other state is exact


def test_the_fixture_has_the_edge_cases(game):
    storage, game_id = game
    summary, days, values = _answer_live(storage, game_id)
    assert any(row["opens"] > 1 for row in summary.values())
    assert any(row["installs"] > 1 for row in summary.values())
    assert any(row["purchases"] for row in summary.values())
    assert any(row["banner_revenue"] for row in summary.values())
    assert any(key[6] is None for key in days)  # a fact that declares no environment
    assert any(row["opens"] == 0 for row in summary.values())
