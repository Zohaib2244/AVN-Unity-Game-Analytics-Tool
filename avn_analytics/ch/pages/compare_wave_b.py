"""Wave B pages for the read-only server comparison (scripts/ch_compare.py, wave A).

Each entry: (name, label, sqlite, clickhouse, ranged, ignore), in the shape of that script's
`Page`: `sqlite(storage, case)` and `clickhouse(clickhouse, storage, case)` answer the same
question; `case` carries `game`, `start`, `end`, `filters` and `offset` (the viewer's time zone).
`ranged` False means the page is asked once per game, not once per range. `ignore` names fields
read from outside the events (file sizes) that can change between the two calls.

Register them where both waves meet:

    PAGES += [Page(*entry) for entry in compare_wave_b.ENTRIES]
"""

from ... import events, insights, level_difficulty, player_chips, player_summary
from . import (
    catalog,
    events_page,
    facets,
    levels_difficulty,
    mappings_status,
    players_chips,
    players_list,
    players_summary,
)


def _top_player(storage, case):
    """The player with the most events in the range (for the one-player page)."""
    found = insights.players(
        storage, case.game, case.start, case.end, case.filters, limit=1, sort="events"
    )
    return found["players"][0]["player"] if found["players"] else "nobody"


def _first_event(storage, case):
    found = events.overview(storage, case.game, case.start, case.end, case.filters, case.offset)
    busiest = max(found["events"], key=lambda item: item["range"]["events"], default=None)
    return busiest["name"] if busiest else "session_start"


ENTRIES = [
    (
        "facets",
        "Filter menus",
        lambda storage, case: insights.facets_with_builds(storage, case.game, case.start, case.end),
        lambda clickhouse, storage, case: facets.facets_with_builds(
            clickhouse, storage, case.game, case.start, case.end
        ),
        True,
        (),
    ),
    (
        "mappings_status",
        "Mappings verdict",
        lambda storage, case: events.mapping_status(storage, case.game),
        lambda clickhouse, storage, case: mappings_status.mapping_status(
            clickhouse, storage, case.game
        ),
        False,
        (),
    ),
    (
        "events",
        "Events",
        lambda storage, case: events.overview(
            storage, case.game, case.start, case.end, case.filters, case.offset
        ),
        lambda clickhouse, storage, case: events_page.overview(
            clickhouse, storage, case.game, case.start, case.end, case.filters, case.offset
        ),
        True,
        ("database_bytes",),
    ),
    (
        "event_detail",
        "Event detail (busiest event)",
        lambda storage, case: events.detail(
            storage,
            case.game,
            _first_event(storage, case),
            case.start,
            case.end,
            case.filters,
            case.offset,
        ),
        lambda clickhouse, storage, case: events_page.detail(
            clickhouse,
            storage,
            case.game,
            _first_event(storage, case),
            case.start,
            case.end,
            case.filters,
            case.offset,
        ),
        True,
        (),
    ),
    (
        "catalog",
        "Content / catalog",
        lambda storage, case: insights.catalog(
            storage, case.game, case.start, case.end, case.filters
        ),
        lambda clickhouse, storage, case: catalog.catalog(
            clickhouse, storage, case.game, case.start, case.end, case.filters
        ),
        True,
        (),
    ),
    (
        "players",
        "Players",
        lambda storage, case: insights.players(
            storage, case.game, case.start, case.end, case.filters
        ),
        lambda clickhouse, storage, case: players_list.players(
            clickhouse, storage, case.game, case.start, case.end, case.filters
        ),
        True,
        (),
    ),
    (
        "player_summary",
        "Player summary (most active player)",
        lambda storage, case: player_summary.player_summary(
            storage, case.game, _top_player(storage, case)
        ),
        lambda clickhouse, storage, case: players_summary.player_summary_page(
            clickhouse, storage, case.game, _top_player(storage, case)
        ),
        True,
        (),
    ),
    (
        "chip_options",
        "Players chip options",
        lambda storage, case: player_chips.options(storage, case.game),
        lambda clickhouse, storage, case: players_chips.options(clickhouse, storage, case.game),
        False,
        (),
    ),
    (
        "group_counts",
        "Players saved group counts",
        lambda storage, case: player_chips.counts(
            storage, case.game, case.start, case.end, case.filters, _saved(storage, case)
        ),
        lambda clickhouse, storage, case: players_chips.counts(
            clickhouse,
            storage,
            case.game,
            case.start,
            case.end,
            case.filters,
            _saved(storage, case),
        ),
        True,
        (),
    ),
    (
        "level_difficulty",
        "Level difficulty",
        lambda storage, case: level_difficulty.find(
            storage, case.game, case.start, case.end, case.filters
        ),
        lambda clickhouse, storage, case: levels_difficulty.find(
            clickhouse, storage, case.game, case.start, case.end, case.filters
        ),
        True,
        (),
    ),
]


def _saved(storage, case):
    from ... import group_library

    return group_library.list_items(storage, case.game, ("players",))
