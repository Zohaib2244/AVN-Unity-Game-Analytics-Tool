"""All-time totals per event name and per parameter, kept up to date beside the analytics facts.

Several pages describe a game's whole history, not a date range: which events it has ever sent,
how often, by how many players, first and last seen, and which parameters each event carries with
which types and example values (Events, Event setup, Discovery, the dictionary import). Counting
those from the facts reads, and parses the parameters of, every event the game ever sent, on every
page load, so those pages slowed down as a game's history grew whatever dates were picked.

This module keeps the totals in small derived tables and adds only the facts that arrived since
(facts `id` order), in short transactions of a few thousand rows. A read is the stored totals plus a
live count of any facts newer than them, so answers are always exact and never wait for the
worker. Like the facts, these tables are derived only:

- event_name_stats: per event name and app version: events, first/last client and server time.
- event_param_stats: per event name, app version, parameter key and JSON type: events, the
  smallest and largest value.
- event_name_players: each (event name, player) pair seen, so distinct players per name are
  exact without reading every event.

A fact that is deleted or changed (deleting app versions, a verification repair) or a facts
rebuild invalidates the totals; they are then built again from the facts, a chunk at a time.
Nothing here reads or changes raw events. They are used only when the facts are ready
(insights.read_source); otherwise pages read the raw events as before.
"""

from . import summaries

VERSION = 1
CATCH_UP_ROWS = summaries.CATCH_UP_ROWS
WORKER_ROWS = summaries.WORKER_ROWS

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_name_stats (
    name TEXT NOT NULL,
    version_slot TEXT NOT NULL,
    app_version,
    events INTEGER NOT NULL,
    first_client TEXT,
    last_client TEXT,
    first_server TEXT,
    last_server TEXT,
    PRIMARY KEY (name, version_slot)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event_param_stats (
    name TEXT NOT NULL,
    version_slot TEXT NOT NULL,
    key TEXT NOT NULL,
    type TEXT NOT NULL,
    app_version,
    events INTEGER NOT NULL,
    low,
    high,
    PRIMARY KEY (name, version_slot, key, type)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event_name_players (
    name TEXT NOT NULL,
    player NOT NULL,
    PRIMARY KEY (name, player)
) WITHOUT ROWID;
"""
# quote() tells a missing version, a text version and a numeric one apart, as the facts do.
SLOT = "quote(app_version)"


def _add(connection, low_id, high_id):
    """Add facts low_id < id <= high_id to the stored totals (inside the caller's transaction)."""
    args = (low_id, high_id)
    connection.execute(
        f"""INSERT INTO event_name_stats (name, version_slot, app_version, events, first_client,
                                          last_client, first_server, last_server)
            SELECT name, {SLOT}, app_version, count(*), min(client_ts), max(client_ts),
                   min(server_ts), max(server_ts)
            FROM analytics_facts WHERE id > ? AND id <= ? GROUP BY name, {SLOT}
            ON CONFLICT(name, version_slot) DO UPDATE SET
                events = events + excluded.events,
                first_client = min(first_client, excluded.first_client),
                last_client = max(last_client, excluded.last_client),
                first_server = min(first_server, excluded.first_server),
                last_server = max(last_server, excluded.last_server)""",
        args,
    )
    connection.execute(
        f"""INSERT INTO event_param_stats (name, version_slot, key, type, app_version, events,
                                           low, high)
            SELECT name, {SLOT}, p.key, p.type, app_version, count(*), min(p.value), max(p.value)
            FROM analytics_facts, json_each(analytics_facts.params) AS p
            WHERE analytics_facts.id > ? AND analytics_facts.id <= ?
            GROUP BY name, {SLOT}, p.key, p.type
            ON CONFLICT(name, version_slot, key, type) DO UPDATE SET
                events = events + excluded.events,
                low = CASE WHEN low IS NULL THEN excluded.low WHEN excluded.low IS NULL THEN low
                           ELSE min(low, excluded.low) END,
                high = CASE WHEN high IS NULL THEN excluded.high
                            WHEN excluded.high IS NULL THEN high
                            ELSE max(high, excluded.high) END""",
        args,
    )
    connection.execute(
        """INSERT OR IGNORE INTO event_name_players (name, player)
           SELECT DISTINCT name, player FROM analytics_facts
           WHERE id > ? AND id <= ? AND player IS NOT NULL""",
        args,
    )


SUMMARY = summaries.Summary(
    name="event_stats",
    version=VERSION,
    tables=("event_name_players", "event_param_stats", "event_name_stats"),
    ddl=SCHEMA,
    add=_add,
    setting="event_stats_rollup",
    job="event totals",
)
enabled = SUMMARY.enabled
install = SUMMARY.install
refresh = SUMMARY.refresh
current = SUMMARY.current
refreshed = SUMMARY.refreshed
behind = SUMMARY.behind


def catch_up(connection, max_rows=None, *, stop=None):
    return SUMMARY.catch_up(
        connection,
        max_rows=WORKER_ROWS if max_rows is None else max_rows,
        threshold=CATCH_UP_ROWS,
        stop=stop,
    )


def name_totals(connection, app_version=""):
    """name -> {events, first_seen, last_seen (client time), first_server, last_server} for all
    time (or one app version), exact: stored totals plus the newer facts. None if unavailable."""
    with SUMMARY.read(connection) as through:
        if through is None:
            return None
        totals = {}
        scope = "(? = '' OR app_version = ?)"
        for row in connection.execute(
            f"""SELECT name, sum(events), min(first_client), max(last_client), min(first_server),
                       max(last_server)
                FROM (SELECT name, app_version, events, first_client, last_client, first_server,
                             last_server FROM event_name_stats
                      UNION ALL
                      SELECT name, app_version, count(*), min(client_ts), max(client_ts),
                             min(server_ts), max(server_ts)
                      FROM analytics_facts WHERE id > ? GROUP BY name, {SLOT})
                WHERE {scope} GROUP BY name""",
            (through, app_version, app_version),
        ):
            totals[row[0]] = {
                "events": row[1],
                "first_seen": row[2],
                "last_seen": row[3],
                "first_server": row[4],
                "last_server": row[5],
            }
        return totals


def total_events(connection):
    """All event names and versions in one count, or None if the cursor is unusable."""
    with SUMMARY.read(connection) as through:
        if not through:
            return None
        return connection.execute(
            """SELECT (SELECT coalesce(sum(events), 0) FROM event_name_stats)
                    + (SELECT count(*) FROM analytics_facts WHERE id > ?)""",
            (through,),
        ).fetchone()[0]


def name_players(connection):
    """name -> distinct players for all time, exact. None if unavailable."""
    with SUMMARY.read(connection) as through:
        if through is None:
            return None
        return {
            row[0]: row[1]
            for row in connection.execute(
                """SELECT name, count(*) FROM (
                       SELECT name, player FROM event_name_players
                       UNION
                       SELECT name, player FROM analytics_facts WHERE id > ? AND player IS NOT NULL)
                   GROUP BY name""",
                (through,),
            )
        }


def param_totals(connection, app_version=""):
    """[(name, key, type, events, low, high)] for all time (or one app version), exact.
    None if unavailable."""
    with SUMMARY.read(connection) as through:
        if through is None:
            return None
        scope = "(? = '' OR app_version = ?)"
        return connection.execute(
            f"""SELECT name, key, type, sum(events) AS count, min(low) AS low, max(high) AS high
                FROM (SELECT name, key, type, app_version, events, low, high FROM event_param_stats
                      UNION ALL
                      SELECT name, p.key, p.type, app_version, count(*), min(p.value), max(p.value)
                      FROM analytics_facts, json_each(analytics_facts.params) AS p
                      WHERE analytics_facts.id > ? GROUP BY name, {SLOT}, p.key, p.type)
                WHERE {scope} GROUP BY name, key, type""",
            (through, app_version, app_version),
        ).fetchall()


def versions(connection, *, include_missing=True):
    """Every app version the game has sent (missing ones as 'unknown'), or None if unavailable."""
    with SUMMARY.read(connection) as through:
        if through is None:
            return None
        version = "coalesce(app_version, 'unknown')" if include_missing else "app_version"
        present = "" if include_missing else "WHERE app_version IS NOT NULL"
        return [
            row[0]
            for row in connection.execute(
                f"""SELECT DISTINCT {version} FROM (
                       SELECT app_version FROM event_name_stats
                       UNION ALL
                       SELECT app_version FROM analytics_facts WHERE id > ?) {present}""",
                (through,),
            )
        ]
