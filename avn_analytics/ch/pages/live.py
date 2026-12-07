"""The live ingest meter's counts (ingest_meter.py) from ClickHouse, in one query.

Everything is by receipt time (server_time), which the events table is not sorted by, so this
reads the game's server_time column (plus the player and version of recent rows). It reads
without FINAL (see ch/pages/__init__.py), so no other column is needed for the counts.
"""

from ..filters import DIMENSIONS, IDENTIFIED, Binder
from . import time_text


def counts(clickhouse, game_id, recent_from, versions_from, hours_from, versions_shown):
    """(last receipt, events and players since recent_from, {"YYYY-MM-DDTHH": events} since
    hours_from, the busiest versions since versions_from), as ingest_meter._counts."""
    b = Binder()
    received = "events.server_time"
    recent = b.time(recent_from)
    hour = f"formatDateTime(toStartOfHour({received}), '%Y-%m-%dT%H', 'UTC')"
    last, events, players, hours, versions = clickhouse.read(
        f"""SELECT toNullable(max({received})),
                   countIf({received} >= {recent}),
                   uniqExactIf(events.player, {IDENTIFIED} AND {received} >= {recent}),
                   sumMapIf([{hour}], [toUInt64(1)], {received} >= {b.time(hours_from)}),
                   sumMapIf([{DIMENSIONS["app_version"]}], [toUInt64(1)],
                            {received} >= {b.time(versions_from)})
            FROM events WHERE events.game_id = {b.game(game_id)}""",
        b.values,
    ).result_rows[0]
    busiest = sorted(zip(*versions, strict=True), key=lambda item: (-item[1], item[0]))
    return (
        time_text(last),
        events,
        players,
        dict(zip(*hours, strict=True)),
        [{"version": name, "events": count} for name, count in busiest[:versions_shown]],
    )
