"""The level difficulty finder (`insights/levels/difficulty`, level_difficulty.find) from
ClickHouse.

Built on the tries at each level joined by ATTEMPT_ID (ch/levels.attempts_sql, the attempts table
level_attempts._build makes in SQLite): per level number its tries, players, completions and
failures, and how many players' furthest level is each one. level_difficulty.answer compares the
levels with their neighbours, as for SQLite.
"""

from ... import level_difficulty
from ..filters import Binder
from ..levels import _missing, attempts_sql
from . import exact, rows


def find(
    clickhouse,
    storage,
    game_id,
    start,
    end,
    filters,
    min_attempts=level_difficulty.MIN_ATTEMPTS,
    limit=level_difficulty.MAX_SHOWN,
):
    """level_difficulty.find."""
    min_attempts = max(1, int(min_attempts))
    limit = max(1, min(int(limit), level_difficulty.MAX_SHOWN))
    storage.get_game(game_id)
    clickhouse = exact(clickhouse)
    missing = _missing(clickhouse, game_id, start, end, filters, None)
    if isinstance(missing, dict):
        return missing
    b = Binder()
    table = attempts_sql(b, game_id, start, end, filters)
    levels = rows(
        clickhouse,
        f"""SELECT level_number AS level, count() AS attempts, uniqExact(player) AS players,
                   countIf(result = 'Completed') AS completed,
                   countIf(result = 'Failed') AS failed
            FROM ({table}) WHERE isNotNull(level_number)
            GROUP BY level_number ORDER BY level_number""",
        b.values,
    )
    stopped = {
        row["level"]: row["players"]
        for row in rows(
            clickhouse,
            f"""SELECT furthest AS level, count() AS players FROM (
                    SELECT player, max(level_number) AS furthest FROM ({table})
                    WHERE isNotNull(level_number) GROUP BY player)
                GROUP BY furthest""",
            b.values,
        )
    }
    return level_difficulty.answer(levels, stopped, min_attempts, limit)
