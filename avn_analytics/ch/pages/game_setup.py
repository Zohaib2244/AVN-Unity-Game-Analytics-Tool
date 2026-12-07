"""Game capabilities and receipt-time health from ClickHouse, with shared tool wording."""

from datetime import UTC, timedelta
from functools import partial

from ... import game_setup as old
from ..filters import Binder, Scope
from . import catalog, exact, rows, time_text, versions


def setup(clickhouse, storage, game_id, start, end):
    return old.setup(
        storage,
        game_id,
        start,
        end,
        catalog_read=partial(catalog.catalog, clickhouse),
        versions_read=partial(versions.versions, clickhouse),
    )


def data_health(clickhouse, storage, game_id, days=14):
    days = max(2, min(int(days or 14), 60))
    storage.get_game(game_id)
    now = old.datetime.now(UTC)
    since, recent = now - timedelta(days=days), now - timedelta(days=old.RECENT_DAYS)
    clickhouse = exact(clickhouse)
    b = Binder()
    scope = Scope(b, game_id, since, filters=None, column="server_time", environment=True)
    newest = rows(
        clickhouse,
        f"""SELECT maxOrNull(server_time) AS newest
                        FROM events WHERE game_id = {b.game(game_id)}""",
        b.values,
    )[0]["newest"]
    per_day = rows(
        clickhouse,
        f"""SELECT toString(toDate(server_time)) AS day, count() AS events,
                              uniqExact(events.player) AS players FROM {scope.from_sql}
                              WHERE {scope.where} GROUP BY day ORDER BY day""",
        b.values,
    )
    lags = [
        row["lag"]
        for row in rows(
            clickhouse,
            f"""SELECT
                (toUnixTimestamp64Micro(server_time) - toUnixTimestamp64Micro(client_time)) /
                1e6 AS lag
                FROM events WHERE game_id = {b.game(game_id)} AND server_time >= {b.time(since)}
                ORDER BY server_time DESC, event_id LIMIT {old.LAG_SAMPLE}""",
            b.values,
        )
    ]
    environments = {
        row["env"] or "unknown": row["n"]
        for row in rows(
            clickhouse,
            f"""SELECT {scope.dimension("environment")} AS env, count() AS n
                FROM {scope.from_sql} WHERE {scope.where} GROUP BY env ORDER BY n DESC, env""",
            b.values,
        )
    }
    names = rows(
        clickhouse,
        f"""SELECT name, countIf(server_time < {b.time(recent)}) > 0 AS earlier,
                                    countIf(server_time >= {b.time(recent)}) > 0 AS latest
                                FROM events WHERE game_id = {b.game(game_id)}
                                    AND server_time >= {b.time(since)} GROUP BY name""",
        b.values,
    )
    return old.data_health_answer(
        now,
        days,
        time_text(newest),
        per_day,
        lags,
        environments,
        {row["name"] for row in names if row["earlier"]},
        {row["name"] for row in names if row["latest"]},
    )
