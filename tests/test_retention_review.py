from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_retention import NOW, OLD, install, refresh, step

from avn_analytics import analytics, archive_rebuild, db_health, insights, level_rows, materialize
from avn_analytics import storage as storage_module
from avn_analytics.models import Batch, GameCreate, timestamp
from avn_analytics.storage import Storage


def send_at(storage, game_id, monkeypatch, moment, name, player="p1"):
    monkeypatch.setattr(storage_module, "timestamp", lambda m=None: timestamp(m or moment))
    batch = Batch.model_validate(
        {
            "events": [
                {
                    "event_id": str(uuid4()),
                    "device_id": player,
                    "session_id": f"{player}-{moment:%j}",
                    "client_ts": moment,
                    "name": name,
                    "app_version": "3",
                    "build": "4",
                    "platform": "android",
                    "params": {},
                }
            ]
        }
    )
    assert storage.ingest(game_id, batch, country="US")["accepted"] == 1


def test_lifetime_fallback_refuses_incomplete_returning_player_history(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "r").mkdir()
    archived, a_id, _ = install(tmp_path / "a")
    reference, r_id, _ = install(tmp_path / "r", days=0, directory=False)
    recent = NOW - timedelta(days=3)
    for storage, gid in ((archived, a_id), (reference, r_id)):
        send_at(storage, gid, monkeypatch, OLD, "session_start")
        send_at(storage, gid, monkeypatch, recent, "session_start")
        send_at(storage, gid, monkeypatch, recent + timedelta(days=1), "session_start")
        refresh(storage, gid)
    while step(archived, a_id):
        pass
    start = (recent - timedelta(days=1)).date().isoformat() + "T00:00:00+00:00"
    end = NOW.date().isoformat() + "T00:00:00+00:00"
    out = {}
    for offset in (0, 330):
        a = insights.retention(archived, a_id, start, end, {}, offset)
        r = insights.retention(reference, r_id, start, end, {}, offset)
        out[offset] = (a, r)
    # whole-hour offset uses kept rows: same as reference
    assert out[0][0] == out[0][1]
    assert out[330][1]["cohorts"] != out[330][0].get("cohorts")
    assert not out[330][0]["available"]
    assert out[330][0]["history_from"] == timestamp(recent)


def _archived_game(tmp_path, monkeypatch):
    storage, gid, folder = install(tmp_path)
    send_at(storage, gid, monkeypatch, OLD, "session_start")
    send_at(storage, gid, monkeypatch, NOW, "session_start")
    refresh(storage, gid)
    while step(storage, gid):
        pass
    return storage, gid


def test_layout_bump_is_contained_to_the_archived_game(tmp_path, monkeypatch):
    storage, gid = _archived_game(tmp_path, monkeypatch)
    other = storage.register_game(
        GameCreate(name="Other", bundle_id="com.example.other", platform="android")
    )["id"]
    send_at(storage, other, monkeypatch, NOW, "session_start")
    monkeypatch.setattr(analytics, "SCHEMA_VERSION", analytics.SCHEMA_VERSION + 1)
    fresh = Storage(storage.settings)
    fresh.initialize()
    health = {game["id"]: game for game in db_health.describe(fresh, NOW)["games"]}
    assert "full-history restore" in health[gid]["retention"]["problems"]["facts_layout"]
    assert "problems" not in health[other]["retention"]
    with fresh.connect(fresh.game_path(other)) as connection:
        assert analytics.migrating(connection)
    with fresh.connect(fresh.game_path(gid)) as connection:
        assert not analytics.migrating(connection) and analytics.facts_ready(connection)


def test_summary_version_rebuilds_from_retained_history(tmp_path, monkeypatch):
    storage, gid = _archived_game(tmp_path, monkeypatch)
    start, end = "2026-01-01T00:00:00+00:00", "2026-03-04T00:00:00+00:00"
    expected = level_rows.dashboard(storage, gid, start, end, {}, "all", {}, level=None)
    bumped = replace(level_rows.SUMMARY, version=999)
    monkeypatch.setattr(level_rows, "SUMMARY", bumped)
    worker = materialize.Worker(storage, identity="probe", clock=lambda: NOW)
    from avn_analytics import history

    with pytest.raises(history.Unavailable) as raised:
        level_rows.dashboard(storage, gid, start, end, {}, "all", {}, level=None)
    assert raised.value.answer["state"] == "catching_up"
    for _ in range(20):
        worker.tick()
        with storage.connect(storage.game_path(gid)) as connection:
            complete = bumped.current(connection) is not None and not archive_rebuild.active(
                connection
            )
        if complete:
            break
    assert complete and not worker.failing
    assert level_rows.dashboard(storage, gid, start, end, {}, "all", {}, level=None) == expected


def _send_full(
    storage,
    gid,
    monkeypatch,
    received,
    client,
    name,
    params,
    version="3",
    country="US",
    player="p1",
    session="s1",
):
    monkeypatch.setattr(storage_module, "timestamp", lambda m=None: timestamp(m or received))
    batch = Batch.model_validate(
        {
            "events": [
                {
                    "event_id": str(uuid4()),
                    "device_id": player,
                    "session_id": session,
                    "client_ts": client,
                    "name": name,
                    "app_version": version,
                    "build": "4",
                    "platform": "android",
                    "params": params,
                }
            ]
        }
    )
    assert storage.ingest(gid, batch, country=country)["accepted"] == 1


@pytest.mark.parametrize(
    "filters",
    [
        {},
        {"app_versions": ["3"]},
        {"countries": ["US"]},
        {"app_versions": ["5"]},
        {"exclude_countries": ["DE"]},
    ],
)
def test_levels_tail_with_filters(tmp_path, monkeypatch, filters):
    (tmp_path / "a").mkdir()
    (tmp_path / "r").mkdir()
    a, aid, _ = install(tmp_path / "a")
    r, rid, _ = install(tmp_path / "r", days=0, directory=False)
    base = OLD
    for s, g in ((a, aid), (r, rid)):
        _send_full(s, g, monkeypatch, OLD, base, "session_start", {})
        _send_full(
            s,
            g,
            monkeypatch,
            OLD,
            base + timedelta(seconds=5),
            "LEVEL_ANALYSIS",
            {"STATE": "Started", "LEVEL_NUMBER": 1},
        )
        _send_full(
            s,
            g,
            monkeypatch,
            OLD,
            base + timedelta(seconds=9),
            "LEVEL_ANALYSIS",
            {"STATE": "Failed", "LEVEL_NUMBER": 1},
            version="5",
            country="DE",
        )
        refresh(s, g)
    while step(a, aid):
        pass
    for s, g in ((a, aid), (r, rid)):
        _send_full(
            s,
            g,
            monkeypatch,
            NOW,
            base + timedelta(seconds=20),
            "LEVEL_ANALYSIS",
            {"STATE": "Completed", "LEVEL_NUMBER": 1},
            version="5",
        )
        _send_full(
            s,
            g,
            monkeypatch,
            NOW,
            base + timedelta(seconds=30),
            "session_end",
            {"end_reason": "quit"},
        )
    S, E = "2026-01-08T00:00:00+00:00", "2026-01-09T00:00:00+00:00"
    for _ in range(2):
        with monkeypatch.context() as context:
            context.setattr(level_rows, "MAX_BEHIND", 1)
            got = level_rows.dashboard(a, aid, S, E, filters, "all", {}, level=None)
        ref = level_rows.dashboard(r, rid, S, E, filters, "all", {}, level=None)
        assert got == ref
        refresh(a, aid)
        refresh(r, rid)


@pytest.mark.parametrize("offset", [0, 330])
def test_players_and_sessions_after_archive(tmp_path, monkeypatch, offset):
    from avn_analytics import session_report

    (tmp_path / "a").mkdir()
    (tmp_path / "r").mkdir()
    a, aid, _ = install(tmp_path / "a")
    r, rid, _ = install(tmp_path / "r", days=0, directory=False)
    for s, g in ((a, aid), (r, rid)):
        _send_full(s, g, monkeypatch, OLD, OLD, "session_start", {})
        _send_full(s, g, monkeypatch, OLD, OLD + timedelta(seconds=40), "tap", {"x": 1})
        _send_full(
            s,
            g,
            monkeypatch,
            OLD,
            OLD + timedelta(seconds=5),
            "tap",
            {"x": 1},
            player="p2",
            session="s2",
        )
        refresh(s, g)
    while step(a, aid):
        pass
    for s, g in ((a, aid), (r, rid)):
        _send_full(
            s,
            g,
            monkeypatch,
            NOW,
            OLD + timedelta(seconds=90),
            "session_end",
            {"end_reason": "quit"},
        )
    S, E = "2026-01-08T00:00:00+00:00", "2026-01-09T00:00:00+00:00"
    for _ in range(2):
        assert insights.player_table(a, aid, S, E, {}) == insights.player_table(r, rid, S, E, {})
        assert session_report.report(a, aid, S, E, {}, offset) == session_report.report(
            r, rid, S, E, {}, offset
        )
        # Overview playtime adds kept sessions to the replayed ones: an archived game replays
        # kept sessions too, so they must not be counted twice.
        kept_side = insights.summary(a, aid, S, E, {}, offset)["playtime"]
        assert kept_side == insights.summary(r, rid, S, E, {}, offset)["playtime"]
        assert kept_side["sessions"] == 2
        refresh(a, aid)
        refresh(r, rid)


def test_rebuild_new_summary_and_contain_missing_archive(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from avn_analytics import summaries

    storage, gid = _archived_game(tmp_path, monkeypatch)

    def add(connection, low, high):
        connection.execute(
            "INSERT INTO probe_archive_summary SELECT id FROM analytics_facts WHERE id>? AND id<=?",
            (low, high),
        )

    added = summaries.Summary(
        "probe_archive",
        1,
        ("probe_archive_summary",),
        "CREATE TABLE probe_archive_summary(id INTEGER PRIMARY KEY);",
        add,
    )
    modules = summaries.registered()
    called = []
    after = SimpleNamespace(
        SUMMARY=modules[0].SUMMARY, catch_up=lambda *a, **k: called.append(True)
    )
    monkeypatch.setattr(
        summaries,
        "registered",
        lambda: (SimpleNamespace(SUMMARY=added, catch_up=added.catch_up), after, *modules[1:]),
    )
    monkeypatch.setattr(summaries, "_turn", 0)
    worker = materialize.Worker(storage, identity="rebuild-new-summary", clock=lambda: NOW)
    marker = storage.settings.data_dir.parent / "archive" / ".avn-archive"
    marker.unlink()
    worker.tick()
    assert called
    health = db_health.describe(storage, NOW)["games"][0]["retention"]["problems"]
    assert "archived events" in health["probe_archive"]
    assert "marker" in health["summary_rebuild"]
    marker.touch()
    for _ in range(12):
        worker.tick()
        with storage.connect(storage.game_path(gid)) as connection:
            if added.current(connection) is not None:
                assert [
                    row[0]
                    for row in connection.execute(
                        "SELECT id FROM probe_archive_summary ORDER BY id"
                    )
                ] == [1, 2]
                break
    else:
        pytest.fail("new summary did not rebuild")


def test_live_range_limits_legacy_scans_and_partial_days(tmp_path, monkeypatch):
    from avn_analytics import event_days, history

    storage, gid = _archived_game(tmp_path, monkeypatch)
    start, end = timestamp(OLD + timedelta(hours=1)), timestamp(NOW + timedelta(days=1))
    first = timestamp(OLD - timedelta(hours=1))
    with storage.connect(storage.game_path(gid)) as connection:

        def read():
            table = event_days.scoped(
                storage, connection, insights.FACTS, first, end, {}, ["session_start"]
            )
            assert table
            return {"count": connection.execute(f"SELECT sum(events) FROM {table}").fetchone()[0]}

        notice = history.answer(read)
        assert notice["count"] == 1
        assert notice["history_from"] == timestamp(NOW)

    legacy = Storage(replace(storage.settings, analytics_read_mode="legacy"))
    result = history.answer(lambda: insights.player_table(legacy, gid, first, end, {}))
    assert result["history_from"] == timestamp(NOW)
    assert not insights.retention(legacy, gid, start, end, {})["available"]
    segment = {"segments": [{"event": "session_start"}]}
    denied = history.answer(lambda: insights.player_table(legacy, gid, first, end, segment))
    assert "segment" in denied["reason"]


def test_bounded_tool_uses_first_complete_live_day(tmp_path):
    from avn_analytics import bounded

    storage, _, _ = install(tmp_path)
    defaults = {"start": "2026-02-01", "end": "2026-03-06"}
    live = timestamp(NOW)
    args = bounded.answer(
        storage.settings,
        "run_funnel",
        {},
        defaults,
        lambda args: args,
        history_bounds=(live, live),
    )
    assert args["start"] == "2026-03-04"
    assert args["history_from"] == live and args["range_cut"]["used"]["end"] == defaults["end"]
    old = bounded.answer(
        storage.settings,
        "run_funnel",
        {"end": "2026-02-20"},
        defaults,
        lambda args: pytest.fail("A wholly archived range reached the reader"),
        history_bounds=(live, live),
    )
    assert not old["available"]


def test_replay_compacts_and_dedup_expires_without_losing_old_sessions(tmp_path, monkeypatch):
    from avn_analytics import retention, session_report

    storage, gid = _archived_game(tmp_path, monkeypatch)
    # Keys expire 90 days after they were written (at deletion, NOW).
    cutoff = NOW + timedelta(days=91)
    send_at(storage, gid, monkeypatch, cutoff, "session_start", player="new")
    start, end = timestamp(OLD - timedelta(hours=1)), timestamp(OLD + timedelta(days=1))
    before = session_report.report(storage, gid, start, end, {})
    assert retention.maintenance(storage, gid, cutoff, 45)
    assert retention.maintenance(storage, gid, cutoff, 45)
    with storage.connect(storage.game_path(gid)) as connection:
        assert connection.execute("SELECT count(*) FROM retention_events").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM retention_session_facts").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM retention_packed_sessions").fetchone()[0]
    assert session_report.report(storage, gid, start, end, {}) == before


def test_middle_window_checks_identity_and_final_window_reverifies(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from avn_analytics import event_archive, retention

    storage, gid, directory = install(tmp_path)
    for n in range(3):
        _send_full(storage, gid, monkeypatch, OLD, OLD + timedelta(seconds=n), "tap", {})
    send_at(storage, gid, monkeypatch, NOW, "session_start")
    refresh(storage, gid)
    assert step(storage, gid, limit=1)
    with storage.connect(storage.game_path(gid)) as connection:
        part = retention._pending(connection)
        assert part["verified_at"] and part["verified_bytes"] > 0
    original = event_archive.call
    responses = []

    @contextmanager
    def inspect(*args, **kwargs):
        import io
        import json

        with original(*args, **kwargs) as result:
            text = result.read()
            if args[1] == "prepare":
                responses.append(json.loads(text))
            yield io.StringIO(text)

    monkeypatch.setattr(event_archive, "call", inspect)
    assert step(storage, gid, limit=1)
    assert responses == [{"unchanged": True}]
    assert step(storage, gid, limit=1)
    assert len(responses[1]["proof"]["hashes"]) == 3
    assert next(directory.rglob("*.parquet")).stat().st_size == part["verified_bytes"]


def test_read_budget_timeout_and_damaged_part_have_distinct_status(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from avn_analytics import event_archive, readbudget

    storage, gid = _archived_game(tmp_path, monkeypatch)
    # Exports have no request budget; their archive reads get READ_SECONDS_WITHOUT_BUDGET.
    assert not readbudget.is_read({"method": "GET", "path": f"/v1/games/{gid}/export"})
    start, end = timestamp(OLD - timedelta(hours=1)), timestamp(NOW + timedelta(days=1))
    original = event_archive.call

    @contextmanager
    def deadline(*args, **kwargs):
        if args[1] == "read":
            assert kwargs["seconds"] is None
            raise event_archive.ArchiveTimeout("simulated read budget deadline")
        with original(*args, **kwargs) as result:
            yield result

    with monkeypatch.context() as remote:
        remote.setattr(event_archive, "call", deadline)
        timed = insights.journey(storage, gid, "p1", start, end)
    assert len(timed["events"]) == 1 and timed["archive_note"] == event_archive.TIMEOUT_NOTE
    part = next((tmp_path / "archive").rglob("*.parquet"))
    part.write_bytes(b"no longer parquet")
    damaged = insights.journey(storage, gid, "p1", start, end)
    assert len(damaged["events"]) == 1 and damaged["archive_note"] == event_archive.DAMAGED_NOTE
    assert "damaged_part" in db_health.describe(storage, NOW)["games"][0]["retention"]["problems"]


def test_uncommitted_retention_plan_replans_and_owner_can_discard(tmp_path, monkeypatch, capsys):
    from avn_analytics import retention, storage_report

    storage, gid, _ = install(tmp_path)
    send_at(storage, gid, monkeypatch, OLD, "session_start")
    eligible = NOW - timedelta(days=47)
    send_at(storage, gid, monkeypatch, eligible, "tap")
    send_at(storage, gid, monkeypatch, NOW, "tap")
    refresh(storage, gid)
    with storage.connect(storage.game_path(gid)) as connection:
        month, records = retention._candidates(connection, timestamp(NOW - timedelta(days=45)), 3)
        retention._register(connection, retention._plan(month, records))
    monkeypatch.setenv("AVN_DATA_DIR", str(storage.root))
    assert storage_report.main(["--game", gid, "--discard-retention-plan", "--yes"]) == 0
    assert '"discarded_retention_plan": true' in capsys.readouterr().out
    with storage.connect(storage.game_path(gid)) as connection:
        retention._register(connection, retention._plan(month, records))
    retention.set_override(storage, gid, 50)
    assert step(storage, gid)
    with storage.connect(storage.game_path(gid)) as connection:
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM retention_parts").fetchone()[0] == 1


def test_registry_contention_yields_retention_turn(tmp_path, monkeypatch):
    import sqlite3

    from avn_analytics import retention

    storage, gid, _ = install(tmp_path)

    def busy(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(retention, "override", busy)
    assert retention.step(storage, gid, NOW, interrupt=lambda: False) == (False, 32)
    monkeypatch.setattr(retention, "_record", busy)
    assert retention.step(storage, gid, NOW, interrupt=lambda: False, keep_days=0) == (False, 32)


def test_incremental_vacuum_leaves_small_freelist_for_reuse(tmp_path):
    from avn_analytics import retention, storage_report

    storage, gid, _ = install(tmp_path)
    path = storage.game_path(gid)
    storage_report.enable_incremental_vacuum(path)
    with storage.connect(path) as connection:
        connection.execute("CREATE TABLE vac_test (payload)")
        connection.execute("INSERT INTO vac_test VALUES (zeroblob(20000))")
        connection.execute("DROP TABLE vac_test")
        free = connection.execute("PRAGMA freelist_count").fetchone()[0]
        assert 0 < free < 64
        assert not retention._vacuum_step(connection)
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] == free


def test_archive_health_probe_cached_for_sixty_seconds(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from avn_analytics import event_archive, retention

    storage, _, _ = install(tmp_path)
    seen = []
    now = 0

    @contextmanager
    def probe(*args, **kwargs):
        seen.append(1)
        yield

    monkeypatch.setattr(event_archive, "call", probe)
    monkeypatch.setattr(retention.time, "monotonic", lambda: now)
    assert retention.directory_problem(storage) is None
    now = 59
    assert retention.directory_problem(storage) is None
    assert seen == [1]
    now = 60
    assert retention.directory_problem(storage) is None
    assert seen == [1, 1]


def test_vacuum_refuses_to_report_success_without_restoring_wal(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from avn_analytics import storage_report

    values = {
        "PRAGMA auto_vacuum": iter([(0,), (2,)]),
        "PRAGMA journal_mode=DELETE": iter([("delete",)]),
        "PRAGMA journal_mode=WAL": iter([("delete",)]),
        "PRAGMA wal_checkpoint(TRUNCATE)": iter([(0, 0, 0)]),
    }

    def execute(sql):
        return SimpleNamespace(fetchone=lambda: next(values[sql]))

    monkeypatch.setattr(
        storage_report, "_connect", lambda _: SimpleNamespace(execute=execute, close=lambda: None)
    )
    with pytest.raises(RuntimeError, match="did not restore WAL"):
        storage_report.enable_incremental_vacuum(tmp_path / "unused.sqlite")


def test_forward_clock_jump_does_not_retire_recent_events(tmp_path, monkeypatch):
    from avn_analytics import retention

    storage, gid, _ = install(tmp_path)
    send_at(storage, gid, monkeypatch, OLD, "session_start")
    send_at(storage, gid, monkeypatch, NOW - timedelta(days=30), "session_start")
    refresh(storage, gid)
    assert not retention.step(storage, gid, NOW + timedelta(days=100), interrupt=lambda: False)[0]
    send_at(storage, gid, monkeypatch, NOW, "session_start")
    refresh(storage, gid)
    assert retention.step(storage, gid, NOW, interrupt=lambda: False)[0]
    with storage.connect(storage.game_path(gid)) as connection:
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == 2


def test_growth_and_arrival_baseline_include_retired_history(tmp_path, monkeypatch):
    storage, gid, _ = install(tmp_path)
    one_day_ago = NOW - timedelta(days=1)
    send_at(storage, gid, monkeypatch, OLD, "session_start")
    send_at(storage, gid, monkeypatch, one_day_ago, "session_start")
    refresh(storage, gid)
    assert step(storage, gid)
    with storage.connect(storage.game_path(gid)) as connection:
        measured = db_health._measure(connection, NOW.date())
    assert measured[5] == pytest.approx(1 / 7)
    assert measured[6] == timestamp(one_day_ago)
    assert (
        db_health._growth(
            [
                {"date": "2026-03-02", "bytes": 1000, "used_bytes": 900},
                {"date": "2026-03-03", "bytes": 1000, "used_bytes": 800},
            ]
        )
        == -100
    )


def test_game_settings_keeps_total_during_event_catalog_rebuild(tmp_path, monkeypatch):
    from avn_analytics import event_stats

    storage, gid = _archived_game(tmp_path, monkeypatch)
    assert storage.game_details(gid)["event_names"] == 1
    monkeypatch.setattr(event_stats, "SUMMARY", replace(event_stats.SUMMARY, version=999))
    detail = storage.game_details(gid)
    assert detail["events"] == 2
    assert detail["event_names"] is None
    assert detail["first_event"] == timestamp(OLD)
