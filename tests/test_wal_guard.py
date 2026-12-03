"""WAL checkpoints, worker rests and deadlines for SQLite and Python reads."""

import asyncio
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from parity import make_storage
from test_backend import TOKEN
from test_readbudget import FOREVER
from test_worker import _game, _ingest

from avn_analytics import (
    db_health,
    longreads,
    materialize,
    parallel_levels,
    readbudget,
    stories,
    walguard,
)
from avn_analytics.api import _NutBotResponse, create_app
from avn_analytics.auth import Principal
from avn_analytics.config import Settings
from avn_analytics.models import timestamp
from avn_analytics.nutbot import Run
from avn_analytics.nutbot_acp import Turn


def hold_snapshot(path):
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return reader


def test_a_blocked_checkpoint_preserves_ingest_and_retries_after_the_reader_closes(
    tmp_path, monkeypatch, caplog
):
    storage = make_storage(tmp_path)
    game_id = _game(storage, "guarded")
    path = storage.game_path(game_id)
    now = 1000
    guard = walguard.Guard(storage, clock=lambda: now)
    guard.note_job(path, "preparing levels")
    monkeypatch.setattr(walguard, "BUSY_MS", 10)

    with closing(sqlite3.connect(path)) as keeper:
        keeper.execute("SELECT count(*) FROM sqlite_master").fetchone()
        _ingest(storage, game_id, 200, 1)
        assert guard.between_turns([path]) == {}

        with closing(hold_snapshot(path)):
            _ingest(storage, game_id, 200, 2)
            now += storage.settings.wal_checkpoint_seconds
            busy, pages, checkpointed = guard.between_turns([path])[path]
            assert busy == 1 and pages >= checkpointed and pages > 0
            assert "busy=1" in caplog.text and "log pages=" in caplog.text
            assert "last worker job=preparing levels" in caplog.text
            assert walguard.wal_bytes(path) > 0
            before = keeper.execute("SELECT count(*) FROM events").fetchone()[0]
            _ingest(storage, game_id, 200, 3)
            after = keeper.execute("SELECT count(*) FROM events").fetchone()[0]
            assert after > before
            assert guard.between_turns([path]) == {}

        now += walguard.RETRY_SECONDS
        assert guard.between_turns([path])[path][0] == 0
        assert walguard.wal_bytes(path) == 0
        assert keeper.execute("SELECT count(*) FROM events").fetchone()[0] == after


def test_a_large_wal_is_due_before_the_period(tmp_path):
    guard = walguard.Guard(make_storage(tmp_path, wal_checkpoint_mb=1))
    path = tmp_path / "large.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE test (value)")
        connection.execute("INSERT INTO test VALUES (zeroblob(2000000))")
        connection.commit()
        assert guard.between_turns([path])[path][0] == 0
        assert walguard.wal_bytes(path) == 0


def test_a_large_log_behind_a_reader_never_holds_the_write_lock(tmp_path, monkeypatch):
    """RESTART holds the write lock while it waits and copies, so it runs only when few frames
    are left; PASSIVE copies the rest without blocking ingest (sqlite timeout of a few s)."""
    monkeypatch.setattr(walguard, "RESTART_PAGES", 10)
    monkeypatch.setattr(walguard, "BUSY_MS", 1000)
    path = tmp_path / "large.sqlite3"
    with closing(sqlite3.connect(path, isolation_level=None)) as setup:
        setup.execute("PRAGMA journal_mode=WAL")
        setup.execute("PRAGMA wal_autocheckpoint=0")
        setup.execute("CREATE TABLE test (value)")
    guard = walguard.Guard(make_storage(tmp_path / "data"))
    with closing(hold_snapshot(path)):  # copying stops at this reader's snapshot
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO test VALUES (zeroblob(400000))")  # about 100 pages
            writer.commit()
        results = []
        running = threading.Thread(target=lambda: results.append(guard.run(path)))
        running.start()
        time.sleep(0.2)  # well inside the old RESTART's busy wait
        with closing(sqlite3.connect(path, timeout=0.05)) as writer:
            writer.execute("INSERT INTO test VALUES (1)")  # ingest is never locked out
            writer.commit()
        running.join(5)
        busy, pages, checkpointed = results[0]
        assert busy == 1 and pages - checkpointed > walguard.RESTART_PAGES
    assert guard.run(path)[0] == 0  # with the reader gone, PASSIVE copies it all, then TRUNCATE
    assert walguard.wal_bytes(path) == 0


def test_a_blocked_database_is_tried_less_often_until_it_gets_through(tmp_path, monkeypatch):
    now = 0.0
    guard = walguard.Guard(make_storage(tmp_path), clock=lambda: now)
    path = tmp_path / "blocked.sqlite3"
    sqlite3.connect(path).close()
    results = iter([(1, 9, 0)] * 6 + [(0, 0, 0), (1, 9, 0)])
    monkeypatch.setattr(walguard, "checkpoint", lambda _: next(results))
    assert guard.between_turns([path]) == {}  # first look
    now += guard.storage.settings.wal_checkpoint_seconds
    waits = []
    for _ in range(7):
        assert path in guard.between_turns([path])
        waited = 0.0
        while not guard.due(path):
            now += 1
            waited += 1
        waits.append(waited)
    assert waits[:6] == [5, 10, 20, 40, 60, 60]  # blocked six times, then it got through
    assert waits[6] >= guard.storage.settings.wal_checkpoint_seconds - 1
    assert guard.between_turns([path])[path][0] == 1
    assert guard._blocked[path] == walguard.RETRY_SECONDS  # a success starts the waits over


def test_worker_rests_between_turns_and_checks_games_and_registry(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game_id = _game(storage, "turns")
    worker = materialize.Worker(storage)
    steps = []

    def work(_):
        steps.append("work")
        return True

    def checkpoint(paths):
        assert set(paths) == {storage.game_path(game_id), storage.root / "registry.sqlite3"}
        steps.append("checkpoint")

    monkeypatch.setattr(worker, "_work", work)
    monkeypatch.setattr(worker._stopping, "wait", lambda seconds: steps.append(seconds))
    monkeypatch.setattr(worker._wal, "between_turns", checkpoint)
    assert worker.tick()
    assert worker.tick()
    assert steps == ["work", 0.1, "checkpoint", "work", 0.1, "checkpoint"]


def test_an_audit_cut_off_by_the_snapshot_cap_is_skipped_and_the_turn_goes_on(
    tmp_path, monkeypatch, caplog
):
    storage = make_storage(tmp_path, worker_snapshot_seconds=1)
    game_id = _game(storage, "audited")
    worker = materialize.Worker(storage)
    audits, caught_up = [], []

    def slow_audit(connection):
        audits.append(time.monotonic())
        connection.execute(FOREVER).fetchone()

    def catch_up(connection, job):
        caught_up.append(True)
        return True

    monkeypatch.setattr(worker, "_facts_turn", lambda *_: False)
    monkeypatch.setattr(materialize.analytics, "audit", slow_audit)
    monkeypatch.setattr(materialize.summaries, "catch_up", catch_up)
    monkeypatch.setattr(worker, "_between_turns", lambda worked: None)
    assert worker.tick()  # the summaries still ran this turn
    assert caught_up == [True] and len(audits) == 1
    assert game_id not in worker.failing and game_id not in worker._backoff
    assert "facts audit took longer than AVN_WORKER_SNAPSHOT_SECONDS" in caplog.text
    assert worker.tick() and len(audits) == 1  # not again before AUDIT_SECONDS
    worker._audited[game_id] -= materialize.AUDIT_SECONDS + 1
    assert worker.tick() and len(audits) == 2


def test_the_worker_records_a_truncated_checkpoint_for_the_status_page(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    game_id = _game(storage, "recorded")
    path = storage.game_path(game_id)
    at = datetime(2026, 1, 22, 1, tzinfo=UTC)
    worker = materialize.Worker(storage, clock=lambda: at)
    now = 0
    worker._wal.clock = lambda: now
    monkeypatch.setattr(walguard, "BUSY_MS", 10)

    def last_checkpoint():
        return db_health.describe(storage, at)["games"][0]["last_full_checkpoint_at"]

    with closing(sqlite3.connect(path)) as keeper:
        keeper.execute("SELECT count(*) FROM sqlite_master").fetchone()
        worker._between_turns(False)  # first look: nothing is due yet
        _ingest(storage, game_id, 50, 1)
        with closing(hold_snapshot(path)):
            _ingest(storage, game_id, 50, 2)
            now += storage.settings.wal_checkpoint_seconds
            worker._between_turns(False)
            assert walguard.wal_bytes(path) > 0
            assert last_checkpoint() is None  # blocked: nothing recorded
        now += walguard.RETRY_SECONDS
        worker._between_turns(False)
        assert walguard.wal_bytes(path) == 0
        assert last_checkpoint() == timestamp(at)


def make_run(nutbot):
    run = Run(
        token="t1",
        principal=Principal("local", "Local admin", True, "local"),
        game_id="g",
        workspace_id=None,
        can_write=False,
        defaults={},
    )
    nutbot.runs[run.token] = run
    return run


TOOL_CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "get_context", "arguments": {}},
}


def slow_loop():
    for _ in range(500):
        time.sleep(0.002)
        readbudget.check()
    return {"finished": True}


def assert_tool_timed_out(body):
    result = body["result"]
    assert result["isError"]
    assert readbudget.TIMEOUT in result["content"][0]["text"]


def test_a_nutbot_mcp_tool_stops_at_its_read_budget(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN, read_deadline_seconds=0.05)
    with TestClient(create_app(settings, admin=True), client=("127.0.0.1", 50000)) as admin:
        nutbot = admin.app.state.nutbot
        run = make_run(nutbot)
        monkeypatch.setattr(nutbot, "tool_get_context", lambda *_: slow_loop())
        response = admin.post(
            "/nutbot/mcp", json=TOOL_CALL, headers={"Authorization": f"Bearer {run.token}"}
        )
        assert response.status_code == 200
        assert_tool_timed_out(response.json())
        assert not run.ended.is_set()


@pytest.mark.parametrize("tool", ["get_context", "propose_report", "save_funnel"])
def test_a_budget_spent_after_a_writing_tool_does_not_report_its_change_as_failed(
    tmp_path, monkeypatch, tool
):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN, read_deadline_seconds=60)
    with TestClient(create_app(settings, admin=True), client=("127.0.0.1", 50000)) as admin:
        nutbot = admin.app.state.nutbot
        run = make_run(nutbot)
        changes = []

        def handler(*_):
            changes.append(tool)  # the card or saved funnel now exists
            readbudget.current().abandoned.set()  # and the budget runs out right after
            return {"ok": True}

        monkeypatch.setattr(nutbot, f"tool_{tool}", handler)
        call = {**TOOL_CALL, "params": {"name": tool, "arguments": {}}}
        response = admin.post(
            "/nutbot/mcp", json=call, headers={"Authorization": f"Bearer {run.token}"}
        )
        result = response.json()["result"]
        assert changes == [tool]
        if tool == "get_context":
            assert_tool_timed_out(response.json())  # a read past its budget still stops
        else:
            assert not result.get("isError") and '"ok": true' in result["content"][0]["text"]


@pytest.mark.parametrize("finish_early", [False, True])
def test_ending_an_answer_stops_its_inflight_tool(tmp_path, monkeypatch, finish_early):
    settings = Settings(
        data_dir=tmp_path,
        admin_token=TOKEN,
        read_deadline_seconds=0,
        nutbot_run_seconds=1 if finish_early else 0.1,
    )
    with TestClient(create_app(settings, admin=True)) as admin:
        nutbot = admin.app.state.nutbot
        run = make_run(nutbot)
        entered = threading.Event()
        calls = []

        def tool(*_):
            entered.set()
            return slow_loop()

        async def harness_run(_spec, _turn, queue, _log):
            calls.append(asyncio.create_task(asyncio.to_thread(nutbot.mcp, run.token, TOOL_CALL)))
            if finish_early:
                assert await asyncio.to_thread(entered.wait, 1)
                queue.put_nowait(None)
            else:
                await asyncio.sleep(5)

        async def no_notices(_spec):
            return []

        monkeypatch.setattr(nutbot.harness, "run", harness_run)
        monkeypatch.setattr(nutbot, "_limit_notices", no_notices)
        monkeypatch.setattr(nutbot, "tool_get_context", tool)
        monkeypatch.setattr(nutbot.chats, "add_assistant", lambda *_: None)
        monkeypatch.setattr(nutbot.chats, "set_agent_session", lambda *_: None)

        async def answer():
            prep = {
                "run": run,
                "spec": SimpleNamespace(id="fake"),
                "chat": {"id": "c", "title": "Chat"},
                "turn": Turn(run.token, "", "", ""),
            }
            events = [event async for event in nutbot.stream(prep)]
            assert any(event["type"] == "error" for event in events) is not finish_early
            assert run.ended.is_set() and run.token not in nutbot.runs
            assert entered.is_set()
            status, body = await asyncio.wait_for(calls[0], 2)
            assert status == 200
            assert_tool_timed_out(body)

        asyncio.run(answer())


def test_nutbot_response_closes_its_stream_if_the_client_stops_receiving():
    closed = False

    async def stream():
        nonlocal closed
        try:
            yield "answer"
        finally:
            closed = True

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client disconnected")

    response = _NutBotResponse(stream())
    with pytest.raises(OSError):
        asyncio.run(response.stream_response(send))
    assert closed


def test_python_story_replay_stops_after_the_budget_is_spent():
    budget = readbudget.Budget(0)
    processed = 0

    class Event(dict):
        def get(self, key, default=None):
            nonlocal processed
            if key == "session_id":
                processed += 1
                if processed == 12:
                    budget.abandoned.set()
            return super().get(key, default)

    row = Event(name="e", params={}, client_ts="2026-10-01T10:00:00Z", session_id="s")
    with readbudget.use(budget), pytest.raises(HTTPException) as caught:
        stories.story([row] * 2000, stories.Labeler())
    assert caught.value.status_code == 504
    assert 12 <= processed <= 12 + readbudget.TICK_EVERY


@pytest.mark.parametrize("deadline", [False, True])
def test_parallel_reads_stop_in_the_child_process(tmp_path, deadline):
    storage = make_storage(tmp_path, scan_processes=2)
    parallel_levels.warm(storage)
    path = tmp_path / "scratch.sqlite3"
    task = (storage.settings, str(path), FOREVER, (), "player_functions")
    with (
        readbudget.use(readbudget.Budget(0.2 if deadline else 0)),
        parallel_levels._executor(2) as pool,
    ):
        with parallel_levels._read_scope() as scope:
            future = pool.submit(parallel_levels._partition, task, scope)
            if deadline:
                with pytest.raises(HTTPException) as caught:
                    future.result(timeout=2)
            else:
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.05)
        if not deadline:
            with pytest.raises(HTTPException) as caught:
                future.result(timeout=2)
    assert caught.value.status_code == 504


@pytest.mark.parametrize("origin", ["nutbot get_context", ""])
def test_an_open_connection_warns_once_with_its_origin(tmp_path, caplog, monkeypatch, origin):
    storage = make_storage(tmp_path, long_read_seconds=0.02)
    logged = threading.Event()
    log = longreads._log

    def signal(entry, now):
        log(entry, now)
        if entry.path == "scratch.sqlite3":
            logged.set()

    monkeypatch.setattr(longreads, "_log", signal)
    with readbudget.use(None, origin), storage.connect(tmp_path / "scratch.sqlite3"):
        assert logged.wait(2)  # it warns even though the caller has not closed the connection
    messages = [r.getMessage() for r in caplog.records if "scratch.sqlite3" in r.getMessage()]
    assert len(messages) == 1
    assert (origin or "test_wal_guard.py") in messages[0]
