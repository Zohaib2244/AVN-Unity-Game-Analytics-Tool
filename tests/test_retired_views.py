import shutil
from dataclasses import replace

from parity import HIDE_TEST, build_fixture, make_storage, ranges

from avn_analytics import journeys, materialize, summaries
from avn_analytics.config import Settings, _warn_prepared_mode
from avn_analytics.storage import Storage


def fixture(path):
    storage = make_storage(path)
    game = build_fixture(storage, events_target=600, seed=24)
    return storage, game, ranges()[0][1:]


def test_old_read_mode_uses_facts_and_warns_once(tmp_path, monkeypatch, caplog):
    _warn_prepared_mode.cache_clear()
    monkeypatch.setenv("AVN_ANALYTICS_READ_MODE", "prepared")
    try:
        assert Settings.from_env().analytics_read_mode == "facts"
        assert Settings.from_env().analytics_read_mode == "facts"
        assert "Set AVN_ANALYTICS_READ_MODE=facts in .env before deploying" in caplog.text
        assert caplog.text.count("AVN_ANALYTICS_READ_MODE=prepared was retired") == 1
    finally:
        _warn_prepared_mode.cache_clear()


def test_worker_retires_views_after_summaries_and_invalidates_before_draining(
    tmp_path, monkeypatch
):
    storage, game, _ = fixture(tmp_path)
    path = storage.game_path(game)
    tables = materialize._RETIRED_TABLES
    assert "analytics_view_parts" not in tables and "analytics_view_queue" not in tables
    with storage.connect(path) as db:
        db.execute(
            "CREATE TABLE analytics_views (key TEXT PRIMARY KEY, answer BLOB, "
            "stage TEXT, fingerprint TEXT)"
        )
        db.execute("INSERT INTO analytics_views VALUES ('view', X'01', 'stage', 'fingerprint')")
        for table in tables[:-1]:
            db.execute(
                f"CREATE TABLE {table} (view_key REFERENCES analytics_views(key) ON DELETE CASCADE)"
            )
            db.executemany(f"INSERT INTO {table} VALUES (?)", [("view",)] * 5100)
        db.execute("INSERT INTO analytics_meta VALUES ('lease_owner', 'old-worker')")
        raw = db.execute("SELECT * FROM events ORDER BY event_id").fetchall()

    storage.initialize()
    worker = materialize.Worker(storage)
    revision = worker._control()["revision"]
    with monkeypatch.context() as patch:
        patch.setattr(summaries, "catch_up", lambda *_: True)
        assert worker._work_on(game, revision)
    with storage.connect(path) as db:
        assert db.execute("SELECT fingerprint FROM analytics_views").fetchone()[0] == "fingerprint"

    # End the budget after one committed batch so we can inspect the intermediate state.
    monkeypatch.setattr(materialize, "_RETIRE_SECONDS", 0)
    assert worker._work_on(game, revision)
    with storage.connect(path) as db:
        row = db.execute("SELECT answer, stage, fingerprint FROM analytics_views").fetchone()
        assert tuple(row) == (None, None, None)
        assert db.execute("SELECT count(*) FROM analytics_level_groups").fetchone()[0] == 5100
    assert worker._work_on(game, revision)
    with storage.connect(path) as db:
        assert db.execute("SELECT count(*) FROM analytics_level_groups").fetchone()[0] == 100

    for _ in range(3 * len(tables)):
        worker._work_on(game, revision)
    with storage.connect(path) as db:
        assert not set(tables).intersection(
            row[0] for row in db.execute("SELECT name FROM sqlite_schema")
        )
        assert db.execute("SELECT * FROM events ORDER BY event_id").fetchall() == raw
        assert not materialize.retire_views_step(db)


def test_idle_worker_preserves_the_previous_releases_session_change_log(tmp_path):
    storage, game, _ = fixture(tmp_path)
    path = storage.game_path(game)
    with storage.connect(path) as db:
        # Previous releases query the existing table when their facts are already current.
        before = db.execute("SELECT max(seq) FROM analytics_changes").fetchone()[0]
    assert before > 0

    worker = materialize.Worker(storage)
    revision = worker._control()["revision"]
    for _ in range(10):
        worker._work_on(game, revision)
    with storage.connect(path) as db:
        db.execute("INSERT INTO sessions (session_id, environment) VALUES ('rollback', 'test')")
        db.execute("UPDATE sessions SET environment='production' WHERE session_id='rollback'")
        assert [
            row[0]
            for row in db.execute(
                "SELECT session_id FROM analytics_changes WHERE seq>? ORDER BY seq", (before,)
            )
        ] == ["rollback", "rollback"]


def test_rollback_and_restore_preserve_raw_events_and_the_stored_stop(tmp_path):
    storage, game, days = fixture(tmp_path / "game")
    expected = journeys.level_progress(storage, game, *days, HIDE_TEST)
    materialize.set_desired(storage, "stopped", "admin")
    with storage.connect(storage.game_path(game)) as db:
        raw = db.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    for mode in ("legacy", "facts"):
        version = Storage(replace(storage.settings, analytics_read_mode=mode))
        assert journeys.level_progress(version, game, *days, HIDE_TEST) == expected
    restored_path = tmp_path / "restored"
    shutil.copytree(storage.root, restored_path)
    restored = make_storage(restored_path)
    assert materialize.describe(restored)["desired"] == "stopped"
    assert journeys.level_progress(restored, game, *days, HIDE_TEST) == expected
    with restored.connect(restored.game_path(game)) as db:
        assert db.execute("SELECT * FROM events ORDER BY event_id").fetchall() == raw
