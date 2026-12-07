"""Previous exits and device groups counted in ClickHouse."""

from ... import stability as old
from ...ads import _absent, _choice
from ...systems import _limit
from ..filters import Binder, Scope, has, param, real
from . import exact, rows
from .performance import latest_devices, latest_models


def stability(clickhouse, storage, game_id, start, end, filters, group_by=None, limit=15):
    group_by = _choice(group_by, old.GROUPS, "none", "group_by")
    limit = _limit(limit)
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)

    def text(key):
        return f"if({has(b, key)}, {param(b, key)}, NULL)"

    dimensions = ", ".join(
        scope.dimension(k) + " AS " + k for k in ("app_version", "country", "platform")
    )
    launches = f"""SELECT events.player AS player, nullIf({text("PREV_EXIT_REASON")}, '') AS reason,
                          {text("PREV_EXIT")} AS exit_kind, {text("PREV_EXIT_AD")} AS exit_ad,
                          {dimensions}
                   FROM {scope.from_sql} WHERE {scope.where}
                     AND events.name = 'APP_ANALYSIS' AND {param(b, "STATE")} = 'Launch' """
    problem = f"reason IN {b.texts(old.PROBLEM_REASONS)}"
    counts = f"""count() AS launches, countIf(isNotNull(reason)) AS known,
                 countIf({problem}) AS problems,
                 countIf({problem} AND exit_ad IS NOT NULL AND exit_ad NOT IN ('None','')) AS
                problems_on_ad"""
    total = rows(clickhouse, f"SELECT {counts} FROM ({launches})", b.values)[0]
    if not total["launches"]:
        return _absent("app launches", "APP_ANALYSIS Launch events")
    reasons = [
        (r["reason"], r["n"])
        for r in rows(
            clickhouse,
            f"SELECT reason, count() AS n FROM ({launches}) "
            "WHERE reason IS NOT NULL GROUP BY reason",
            b.values,
        )
    ]
    exits = {
        r["exit_kind"]: r["n"]
        for r in rows(
            clickhouse,
            f"""SELECT exit_kind, count() AS n FROM ({launches}) WHERE exit_kind IS NOT NULL
                GROUP BY exit_kind ORDER BY n DESC, exit_kind""",
            b.values,
        )
    }
    killed = rows(
        clickhouse,
        f"""SELECT countIf({param(b, "STATE")} = 'Left') AS left_events,
                    countIf({param(b, "STATE")} = 'Left' AND {param(b, "REASON")} = 'Killed')
                AS killed,
                    countIf({param(b, "STATE")} = 'Left' AND {param(b, "REASON")} = 'Killed'
                            AND {real(b, "RECOVERED")} = 1) AS recovered
                 FROM {scope.from_sql} WHERE {scope.where} AND events.name = 'LEVEL_ANALYSIS' """,
        b.values,
    )[0]
    groups = []
    if group_by != "none":
        joins = ""
        if group_by in ("app_version", "country", "platform"):
            group = group_by
        else:
            players = f"(SELECT player FROM ({launches}) WHERE player != '')"
            devices = latest_devices(b, game_id, players)
            models = latest_models(b, game_id, players)
            joins = (
                f"LEFT JOIN ({devices}) d ON d.pid = l.player "
                f"LEFT JOIN ({models}) m ON m.pid = l.player"
            )
            group = {
                "device_tier": "ifNull(lowerUTF8(d.tier), 'unknown')",
                "ram_band": "ifNull(d.ram_band, 'unknown')",
                "device_model": "ifNull(m.model, 'unknown')",
            }[group_by]
        grouped = f"SELECT l.*, {group} AS grp FROM ({launches}) l {joins}"
        found = rows(
            clickhouse,
            f"""SELECT grp, {counts} FROM ({grouped})
                        GROUP BY grp ORDER BY launches DESC, grp LIMIT {limit}""",
            b.values,
        )
        per = {}
        for r in rows(
            clickhouse,
            f"""SELECT grp, reason, count() AS n FROM ({grouped})
                         WHERE reason IS NOT NULL GROUP BY grp, reason""",
            b.values,
        ):
            per.setdefault(r["grp"], []).append((r["reason"], r["n"]))
        groups = [
            {
                "value": r["grp"],
                **old._row(r, old._reasons(per.get(r["grp"], []), r["known"], old.TOP_REASONS)),
            }
            for r in found
        ]
    return old.stability_answer(total, reasons, exits, old.killed_answer(killed), group_by, groups)
