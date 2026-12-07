"""The filter menus (`insights/facets`, insights.facets_with_builds) from ClickHouse.

The SQLite page groups every event (or the hourly activity rows standing for them) into each
player's combinations of the dimensions and counts each menu from that table. Here each menu is
one grouped query over the range's events: a value's distinct players and its events, unfiltered
(test data included, as the menus offer it), the 100 values with the most players. The newest
published build and the one before it are the versions real players are on (no test environment,
a known version), ordered by insights.version_key as today.
"""

from ...insights import SCOPED_DIMENSIONS, TEST_ENVIRONMENTS, is_release_version, version_key
from ..filters import Binder, Scope
from . import exact, rows

MENU_ROWS = 100


def facets(clickhouse, storage, game_id, start, end):
    """insights.facets: {dimension: [{value, players, events}]} of the range."""
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, start, end, environment=True)
    values = ", ".join(f"{scope.dimension(column)} AS {column}" for column in SCOPED_DIMENSIONS)
    # One pass: every (combination, player) with its events, then each menu from that.
    menus = " UNION ALL ".join(
        f"""SELECT {b.text(column)} AS dimension, value, players, events FROM (
                SELECT {column} AS value, uniqExact(player) AS players, sum(n) AS events
                FROM combos GROUP BY value
                ORDER BY players DESC, events DESC, value LIMIT {MENU_ROWS})"""
        for column in SCOPED_DIMENSIONS
    )
    found = rows(
        clickhouse,
        f"""WITH combos AS (
                SELECT {values}, nullIf(events.player, '') AS player, count() AS n
                FROM {scope.from_sql} WHERE {scope.where}
                GROUP BY {", ".join(SCOPED_DIMENSIONS)}, player)
            SELECT * FROM ({menus})
            ORDER BY dimension, players DESC, events DESC, value""",
        b.values,
    )
    result = {column: [] for column in SCOPED_DIMENSIONS}
    for row in found:
        result[row["dimension"]].append(
            {"value": row["value"], "players": row["players"], "events": row["events"]}
        )
    return result


def published_builds(clickhouse, storage, game_id, start, end):
    """insights.published_builds: the app versions real players are on, newest first."""
    storage.get_game(game_id)
    b = Binder()
    scope = Scope(b, game_id, start, end, environment=True)
    version = scope.dimension("app_version")
    published = [
        row["version"]
        for row in rows(
            exact(clickhouse),
            f"""SELECT DISTINCT {version} AS version FROM {scope.from_sql}
                WHERE {scope.where}
                  AND {scope.dimension("environment")} NOT IN {b.texts(TEST_ENVIRONMENTS)}
                  AND version != 'unknown'""",
            b.values,
        )
    ]
    return sorted(
        [value for value in published if is_release_version(value)] or published,
        key=version_key,
        reverse=True,
    )


def facets_with_builds(clickhouse, storage, game_id, start, end):
    """insights.facets_with_builds."""
    builds = published_builds(clickhouse, storage, game_id, start, end)
    return {
        **facets(clickhouse, storage, game_id, start, end),
        "latest_app_version": builds[0] if builds else None,
        "previous_app_version": builds[1] if len(builds) > 1 else None,
    }
