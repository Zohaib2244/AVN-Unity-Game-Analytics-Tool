"""The filter menus (`insights/facets`, insights.facets_with_builds) from ClickHouse.

The SQLite page groups every event (or the hourly activity rows standing for them) into each
player's combinations of the dimensions and counts each menu from that table. The menus are
counted from the same grouped scan: a value's distinct players and its events, unfiltered
(test data included, as the menus offer it), the 100 values with the most players. The newest
published build and the one before it are the versions real players are on (no test environment,
a known version), ordered by insights.version_key as today.
"""

from ...insights import SCOPED_DIMENSIONS, TEST_ENVIRONMENTS, is_release_version, version_key
from ..filters import Binder, Scope
from . import exact, rows

MENU_ROWS = 100


def _facets(clickhouse, storage, game_id, start, end, with_builds):
    storage.get_game(game_id)
    b = Binder()
    scope = Scope(b, game_id, start, end, environment=True)
    dimensions = ", ".join(SCOPED_DIMENSIONS)
    values = ", ".join(f"{scope.dimension(column)} AS {column}" for column in SCOPED_DIMENSIONS)
    menus = ", ".join(f"({b.text(column)}, {column})" for column in SCOPED_DIMENSIONS)
    pairs = f"[{menus}]"
    if with_builds:
        tests = b.texts(TEST_ENVIRONMENTS)
        pairs = (
            f"arrayConcat({pairs}, if(environment NOT IN {tests} AND app_version != 'unknown',"
            " [('published', app_version)], []))"
        )
    found = rows(
        exact(clickhouse),
        f"""SELECT item.1 AS dimension, item.2 AS value, uniqExact(player) AS players,
                   sum(n) AS events
            FROM (
                SELECT {values}, nullIf(events.player, '') AS player, count() AS n
                FROM {scope.from_sql} WHERE {scope.where}
                GROUP BY {dimensions}, player
            )
            ARRAY JOIN {pairs} AS item
            GROUP BY dimension, value
            QUALIFY dimension = 'published' OR
                    row_number() OVER (PARTITION BY dimension ORDER BY players DESC,
                                       events DESC, value) <= {MENU_ROWS}
            ORDER BY dimension, players DESC, events DESC, value""",
        b.values,
    )
    result = {column: [] for column in SCOPED_DIMENSIONS}
    published = []
    for row in found:
        if row["dimension"] == "published":
            published.append(row["value"])
        else:
            result[row["dimension"]].append(
                {"value": row["value"], "players": row["players"], "events": row["events"]}
            )
    return result, _release_order(published)


def _release_order(published):
    return sorted(
        [value for value in published if is_release_version(value)] or published,
        key=version_key,
        reverse=True,
    )


def facets(clickhouse, storage, game_id, start, end):
    """insights.facets: {dimension: [{value, players, events}]} of the range."""
    menus, _ = _facets(clickhouse, storage, game_id, start, end, False)
    return menus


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
    return _release_order(published)


def facets_with_builds(clickhouse, storage, game_id, start, end):
    """insights.facets_with_builds."""
    menus, builds = _facets(clickhouse, storage, game_id, start, end, True)
    return {
        **menus,
        "latest_app_version": builds[0] if builds else None,
        "previous_app_version": builds[1] if len(builds) > 1 else None,
    }
