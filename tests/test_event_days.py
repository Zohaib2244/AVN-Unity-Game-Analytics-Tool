"""The kept player-day event rows (event_days.py) give exactly what reading every fact gives."""

from datetime import timedelta

import pytest
from parity import make_storage
from summary_parity import assert_summary_parity
from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk

from avn_analytics import cleanup, event_days, insights
from avn_analytics.models import Batch, GameCreate, timestamp

NAMES = ["AD_ANALYSIS", "AD_HEALTH_ANALYSIS", "LEVEL_ANALYSIS", "ECONOMY_ANALYSIS", "APP_ANALYSIS"]
MIDNIGHT = ANCHOR.replace(hour=0)
# (start, end): whole days, whole days with odd edges, a whole-hour offset like a viewer in UTC+5
# and a window with no whole day at all (the summary is not used there).
WINDOWS = {
    "aligned": (MIDNIGHT - timedelta(days=14), MIDNIGHT - timedelta(days=2)),
    "odd edges": (
        MIDNIGHT - timedelta(days=9, hours=-5, minutes=-17),
        MIDNIGHT - timedelta(days=2, hours=-3, minutes=-1),
    ),
    "offset": (MIDNIGHT - timedelta(days=10, hours=5), MIDNIGHT - timedelta(days=1, hours=5)),
    "everything": (MIDNIGHT - timedelta(days=60), MIDNIGHT + timedelta(days=1)),
}
FILTERS = (
    {},
    {"exclude_environments": insights.TEST_ENVIRONMENTS},
    {"countries": ["US", "IN"], "platforms": ["android"]},
    {"exclude_app_versions": ["1.0"], "exclude_builds": ["100"]},
)


def _game(storage, name="days"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _ingest(storage, game_id, count=2500, seed=5):
    for country, batch in generate_sdk(count, seed=seed, days=20, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)


def _pair(tmp_path):
    kept = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, event_day_rollup=False
    )
    return kept, plain


def _kept(storage, game_id, start, end, filters, names):
    """The rows scoped() builds, summed to the same grouping as _live, or None if not used."""
    with storage.connect(storage.game_path(game_id)) as connection:
        source = insights.read_source(storage, connection)
        table = event_days.scoped(
            storage, connection, source, timestamp(start), timestamp(end), filters, names
        )
        if table is None:
            return None
        rows = connection.execute(
            f"""SELECT day, name, state, format, environment, country, app_version,
                       sum(events), count(DISTINCT player), round(sum(revenue), 6),
                       sum(banner_impressions), sum(health_requests), sum(amount_n)
                FROM {table} GROUP BY 1, 2, 3, 4, 5, 6, 7"""
        )
        return sorted(tuple(row) for row in rows)


def _live(storage, game_id, start, end, filters, names):
    """The same numbers straight from the facts: every event of the range, one at a time."""
    with storage.connect(storage.game_path(game_id)) as connection:
        source = insights.FACTS
        condition, args = insights.where(timestamp(start), timestamp(end), filters, source=source)
        marks = ", ".join("?" * len(names))
        rows = connection.execute(
            f"""SELECT substr(client_ts, 1, 10) AS day, name,
                       json_extract(params, '$.STATE') AS state,
                       CASE WHEN name IN ('AD_ANALYSIS', 'AD_HEALTH_ANALYSIS')
                            THEN json_extract(params, '$.FORMAT') END AS format,
                       {source.environment} AS environment,
                       {source.dimensions["country"]} AS country,
                       {source.dimensions["app_version"]} AS app_version,
                       count(*), count(DISTINCT player),
                       round(sum(CASE WHEN name = 'AD_ANALYSIS'
                                      THEN CAST(json_extract(params, '$.REVENUE') AS REAL)
                                 END), 6),
                       sum(CASE WHEN name = 'LEVEL_ANALYSIS'
                                THEN CAST(json_extract(params, '$.BANNER_IMPRESSIONS') AS INTEGER)
                           END),
                       sum(CASE WHEN name = 'AD_HEALTH_ANALYSIS'
                                THEN coalesce(CAST(json_extract(params, '$.REQUESTS') AS INTEGER),
                                              0) END),
                       count(CASE WHEN name = 'POWERUP_ANALYSIS'
                                  THEN CAST(json_extract(params, '$.AMOUNT') AS REAL) END)
                FROM analytics_facts WHERE name IN ({marks}) AND {condition}
                GROUP BY 1, 2, 3, 4, 5, 6, 7""",
            [*names, *args],
        )
        return sorted(tuple(row) for row in rows)


def _compare(storage, game_id, names=None):
    names = names or NAMES
    for label, (start, end) in WINDOWS.items():
        for filters in FILTERS:
            kept = _kept(storage, game_id, start, end, filters, names)
            live = _live(storage, game_id, start, end, filters, names)
            assert kept == live, (label, filters)
    return True


def _answer(storage, game_id):
    """What a reader answers: the kept rows when they are exact, else the facts."""
    answers = []
    for start, end in WINDOWS.values():
        for filters in FILTERS:
            kept = _kept(storage, game_id, start, end, filters, NAMES)
            answers.append(
                kept if kept is not None else _live(storage, game_id, start, end, filters, NAMES)
            )
    return answers


def _live_answer(storage, game_id):
    return [
        _live(storage, game_id, start, end, filters, NAMES)
        for start, end in WINDOWS.values()
        for filters in FILTERS
    ]


def test_the_kept_rows_give_the_same_counts_at_every_cursor_state(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id)

    def ingest_more():
        _ingest(storage, game_id, count=900, seed=6)  # old days again: late events

    def delete_facts():
        versions = [row["app_version"] for row in cleanup.versions(storage, game_id)["versions"]]
        cleanup.delete(storage, game_id, versions[:1])
        # Deleted facts make the kept rows stale: nothing reads them until they are rebuilt.
        start, end = WINDOWS["aligned"]
        assert _kept(storage, game_id, start, end, {}, NAMES) is None

    assert_summary_parity(
        storage,
        game_id,
        event_days.SUMMARY,
        kept_answer=lambda: _answer(storage, game_id),
        live_answer=lambda: _live_answer(storage, game_id),
        ingest_more=ingest_more,
        delete_facts=delete_facts,
        partial_rows=700,
        chunk_rows=250,
    )


def test_a_window_without_a_whole_day_is_not_answered_from_the_kept_rows(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=600)
    with storage.connect(storage.game_path(game_id)) as connection:
        event_days.refresh(connection)
    start = MIDNIGHT - timedelta(days=3, hours=-4)
    assert _kept(storage, game_id, start, start + timedelta(hours=20), {}, NAMES) is None
    assert _kept(storage, game_id, start, start + timedelta(days=2), {}, NAMES) is not None


def test_nothing_is_read_when_the_setting_is_off(tmp_path):
    _storage, plain = _pair(tmp_path)
    game_id = _game(plain)
    _ingest(plain, game_id, count=600)
    start, end = WINDOWS["aligned"]
    assert _kept(plain, game_id, start, end, {}, NAMES) is None


def test_the_rows_merge_a_players_day_across_chunks_and_stay_few(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=4000)
    with storage.connect(storage.game_path(game_id)) as connection:
        event_days.refresh(connection, chunk_rows=200)  # many small chunks: rows must still merge
        rows, kept, facts = connection.execute(
            "SELECT (SELECT count(*) FROM player_day_events),"
            " (SELECT sum(events) FROM player_day_events),"
            " (SELECT count(*) FROM analytics_facts)"
        ).fetchone()
        merged = connection.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM player_day_events GROUP BY"
            f" {', '.join(event_days.PRIMARY_KEY)} HAVING count(*) > 1)"
        ).fetchone()[0]
    assert kept == facts
    assert merged == 0
    assert rows * 2 < facts


def test_absent_parameters_and_unidentified_events_keep_their_own_rows(tmp_path):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=300)
    with storage.connect(storage.game_path(game_id)) as connection:
        event_days.refresh(connection)
        row = connection.execute(
            "SELECT count(*), sum(player = x''), sum(state = x''), sum(format = x'') "
            "FROM player_day_events"
        ).fetchone()
    assert row[0] > 0 and row[2] > 0 and row[3] > 0  # events without a STATE / FORMAT are kept


@pytest.mark.parametrize("names", [["AD_ANALYSIS"], ["LEVEL_ANALYSIS", "ECONOMY_ANALYSIS"]])
def test_one_name_or_two_read_the_same(tmp_path, names):
    storage, _plain = _pair(tmp_path)
    game_id = _game(storage)
    _ingest(storage, game_id, count=1500)
    with storage.connect(storage.game_path(game_id)) as connection:
        event_days.refresh(connection, max_rows=900)
    assert _compare(storage, game_id, names)
