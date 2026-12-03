"""Facts layout 2 (integer times) and moving a game to it in the background (analytics.py).

A database written by an older release has layout-1 facts (times as text). Starting a service
must not rebuild them; the worker builds the new table beside them, swaps it in with one short
transaction and then empties the old one in chunks, while events keep arriving and the dashboards
keep answering the same.
"""

import json
import random
import re
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from parity import make_storage, migrate, to_layout_1
from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk

from avn_analytics import activity, analytics, cleanup, event_stats, insights, journeys
from avn_analytics.models import Batch, GameCreate, timestamp

HIDE = {"exclude_environments": insights.TEST_ENVIRONMENTS}


def _game(storage, name="migrate"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _ingest(storage, game_id, count=900, seed=7, days=20):
    for country, batch in generate_sdk(count, seed=seed, days=days, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)


def _connect(storage, game_id):
    return storage.connect(storage.game_path(game_id))


def _columns(connection, table="analytics_facts"):
    return {row[1] for row in connection.execute(f"PRAGMA table_xinfo({table})")}


def _check_facts(storage, game_id):
    """Every event has exactly one fact, whose times read back as the event's text."""
    with _connect(storage, game_id) as connection:
        rows = connection.execute(
            """SELECT events.event_id, events.client_ts, events.server_ts,
                      fact.client_ts AS fact_client, fact.server_ts AS fact_server,
                      (SELECT count(*) FROM analytics_facts AS other
                       WHERE other.event_id = events.event_id) AS copies
               FROM events LEFT JOIN analytics_facts AS fact USING (event_id)"""
        ).fetchall()
        facts = connection.execute("SELECT count(*) FROM analytics_facts").fetchone()[0]
    assert facts == len(rows)
    for row in rows:
        assert row["copies"] == 1, row["event_id"]
        assert (row["fact_client"], row["fact_server"]) == (row["client_ts"], row["server_ts"])
    return facts


def _answers(storage, game_id):
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    start = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0) - timedelta(days=21))
    odd = timestamp(ANCHOR - timedelta(days=5, hours=3, minutes=7, seconds=1))
    return {
        "summary": insights.summary(storage, game_id, start, end, HIDE, 0),
        "odd": insights.summary(storage, game_id, odd, end, {}, 60),
        "players": insights.players(storage, game_id, start, end, HIDE, limit=500),
        "levels": journeys.level_progress(storage, game_id, start, end, HIDE),
        "first": journeys.level_progress(storage, game_id, odd, end, {}, "first_session"),
        "retention": insights.retention(storage, game_id, start, end, {}),
    }


def _legacy_answers(path, game_id):
    return _answers(make_storage(path, analytics_read_mode="legacy", read_cache_seconds=0), game_id)


@pytest.fixture
def older(tmp_path):
    """A game with layout-1 facts, its derived totals built on them, as an older release left it."""
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = _game(storage)
    _ingest(storage, game_id)
    to_layout_1(storage, game_id)
    with _connect(storage, game_id) as connection:
        connection.isolation_level = None
        event_stats.refresh(connection, max_rows=10**9)
        activity.refresh(connection, max_rows=10**9)
    return storage, game_id


# ---- times


CANONICAL = [
    "0001-01-01T00:00:00.000000+00:00",
    "0001-01-01T00:00:00.000001+00:00",
    "0999-12-31T23:59:59.999999+00:00",
    "1000-01-01T00:00:00.000000+00:00",
    "1600-02-29T12:00:00.500000+00:00",
    "1969-12-31T23:59:59.999999+00:00",
    "1969-12-31T23:59:59.000000+00:00",
    "1970-01-01T00:00:00.000000+00:00",
    "1970-01-01T00:00:00.000001+00:00",
    "2024-02-29T23:59:59.999500+00:00",
    "2026-09-01T05:00:00.123456+00:00",
    "9999-12-31T23:59:59.999999+00:00",
]
IRREGULAR = [
    "2026-09-01T00:00:00+00:00",  # no fraction
    "2026-09-01T00:00:00.000+00:00",
    "2026-09-01 05:00:00.123456+00:00",
    "2026-09-01T05:00:00.123456Z",
    "2026-09-01T07:00:00.123456+02:00",
    "2026-02-30T00:00:00.000000+00:00",  # no such day
    "0000-01-01T00:00:00.000000+00:00",  # before timestamp() can write
    "2026-09-01T05:00:00.12345a+00:00",
    "12345",  # would turn into an integer in an INTEGER column
    "x",
    "",
]


def _encode(connection, text):
    return connection.execute(f"SELECT {analytics.encode_sql('?1')}", (text,)).fetchone()[0]


def _decode(connection, value):
    return connection.execute(f"SELECT {analytics.stored_text_sql('?1')}", (value,)).fetchone()[0]


def test_times_turn_into_microseconds_and_back_exactly():
    connection = sqlite3.connect(":memory:")
    rng = random.Random(4)
    samples = CANONICAL + [
        analytics.text_of_us(rng.randint(analytics.FIRST_US, analytics.LAST_US))
        for _ in range(3000)
    ]
    samples += [timestamp(datetime.now(UTC) - timedelta(microseconds=n * 7919)) for n in range(50)]
    for text in samples:
        micros = _encode(connection, text)
        assert isinstance(micros, int), text
        assert micros == analytics.us_of_text(text)
        assert _decode(connection, micros) == text
    assert _encode(connection, CANONICAL[0]) == analytics.FIRST_US
    assert _encode(connection, CANONICAL[-1]) == analytics.LAST_US
    assert _encode(connection, "1969-12-31T23:59:59.999999+00:00") == -1


def test_a_time_not_written_by_timestamp_is_kept_as_its_text():
    connection = sqlite3.connect(":memory:")
    for text in IRREGULAR:
        stored = _encode(connection, text)
        assert stored == text and isinstance(stored, str), text
        assert _decode(connection, stored) == text
        assert analytics.us_of_text(text) is None


def test_seconds_match_sqlites_own_reading_of_the_text():
    connection = sqlite3.connect(":memory:")
    expression = analytics.seconds_sql("?1")
    rng = random.Random(9)
    values = [analytics.us_of_text(text) for text in CANONICAL]
    for second in (-62135596800, -1, 0, 59, 1788238800, 1788238859, 253402300799):
        # every fraction that ends in a half millisecond, where rounding could differ
        values += [second * 1_000_000 + ms * 1000 + 500 for ms in range(0, 1000, 7)]
        values += [second * 1_000_000 + rng.randrange(1_000_000) for _ in range(300)]
    for value in values:
        text = analytics.text_of_us(value)
        expected = connection.execute("SELECT unixepoch(?, 'subsec')", (text,)).fetchone()[0]
        assert connection.execute(f"SELECT {expression}", (value,)).fetchone()[0] == expected


def test_range_bounds_keep_exactly_what_comparing_the_text_keeps():
    rng = random.Random(2)
    times = [analytics.us_of_text(text) for text in CANONICAL]
    base = analytics.us_of_text("2026-09-01T05:00:00.000000+00:00")
    times += [base + rng.randint(-86_400_000_000, 86_400_000_000) for _ in range(400)]
    times += [base - 1, base, base + 1]
    bounds = [
        *CANONICAL,
        *IRREGULAR,
        "0001-01-01",
        "1970-01-01T00:00:00+00:00",
        "2026-09-01",
        "2026-09-01T05:00:00Z",
        "2026-09-01T05:00:00.000000+00:00",
        "2026-09-01T05:00:00.000001",
        "2026-09-01T07:00:00+02:00",
        "9999-12-31",
        "9999-12-31T23:59:59.999999+00:01",
        "~",
    ]
    for bound in bounds:
        limit = analytics.bound_us(bound)
        for micros in times:
            text = analytics.text_of_us(micros)
            assert (text >= bound) == (micros >= limit), (bound, text)
    with pytest.raises(TypeError):
        analytics.bound_us(None)


# ---- a new game


def test_a_new_game_gets_integer_times_at_once(tmp_path):
    storage = make_storage(tmp_path)
    game_id = _game(storage)
    with _connect(storage, game_id) as connection:
        state = analytics.progress(connection)
        assert state["ready"] and state["layout"] == 2 and state["migration"] is None
        meta = analytics.read_meta(connection)
        assert meta["schema_version"] == analytics.COMPATIBLE_VERSION == "1"
        columns = _columns(connection)
    assert {"client_us", "server_us", "client_ts", "server_ts"} <= columns
    _ingest(storage, game_id, count=300)
    assert _check_facts(storage, game_id) > 250
    with _connect(storage, game_id) as connection:
        kinds = connection.execute(
            "SELECT DISTINCT typeof(client_us), typeof(server_us) FROM analytics_facts"
        ).fetchall()
        assert [tuple(row) for row in kinds] == [("integer", "integer")]
        assert insights.read_source(storage, connection) == insights.FACTS


def test_an_odd_raw_time_reads_back_exactly_and_switches_reads_to_text(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = _game(storage)
    _ingest(storage, game_id, count=300)
    payload = {"event_id": "odd-1", "name": "level_start", "device_id": "d9", "params": {}}
    with _connect(storage, game_id) as connection:
        connection.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            ("odd-1", "level_start", "2026-09-01T00:00:00+00:00", "12345", json.dumps(payload)),
        )
    with _connect(storage, game_id) as connection:
        row = connection.execute(
            "SELECT client_us, server_us, client_ts, server_ts FROM analytics_facts"
            " WHERE event_id='odd-1'"
        ).fetchone()
        assert tuple(row) == ("2026-09-01T00:00:00+00:00", "12345") * 2
        assert analytics.read_meta(connection)["irregular_times"] == "1"
        assert insights.read_source(storage, connection) == insights.FACTS_TEXT
        assert analytics.time_column(connection) == "client_ts"
    _check_facts(storage, game_id)
    # Text comparison sees the odd time exactly where the raw events do.
    assert _answers(storage, game_id) == _legacy_answers(tmp_path, game_id)


# ---- starting a service


def test_starting_a_service_only_prepares_the_migration(older):
    storage, game_id = older
    with _connect(storage, game_id) as connection:
        before = connection.execute("SELECT count(*) FROM analytics_facts").fetchone()[0]
        statements = []
        connection.set_trace_callback(statements.append)
        changes = connection.total_changes
        storage.upgrade_game_database(connection)
        connection.commit()
        changed = connection.total_changes - changes
        connection.set_trace_callback(None)
        # No row of the facts (or of anything big) is written, copied or dropped.
        assert changed < 30
        touching = [
            statement
            for statement in statements
            if re.search(r"(INSERT|DELETE|UPDATE|DROP)[^;]*\banalytics_facts\b(?!_)", statement)
            and "CREATE TRIGGER" not in statement
        ]
        assert touching == []
        assert connection.execute("SELECT count(*) FROM analytics_facts").fetchone()[0] == before
        assert connection.execute("SELECT count(*) FROM analytics_facts_next").fetchone()[0] == 0
        state = analytics.progress(connection)
        assert state["ready"] and state["layout"] == 1
        assert state["migration"]["phase"] == "backfill" and state["migration"]["layout"] == 2
        assert insights.read_source(storage, connection) == insights.FACTS_TEXT
        meta = analytics.read_meta(connection)
    # Starting again changes nothing.
    storage.initialize()
    with _connect(storage, game_id) as connection:
        assert analytics.read_meta(connection) == meta


def test_services_starting_at_once_prepare_it_once(older):
    storage, game_id = older
    barrier, failures, found = threading.Barrier(4), [], []

    def start():
        try:
            barrier.wait()
            with _connect(storage, game_id) as connection:
                storage.upgrade_game_database(connection)
            with _connect(storage, game_id) as connection:
                found.append(analytics.read_meta(connection)["next_installed_at"])
        except Exception as error:  # pragma: no cover - reported below
            failures.append(error)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures and len(set(found)) == 1
    migrate(storage, game_id)
    _check_facts(storage, game_id)


def test_an_older_game_without_events_gets_the_new_layout_at_once(tmp_path):
    storage = make_storage(tmp_path)
    game_id = _game(storage)
    to_layout_1(storage, game_id)
    storage.initialize()
    with _connect(storage, game_id) as connection:
        state = analytics.progress(connection)
        assert state["ready"] and state["layout"] == 2 and state["migration"] is None
        assert "client_us" in _columns(connection)


# ---- the migration


def test_the_migration_keeps_answers_while_events_arrive(older, tmp_path):
    storage, game_id = older
    expected = _legacy_answers(tmp_path, game_id)
    assert _answers(storage, game_id) == expected
    storage.initialize()
    batches = list(generate_sdk(600, seed=31, days=20, batch_size=40))
    seen = set()

    def between(step):
        # New events keep arriving; readers read the old facts until the swap, the new after.
        if batches:
            country, batch = batches.pop()
            storage.ingest(game_id, Batch.model_validate(batch), country=country)
        with _connect(storage, game_id) as connection:
            source = insights.read_source(storage, connection)
            seen.add(source.integer_times)
            assert source == (
                insights.FACTS if "client_us" in _columns(connection) else (insights.FACTS_TEXT)
            )
        if step % 6 == 0:
            assert _answers(storage, game_id) == _legacy_answers(tmp_path, game_id)

    steps = migrate(storage, game_id, between, backfill_rows=150, verify_rows=200, drain_rows=97)
    assert steps > 15 and seen == {False, True}
    for country, batch in batches:
        storage.ingest(game_id, Batch.model_validate(batch), country=country)
    _check_facts(storage, game_id)
    with _connect(storage, game_id) as connection:
        state = analytics.progress(connection)
        assert state["layout"] == 2 and state["ready"] and state["migration"] is None
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert "analytics_facts_old" not in names and "analytics_facts_next" not in names
        assert not {"analytics_facts_time", "analytics_facts_player"} & names
        assert {"analytics_facts_v2_time", "analytics_facts_v2_player"} <= names
        # One trigger fills the facts, and it writes the table now called analytics_facts.
        triggers = {
            row["name"]: row["sql"]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='events'"
            )
        }
        assert set(triggers) == {"analytics_facts_from_events"}
        assert "INTO analytics_facts (" in triggers["analytics_facts_from_events"]
        assert insights.read_source(storage, connection) == insights.FACTS
    assert _answers(storage, game_id) == _legacy_answers(tmp_path, game_id)


def test_derived_totals_rebuild_after_the_swap(older):
    storage, game_id = older
    with _connect(storage, game_id) as connection:
        assert activity.current(connection) is not None
        assert event_stats.current(connection) is not None
    storage.initialize()

    def swapped(connection):
        return "client_us" in _columns(connection)

    # Up to the swap the kept totals stay usable; right after it they are not.
    while True:
        with _connect(storage, game_id) as connection:
            if swapped(connection):
                break
            assert activity.current(connection) is not None
            assert event_stats.current(connection) is not None
            analytics.step(connection, backfill_rows=300)
    with _connect(storage, game_id) as connection:
        assert analytics.progress(connection)["migration"]["phase"] == "drain"
        assert activity.current(connection) is None
        assert event_stats.current(connection) is None
        # Their triggers went with the old table and were dropped: none watch the old table.
        on_old = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='analytics_facts_old'"
        ).fetchall()
        assert on_old == []
    with _connect(storage, game_id) as connection:
        connection.isolation_level = None
        activity.refresh(connection, max_rows=10**9)
        event_stats.refresh(connection, max_rows=10**9)
        assert activity.current(connection) is not None
        on_facts = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='analytics_facts'"
            )
        }
        assert set(activity.TRIGGERS) <= on_facts
        assert {"event_stats_fact_deleted", "event_stats_fact_changed"} <= on_facts
    # Emptying the old table doesn't disturb the rebuilt totals.
    migrate(storage, game_id, drain_rows=50)
    with _connect(storage, game_id) as connection:
        assert activity.current(connection) is not None
        assert event_stats.current(connection) is not None
    rolled = make_storage(storage.root, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        storage.root, analytics_read_mode="facts", read_cache_seconds=0, activity_rollup=False
    )
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    start = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0) - timedelta(days=21))
    assert insights.summary(rolled, game_id, start, end, HIDE) == insights.summary(
        plain, game_id, start, end, HIDE
    )
    assert insights.players(rolled, game_id, start, end, HIDE, limit=500) == insights.players(
        plain, game_id, start, end, HIDE, limit=500
    )


def test_deleting_versions_during_a_migration_removes_them_from_both_tables(older, tmp_path):
    storage, game_id = older
    storage.initialize()
    with _connect(storage, game_id) as connection:
        for _ in range(4):
            analytics.step(connection, backfill_rows=200)
        assert analytics.progress(connection)["migration"]["phase"] == "backfill"
        version = connection.execute(
            "SELECT app_version FROM analytics_facts GROUP BY 1 ORDER BY count(*) DESC LIMIT 1"
        ).fetchone()[0]
    removed = cleanup.delete(storage, game_id, [version])
    assert removed > 50
    with _connect(storage, game_id) as connection:
        for table in ("analytics_facts", "analytics_facts_next"):
            left = connection.execute(
                f"SELECT count(*) FROM {table} WHERE app_version=?", (version,)
            ).fetchone()[0]
            assert left == 0, table
    migrate(storage, game_id, backfill_rows=200)
    _check_facts(storage, game_id)
    with _connect(storage, game_id) as connection:
        assert analytics.progress(connection)["repaired"] == 0
        assert analytics.audit(connection) is False
    assert _answers(storage, game_id) == _legacy_answers(tmp_path, game_id)


def test_a_migration_interrupted_anywhere_carries_on(older, monkeypatch):
    storage, game_id = older
    storage.initialize()
    original_set, original_swap = analytics._set, analytics._swap
    failures = {"count": 0}

    def flaky_set(connection, **values):
        original_set(connection, **values)
        failures["count"] += 1
        if failures["count"] % 3 == 0:
            raise sqlite3.OperationalError("disk I/O error")

    def failing_swap(connection, meta):
        original_swap(connection, meta)  # renamed, then the commit never happens
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(analytics, "_set", flaky_set)
    monkeypatch.setattr(analytics, "_swap", failing_swap)
    swaps_failed = 0
    for _ in range(2000):
        with _connect(storage, game_id) as connection:
            if not analytics.pending(connection):
                break
            phase = (analytics.progress(connection)["migration"] or {}).get("phase")
        try:
            with _connect(storage, game_id) as connection:
                analytics.step(connection, backfill_rows=200, verify_rows=300, drain_rows=150)
        except sqlite3.OperationalError:
            if phase == "swap":
                swaps_failed += 1
                with _connect(storage, game_id) as connection:  # nothing of it was kept
                    assert "client_us" not in _columns(connection)
                    assert "client_us" in _columns(connection, "analytics_facts_next")
                monkeypatch.setattr(analytics, "_swap", original_swap)
    else:
        raise AssertionError("the migration never finished")
    assert swaps_failed == 1
    monkeypatch.setattr(analytics, "_set", original_set)
    _check_facts(storage, game_id)
    with _connect(storage, game_id) as connection:
        assert analytics.progress(connection)["layout"] == 2


def test_the_command_line_reports_and_finishes_a_migration(older, monkeypatch, capsys):
    storage, game_id = older
    storage.initialize()
    monkeypatch.setenv("AVN_DATA_DIR", str(storage.root))
    assert analytics.main(["status"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["layout"] == 1 and report["migration"]["phase"] == "backfill"
    assert report["migration"]["total"] > 800
    assert analytics.main(["prepare", "--game", game_id]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["layout"] == 2 and report["ready"] and report["migration"] is None
    _check_facts(storage, game_id)


def test_the_worker_migrates_and_keeps_doing_its_other_work(older, monkeypatch):
    from avn_analytics import materialize, summaries

    storage, game_id = older
    storage.initialize()
    monkeypatch.setattr(materialize, "SLICE_SECONDS", 0)  # one step per turn
    other = []
    catch_up = summaries.catch_up
    monkeypatch.setattr(summaries, "catch_up", lambda *args: other.append(True) or catch_up(*args))
    storage = make_storage(storage.root, analytics_batch_rows=100)  # copies 100 events a step
    worker = materialize.Worker(storage, identity="test-worker")
    revision = worker._control()["revision"]
    jobs = []
    for _ in range(500):
        with _connect(storage, game_id) as connection:
            if not analytics.migrating(connection):
                break
        worker._work_on(game_id, revision)
        jobs.append(worker.job[1])
    else:
        raise AssertionError("the worker never finished the migration")
    steps = [job for job in jobs if job.startswith("facts layout 2")]
    # While the old facts are ready, turns alternate: summaries keep catching up.
    assert len(steps) > 5 and len(other) >= len(steps) // 2
    _check_facts(storage, game_id)


# ---- query plans


def _plan(connection, sql, args):
    return " | ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}", args))


def test_hot_reads_use_the_integer_time_indexes(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game_id = _game(storage)
    _ingest(storage, game_id, count=300)
    end = timestamp(ANCHOR)
    start = timestamp(ANCHOR - timedelta(days=7))
    with _connect(storage, game_id) as connection:
        connection.execute("ANALYZE")
        source = insights.read_source(storage, connection)
        assert source == insights.FACTS
        condition, args = insights.where(start, end, source=source)
        assert isinstance(args[0], int)
        plan = _plan(connection, f"SELECT count(*) FROM analytics_facts WHERE {condition}", args)
        assert "analytics_facts_v2_time (client_us>? AND client_us<?)" in plan
        # A player's history, in time order, straight from the player index.
        history, history_args = insights.where("0001-01-01", end, source=source)
        plan = _plan(
            connection,
            f"SELECT * FROM analytics_facts WHERE player IN (?, ?) AND {history}"
            " ORDER BY player, client_us, event_id",
            ["a", "b", *history_args],
        )
        assert "analytics_facts_v2_player" in plan and "TEMP B-TREE" not in plan
        player = connection.execute("SELECT player FROM analytics_facts LIMIT 1").fetchone()[0]
        players = journeys.scanned_players(connection, start, end, {}, "all")
        statements = []
        connection.set_trace_callback(statements.append)
        list(journeys.player_rows(connection, players[:3], start, end, {}))
        connection.set_trace_callback(None)
        query = next(text for text in statements if "player IN" in text)
        plan = " | ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "analytics_facts_v2_player" in plan and "TEMP B-TREE" not in plan
        # One player's timeline, newest first.
        plan = _plan(
            connection,
            f"SELECT * FROM analytics_facts WHERE player=? AND {condition}"
            f" ORDER BY {source.time} DESC, event_id DESC LIMIT 5",
            [player, *args],
        )
        assert "analytics_facts_v2_player" in plan and "TEMP B-TREE" not in plan
        assert "SCAN analytics_facts" not in plan


def test_long_summary_builds_wait_for_the_next_layout(older, monkeypatch):
    # The swap invalidates every summary cursor, so building one far behind while the next
    # layout is copied is thrown away and only slows the migration down.
    from avn_analytics import summaries

    storage, game_id = older
    storage.initialize()
    monkeypatch.setattr(summaries, "REFRESH_ROWS", 10)
    called = []
    for module in summaries.registered():
        monkeypatch.setattr(
            module, "catch_up", lambda *args, name=module.SUMMARY.name, **kw: called.append(name)
        )
    with _connect(storage, game_id) as connection:
        connection.isolation_level = None
        assert analytics._exists(connection, analytics.NEXT)
        far = {m.SUMMARY.name for m in summaries.registered() if m.SUMMARY.behind(connection) > 10}
        assert far  # at least one summary needs a long build
        summaries.catch_up(connection, lambda job: None)
        assert not far & set(called)
        while analytics._exists(connection, analytics.NEXT):
            analytics.step(connection)
        # Swapped in: every summary gets its turn again, on the new table.
        summaries.catch_up(connection, lambda job: None)
        assert set(called) == {m.SUMMARY.name for m in summaries.registered()}
