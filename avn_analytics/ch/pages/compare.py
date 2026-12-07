"""Version comparison reuses the page reads and the shared comparison wording."""

from functools import partial

from ... import compare as old
from . import ads, counting, retention, stability, summary


def _one(clickhouse, storage, game_id, start, end, filters, version):
    narrowed = {**filters, "app_versions": [version]}

    def count(state, metric="count", param=None):
        data = counting.count_events(
            clickhouse,
            storage,
            game_id,
            start,
            end,
            narrowed,
            old.LEVEL,
            where=[{"param": "STATE", "op": "eq", "value": state}],
            metric=metric,
            param=param,
        )
        return old._path(data, "total", "value")

    return old.one_answer(
        summary.summary(clickhouse, storage, game_id, start, end, narrowed),
        retention.retention(clickhouse, storage, game_id, start, end, narrowed)["aggregate"],
        ads.revenue(clickhouse, storage, game_id, start, end, narrowed),
        ads.health(clickhouse, storage, game_id, start, end, narrowed),
        stability.stability(clickhouse, storage, game_id, start, end, narrowed),
        count("Completed") or 0,
        count("Failed") or 0,
        count("Completed", "median", "SECONDS"),
    )


def versions(clickhouse, storage, game_id, start, end, filters, first, second):
    return old.versions(
        storage, game_id, start, end, filters, first, second, one_read=partial(_one, clickhouse)
    )
