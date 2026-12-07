"""The Players page's group chips from ClickHouse: what each chip can pick from
(`insights/player-chip-options`, player_chips.options), how many of the range's players each saved
group holds (`insights/player-group-counts`, player_chips.counts) and the campaign, install day
and money of the listed players (player_chips.player_values, beside `insights/players`).

A chip is a segment condition (player_chips.conditions), so a group's members are the players
that ch/filters.segment_sql keeps: all counts are one grouped query over the range's players.
Cost, paid-back and churn chips name players found elsewhere (the cost service, Churn risk);
player_chips.resolve_costs turns them into player lists first, as on the SQLite path.
"""

from functools import partial

from ... import player_chips, segments
from ..filters import IDENTIFIED, Binder, Scope, segment_sql
from ..players import summary, summary_sql
from . import acquisition, churn, exact, rows


def options(clickhouse, storage, game_id):
    """player_chips.options: each chip's values with their distinct players."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)

    def values(event, key, tests=(), limit=50):
        b = Binder()
        where = [
            f"events.game_id = {b.game(game_id)}",
            f"events.name = {b.text(event)}",
            IDENTIFIED,
            f"mapContains(events.params, {b.text(key)})",
        ]
        for name, value in tests:
            where.append(f"mapContains(events.params, {b.text(name)})")
            where.append(f"events.params[{b.text(name)}] = {b.text(value)}")
        return rows(
            clickhouse,
            f"""SELECT events.params[{b.text(key)}] AS value,
                       uniqExact(events.player) AS players
                FROM events WHERE {" AND ".join(where)}
                GROUP BY value ORDER BY players DESC, value LIMIT {int(limit)}""",
            b.values,
        )

    b = Binder()
    pairs = rows(
        clickhouse,
        f"""SELECT campaign, media_source AS source, count() AS players
        FROM ({summary_sql(b, game_id)}) WHERE campaign IS NOT NULL GROUP BY campaign, source""",
        b.values,
    )
    return {
        **player_chips._option_lists(values),
        "campaign_sources": player_chips._campaign_sources(pairs),
    }


def counts(clickhouse, storage, game_id, start, end, filters, items):
    """player_chips.counts: the range's players, and how many of them each saved group holds."""
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, filters)
    columns = ["uniqExact(events.player) AS everyone"]
    for index, item in enumerate(items):
        found = resolved(clickhouse, storage, game_id, item["definition"]["chips"])
        tests = [segment_sql(b, game_id, condition) for condition in found] or ["1"]
        columns.append(f"uniqExactIf(events.player, {' AND '.join(tests)}) AS group_{index}")
    (row,) = rows(
        clickhouse,
        f"""SELECT {", ".join(columns)} FROM {scope.from_sql}
            WHERE {scope.where} AND {IDENTIFIED}""",
        b.values,
    )
    return {
        "all": row["everyone"],
        "counts": {item["id"]: row[f"group_{index}"] for index, item in enumerate(items)},
    }


def player_values(clickhouse, storage, game_id, players):
    """player_chips.player_values for the listed players (a page of them)."""
    if not players:
        return {}
    game = storage.get_game(game_id)
    found = {
        pid: {
            "source": row["media_source"],
            "campaign": row["campaign_max"],
            "cday": row["open_time"].date().isoformat() if row["open_time"] else None,
            "earned": row["ad_revenue"] + row["banner_revenue"],
        }
        for pid, row in summary(exact(clickhouse), game_id, list(players)).items()
    }
    return player_chips.values_answer(storage, game, found)


def resolved(clickhouse, storage, game_id, chips):
    """Resolve cost and churn chips using ClickHouse event reads and the cost records."""
    found = player_chips.conditions(chips)
    value = None
    result = []
    for item in found:
        if "churn" in item:
            b = Binder()
            scope = Scope(b, game_id, None, None, churn.churn_risk.EXCLUDED)
            last = clickhouse.read(
                f"SELECT maxOrNull({churn._day()}) FROM {scope.from_sql} WHERE {scope.where}",
                b.values,
            ).result_rows[0][0]
            b = Binder()
            wanted = churn.churn_risk.STATES if item["churn"] == "any" else (item["churn"],)
            ids = (
                []
                if last is None
                else [
                    row[0]
                    for row in clickhouse.read(
                        f"SELECT pid FROM ({churn._players(b, game_id, last)}) "
                        f"WHERE state IN {b.texts(wanted)}",
                        b.values,
                    ).result_rows
                ]
            )
            result.append({"players": ids})
        elif "cost" in item:
            if value is None:
                value = player_chips._cost_values(
                    storage, game_id, loader=partial(acquisition.load, exact(clickhouse))
                )
            low, high = segments.money(item["min"]), segments.money(item["max"])
            result.append(
                {
                    "players": [
                        pid
                        for pid, numbers in value.items()
                        if (low is None or numbers[item["cost"]] >= low)
                        and (high is None or numbers[item["cost"]] <= high)
                    ]
                }
            )
        else:
            result.append(item)
    return result


def apply_filters(clickhouse, storage, game_id, filters):
    filters = dict(filters)
    chips = filters.pop("player_group", [])
    if chips:
        filters["segments"] = [
            *filters.get("segments", []),
            *resolved(clickhouse, storage, game_id, chips),
        ]
    return filters
