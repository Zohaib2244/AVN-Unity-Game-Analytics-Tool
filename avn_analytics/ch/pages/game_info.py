"""All-time ClickHouse reads for the Game info page and its tools."""

from ..filters import Binder
from . import exact, rows, time_text

TEST_ENVIRONMENTS = ("editor", "development")
BUILD_EVENT_LIMIT = 30
EVENT_LIMIT = 200
PARAM_LIMIT = 30
SAMPLE_LIMIT = 8


def production_events(b, game_id):
    """Use the same test-data exclusions for builds and the About catalog."""
    return f"""events.game_id = {b.game(game_id)}
        AND lower(coalesce(events.environment, '')) NOT IN {b.texts(TEST_ENVIRONMENTS)}
        AND lower(events.platform) NOT LIKE '%editor%'"""


def builds_seen(clickhouse, game_id):
    """Every version and build the game's players have run, by when it was first received."""
    b = Binder()
    found = rows(
        exact(clickhouse),
        f"""SELECT events.app_version AS app_version, events.build AS build,
                   uniqExactIf(events.player, events.player != '') AS players,
                   min(events.server_time) AS first_seen, max(events.server_time) AS last_seen
            FROM events
            WHERE {production_events(b, game_id)} AND events.app_version != ''
            GROUP BY app_version, build""",
        b.values,
    )
    for row in found:
        row["first_seen"] = time_text(row["first_seen"])
        row["last_seen"] = time_text(row["last_seen"])
    return found


def build_event_changes(clickhouse, game_id, builds):
    """Find each name's earliest and latest rounds among the observed Timeline builds."""
    if len(builds) < 2:
        return
    b = Binder()
    where = production_events(b, game_id)
    identities = b(
        [(entry["app_version"], entry["build"]) for entry in builds],
        "Array(Tuple(String, String))",
    )
    # A name seen by ceil(previous_players / 20) players meets the 5% threshold.
    thresholds = b(
        [
            (previous["players"] + 19) // 20 if current["players"] >= 20 else 0
            for previous, current in zip(builds[:-1], builds[1:], strict=True)
        ]
        + [0],
        "Array(UInt64)",
    )
    found = rows(
        exact(clickhouse),
        f"""WITH appearances AS (
                SELECT events.name AS name, tuple(events.app_version, events.build) AS identity,
                       uniqExactIf(events.player, events.player != '') AS players
                FROM events WHERE {where}
                  AND (events.app_version, events.build) IN {identities}
                GROUP BY name, identity
            ), edges AS (
                SELECT name, min(rank) AS first_rank, max(rank) AS last_rank,
                       argMax(players, rank) AS last_players
                FROM (
                    SELECT name, indexOf({identities}, identity) AS rank, players FROM appearances
                )
                GROUP BY name
            ), changes AS (
                SELECT name, arrayJoin([
                    (if(first_rank > 1, first_rank, 0), 'added'),
                    (if({thresholds}[last_rank] > 0 AND last_players >= {thresholds}[last_rank],
                        last_rank + 1, 0), 'stopped')
                ]) AS change
                FROM edges
            )
            SELECT change.1 AS rank,
                   groupArraySortedIf({BUILD_EVENT_LIMIT})(name, change.2 = 'added') AS added,
                   groupArraySortedIf({BUILD_EVENT_LIMIT})(name, change.2 = 'stopped') AS stopped
            FROM changes WHERE change.1 > 0 GROUP BY rank""",
        b.values,
    )
    for row in found:
        entry = builds[row["rank"] - 1]
        if row["added"]:
            entry["events_added"] = row["added"]
        if row["stopped"]:
            entry["events_stopped"] = row["stopped"]


def newest_build(clickhouse, game_id):
    b = Binder()
    found = rows(
        exact(clickhouse),
        f"""SELECT events.app_version AS app_version, nullIf(events.build, '') AS build,
                   min(events.server_time) AS first_seen, count() OVER () AS builds
            FROM events WHERE {production_events(b, game_id)} AND events.app_version != ''
            GROUP BY events.app_version, events.build
            ORDER BY first_seen DESC, app_version DESC, build DESC LIMIT 1""",
        b.values,
    )
    if not found:
        return 0, None
    current = found[0]
    count = current.pop("builds")
    current["first_seen"] = time_text(current["first_seen"])
    return count, current


def catalog(clickhouse, game_id, definitions, current, event_limit):
    """Count the entire catalog and return its highest-traffic names plus dictionary-only names."""
    b = Binder()
    where = production_events(b, game_id)
    in_current = "false"
    if current:
        identity = b((current["app_version"], current["build"] or ""), "Tuple(String, String)")
        in_current = f"countIf((events.app_version, events.build) = {identity}) > 0"
    documented_names = b.texts(definitions)
    found = rows(
        exact(clickhouse),
        f"""SELECT *, count() OVER () AS observed_names,
                   countIf(name IN {documented_names}) OVER () AS dictionary_names,
                   min(first_seen) OVER () AS first_event_at,
                   max(last_seen) OVER () AS last_event_at
            FROM (
                SELECT events.name AS name, count() AS count, min(events.server_time) AS first_seen,
                       max(events.server_time) AS last_seen, {in_current} AS in_current,
                       nullIf(argMinIf(events.app_version, (events.server_time, events.event_id),
                                      events.app_version != ''), '') AS first_version,
                       nullIf(argMaxIf(events.app_version, (events.server_time, events.event_id),
                                      events.app_version != ''), '') AS last_version
                FROM events WHERE {where} GROUP BY name
            )
            ORDER BY count DESC, name LIMIT {b.integer(event_limit)}""",
        b.values,
    )
    totals = found[0] if found else {}
    first, last = (time_text(totals.get(key)) for key in ("first_event_at", "last_event_at"))
    total = totals.get("observed_names", 0) + len(definitions) - totals.get("dictionary_names", 0)
    names = [row["name"] for row in found]
    players = _players(clickhouse, game_id, names) if names else {}
    samples = _samples(clickhouse, game_id, names) if names else {}
    by_name = {row["name"]: row for row in found}
    if len(names) < event_limit:
        names += sorted(definitions.keys() - by_name.keys())[: event_limit - len(names)]
    events = []
    for name in names:
        definition = definitions.get(name, {})
        sent = by_name.get(name, {})
        param_defs = definition.get("params", {})
        param_samples = samples.get(name, {})
        description = definition.get("description", "")
        events.append(
            {
                "name": name,
                "description": description,
                "documented": bool(description.strip()),
                "hidden": definition.get("hidden", False),
                "count": sent.get("count", 0),
                "players": players.get(name, 0),
                "first_seen": time_text(sent.get("first_seen")),
                "last_seen": time_text(sent.get("last_seen")),
                "first_version": sent.get("first_version"),
                "last_version": sent.get("last_version"),
                "in_current": bool(sent.get("in_current")),
                "params": [
                    {
                        "key": key,
                        "description": param_defs.get(key, ""),
                        "values": param_samples.get(key, []),
                    }
                    for key in sorted(param_defs.keys() | param_samples.keys())[:PARAM_LIMIT]
                ],
            }
        )
    return first, last, events, total - len(events)


def _players(clickhouse, game_id, names):
    b = Binder()
    return dict(
        exact(clickhouse)
        .read(
            f"""SELECT events.name, uniqExactIf(events.player, events.player != '')
                FROM events WHERE {production_events(b, game_id)}
                  AND events.name IN {b.texts(names)}
                GROUP BY events.name""",
            b.values,
        )
        .result_rows
    )


def _samples(clickhouse, game_id, names):
    b = Binder()
    found = rows(
        exact(clickhouse),
        f"""SELECT name, key, arraySort(groupUniqArray({SAMPLE_LIMIT})(kv.2)) AS samples
            FROM (
                SELECT events.name AS name, events.params AS params
                FROM events WHERE {production_events(b, game_id)}
                  AND events.name IN {b.texts(names)} AND notEmpty(events.params)
            )
            ARRAY JOIN arrayZip(mapKeys(params), mapValues(params)) AS kv
            GROUP BY name, kv.1 AS key ORDER BY name, key LIMIT {PARAM_LIMIT} BY name""",
        b.values,
    )
    by_name = {}
    for row in found:
        by_name.setdefault(row["name"], {})[row["key"]] = row["samples"]
    return by_name
