"""How NutBot and MCP tools read events: the ClickHouse page functions, connection first.

Only event-reading functions go through `_read`. Records (saved groups, reports, dictionaries,
configuration) are read through Storage.records with ordinary calls.
"""

from . import levels


class ToolReads:
    clickhouse = None

    def _read(self, function, *args, **kwargs):
        """`function(clickhouse, *args)`: a ClickHouse read (ch/pages/*, ch/levels.py)."""
        return function(self.clickhouse, *args, **kwargs)


def level_attempts(clickhouse, storage, game_id, *rest, **kwargs):
    """The SDK attempt tool's rows (ch/levels.py attempts), for a game that exists."""
    storage.get_game(game_id)
    return levels.attempts(clickhouse, game_id, *rest, **kwargs)


def level_designs(clickhouse, storage, game_id, *rest, **kwargs):
    """The level designs tool's rows (ch/levels.py designs), for a game that exists."""
    storage.get_game(game_id)
    return levels.designs(clickhouse, game_id, *rest, **kwargs)
