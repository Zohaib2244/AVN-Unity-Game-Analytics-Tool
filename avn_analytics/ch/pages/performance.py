"""Where it breaks (`insights/performance`, segment_performance.report) from ClickHouse.

The range's app launches (APP_ANALYSIS Launch, with the previous run's exit reason) and ad events
(AD_ANALYSIS), each joined to its player's latest device snapshot (DEVICE_ANALYSIS) and session
device model (session_start), of all time, then counted per group of every dimension in one
pass. segment_performance.answer flags the groups that are clearly worse and words the page.
"""

from ... import segment_performance, stability
from ...ads import AD_EVENT, _absent
from ..filters import DIMENSIONS, IDENTIFIED, Binder, Scope, has, param, real
from . import exact, rows

KEY = "(events.client_time, events.event_id)"
GROUPS = {
    "country": "country",
    "device_tier": "ifNull(tier, 'unknown')",
    "ram_band": "ifNull(ram_band, 'unknown')",
    "os_version": "ifNull(os_version, 'unknown')",
    "device_model": "ifNull(model, 'unknown')",
}


def _text(b, key):
    """The parameter as sent, NULL when absent (json_extract's answer for text)."""
    return f"if({has(b, key)}, {param(b, key)}, NULL)"


def latest_devices(b, game_id, players):
    """SQL: (pid, tier, ram_band) from each of `players`' (a subquery) latest device snapshot, of
    all time and under no filter (stability._device_tables' launch_device). A tuple keeps NULL
    values (argMax skips a bare NULL)."""
    state = param(b, "STATE")
    return f"""
        SELECT events.player AS pid,
               argMax((CAST(lower({_text(b, "TIER")}) AS Nullable(String)),
                       {real(b, "RAM_MB")}), {KEY}) AS latest,
               latest.1 AS tier, {_ram_band("latest.2")} AS ram_band
        FROM events
        WHERE events.game_id = {b.game(game_id)}
              AND events.name = {b.text(stability.DEVICE_EVENT)}
              AND if({has(b, "STATE")}, {state}, 'Snapshot') = 'Snapshot'
              AND {IDENTIFIED} AND events.player IN {players}
        GROUP BY pid"""


def latest_models(b, game_id, players):
    """SQL: (pid, model, os_version) from each of `players`' latest session start with a device
    model, of all time and under no filter (stability._device_tables' launch_model)."""
    return f"""
        SELECT events.player AS pid,
               argMax((CAST({param(b, "device_model")} AS Nullable(String)),
                       {_text(b, "os_version")}), {KEY}) AS latest,
               latest.1 AS model, latest.2 AS os_version
        FROM events
        WHERE events.game_id = {b.game(game_id)}
              AND events.name = {b.text(stability.SESSION_EVENT)}
              AND {has(b, "device_model")} AND {IDENTIFIED} AND events.player IN {players}
        GROUP BY pid"""


def _ram_band(value):
    bands = ", ".join(f"{value} < {limit}, '{label}'" for limit, label in stability.RAM_BANDS)
    return f"multiIf(isNull({value}), NULL, {bands}, '8 GB+')"


def report(
    clickhouse, storage, game_id, start, end, filters, min_sample=segment_performance.MIN_SAMPLE
):
    min_sample = max(1, int(min_sample))
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    app, ad = b.text(stability.APP_EVENT), b.text(AD_EVENT)
    state = param(b, "STATE")
    launch = f"events.name = {app} AND {state} = 'Launch'"
    problems = b.texts(stability.PROBLEM_REASONS)
    # Only the range's launches and ads count toward the report. Device/model records
    # are lifetime facts and share the scan with those events.
    active = f"({scope.where} AND (({launch}) OR events.name = {ad}))"
    snapshot = (
        f"events.name = {b.text(stability.DEVICE_EVENT)}"
        f" AND if({has(b, 'STATE')}, {state}, 'Snapshot') = 'Snapshot' AND {IDENTIFIED}"
    )
    model_test = (
        f"events.name = {b.text(stability.SESSION_EVENT)} AND {has(b, 'device_model')}"
        f" AND {IDENTIFIED}"
    )
    groups = ", ".join(f"(event_kind, {b.text(name)}, {value})" for name, value in GROUPS.items())
    counted = rows(
        clickhouse,
        f"""SELECT kv.1 AS kind, kv.2 AS dimension, kv.3 AS value,
                   uniqExactIf(player, kind = 'everyone' OR player != '') AS players,
                   countIf(event_kind = 'exit' OR kind != 'everyone') AS events,
                   countIf(isNotNull(reason)) AS known, countIf(reason IN {problems}) AS problems,
                   countIf(kind != 'everyone' OR (event_kind = 'ad'
                           AND state IN ('Show', 'Failed'))) AS asked,
                   countIf(state = 'Failed') AS failed
            FROM (
                SELECT player, event.1 AS event_kind, event.2 AS country, event.3 AS reason,
                       event.4 AS state, device.1 AS tier, {_ram_band("device.2")} AS ram_band,
                       mobile.1 AS model, mobile.2 AS os_version,
                       arrayConcat([('everyone', '', '')],
                           if(event_kind = 'exit' OR state IN ('Show', 'Failed'),
                              [{groups}], [])) AS pairs
                FROM (
                    SELECT events.player AS player,
                           groupArrayIf((if({launch}, 'exit', 'ad'),
                               {DIMENSIONS["country"]},
                               if({launch}, nullIf({param(b, "PREV_EXIT_REASON")}, ''), NULL),
                               {state}), {active}) AS activity,
                           argMaxIf((CAST(lower({_text(b, "TIER")}) AS Nullable(String)),
                                     {real(b, "RAM_MB")}), {KEY}, {snapshot}) AS device,
                           argMaxIf((CAST({param(b, "device_model")} AS Nullable(String)),
                                     {_text(b, "os_version")}), {KEY}, {model_test}) AS mobile
                    FROM {scope.from_sql}
                    WHERE events.game_id = {b.game(game_id)}
                      AND ({active} OR ({snapshot}) OR ({model_test}))
                    GROUP BY player
                ) ARRAY JOIN activity AS event
            ) ARRAY JOIN pairs AS kv
            GROUP BY kind, dimension, value""",
        b.values,
    )
    exits = {name: {} for name in GROUPS}
    shows = {name: {} for name in GROUPS}
    everyone = None
    for row in counted:
        if row["kind"] == "everyone":
            everyone = {
                "players": row["players"],
                "launches": row["events"],
                "exit_total": row["known"],
                "exit_bad": row["problems"],
                "ad_total": row["asked"],
                "ad_bad": row["failed"],
            }
        elif row["kind"] == "exit":
            exits[row["dimension"]][row["value"]] = {
                "players": row["players"],
                "launches": row["events"],
                "known": row["known"],
                "problems": row["problems"],
            }
        else:
            shows[row["dimension"]][row["value"]] = {
                "players": row["players"],
                "asked": row["asked"],
                "failed": row["failed"],
            }
    if everyone is None or (not everyone["launches"] and not everyone["ad_total"]):
        return _absent(
            "app launches or ad events",
            "APP_ANALYSIS Launch (with PREV_EXIT_REASON) or AD_ANALYSIS",
        )
    groups = {name: segment_performance.group_rows(exits[name], shows[name]) for name in GROUPS}
    return segment_performance.answer(everyone, groups, min_sample)
