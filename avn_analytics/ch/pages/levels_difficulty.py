"""The level difficulty finder (`insights/levels/difficulty`, level_difficulty.find) from
ClickHouse.

Built on the tries at each level joined by ATTEMPT_ID (ch/levels.attempt_results_sql: the player,
level and result columns of attempts_sql, the attempts table level_attempts._build makes in
SQLite): per level number its tries, players, completions and failures, and how many players'
furthest level is each one. level_difficulty.answer compares the levels with their neighbours,
as for SQLite.
"""

from ... import level_difficulty
from ..filters import Binder
from ..levels import _missing, attempt_results_sql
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
    table = attempt_results_sql(b, game_id, start, end, filters)
    levels = rows(
        clickhouse,
        f"""SELECT level, sum(attempts) AS attempts, countIf(player IS NOT NULL) AS players,
                   sum(completed) AS completed, sum(failed) AS failed,
                   countIf(level = furthest) AS stopped
            FROM (
                SELECT *, max(level) OVER (PARTITION BY player) AS furthest
                FROM (
                    SELECT player, level_number AS level, count() AS attempts,
                           countIf(result = 'Completed') AS completed,
                           countIf(result = 'Failed') AS failed
                    FROM ({table}) WHERE isNotNull(level_number)
                    GROUP BY player, level
                )
            ) GROUP BY level ORDER BY level""",
        b.values,
    )
    stopped = {row["level"]: row.pop("stopped") for row in levels}
    return level_difficulty.answer(levels, stopped, min_attempts, limit)
