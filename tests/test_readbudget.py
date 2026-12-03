"""A dashboard read stops once nobody is waiting for it, and never runs longer than its ceiling."""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_backend import AUTH, TOKEN, register

from avn_analytics import insights, journeys, readbudget, readcache
from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.readbudget import Budget, ReadBudget
from avn_analytics.storage import Storage

# Counts for far longer than any test waits, so only an interruption ends it in time.
FOREVER = (
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 2000000000) "
    "SELECT count(*) FROM n"
)


def run_forever(storage, path):
    with storage.connect(path) as connection:
        connection.execute(FOREVER).fetchone()


def make_storage(tmp_path):
    return Storage(Settings(data_dir=tmp_path, admin_token=TOKEN))


def test_a_statement_is_interrupted_when_the_budget_is_spent(tmp_path):
    storage = make_storage(tmp_path)
    token = readbudget._current.set(Budget(0.2))
    began = time.monotonic()
    try:
        with pytest.raises(Exception) as caught:
            run_forever(storage, tmp_path / "scratch.sqlite3")
    finally:
        readbudget._current.reset(token)
    assert getattr(caught.value, "status_code", None) == 504
    assert time.monotonic() - began < 10


def test_nothing_is_interrupted_outside_a_budgeted_read(tmp_path):
    storage = make_storage(tmp_path)
    with storage.connect(tmp_path / "scratch.sqlite3") as connection:
        assert (
            connection.execute("SELECT count(*) FROM (SELECT 1 UNION SELECT 2)").fetchone()[0] == 2
        )
    # a real database error is still a database error
    with pytest.raises(sqlite3.OperationalError):
        with storage.connect(tmp_path / "scratch.sqlite3") as connection:
            connection.execute("SELECT * FROM missing")


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/v1/games/x/insights/summary"), ("POST", "/mcp"), ("POST", "/mcp/test-key")],
)
def test_a_read_stops_when_the_client_goes_away(tmp_path, method, path):
    storage = make_storage(tmp_path)
    outcome = []

    async def app(scope, receive, send):
        if path.startswith("/mcp/"):
            assert "test-key" not in readbudget.what()
        try:
            await asyncio.to_thread(run_forever, storage, tmp_path / "scratch.sqlite3")
        except Exception as error:  # the interruption, reported the way the website gets it
            outcome.append(getattr(error, "status_code", repr(error)))

    async def browser():
        await asyncio.sleep(0.3)
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    scope = {"type": "http", "method": method, "path": path}
    began = time.monotonic()
    asyncio.run(ReadBudget(app, seconds=0, max_body_bytes=1024)(scope, browser, send))
    assert outcome == [504]
    assert time.monotonic() - began < 10


def test_a_read_that_is_still_wanted_is_not_stopped_early(tmp_path):
    storage = make_storage(tmp_path)
    outcome = []

    async def app(scope, receive, send):
        def quick():
            with storage.connect(tmp_path / "scratch.sqlite3") as connection:
                return connection.execute("SELECT 41 + 1").fetchone()[0]

        outcome.append(await asyncio.to_thread(quick))

    async def browser():
        await asyncio.sleep(30)  # still connected for as long as the read runs

    async def send(message):
        pass

    scope = {"type": "http", "method": "GET", "path": "/v1/games/x/insights/summary"}
    asyncio.run(ReadBudget(app, seconds=0, max_body_bytes=1024)(scope, browser, send))
    assert outcome == [42]


def test_only_dashboard_and_external_mcp_reads_get_a_budget():
    def reads(method, path):
        return readbudget.is_read({"method": method, "path": path})

    game = "/v1/games/g"
    assert reads("GET", f"{game}/insights/summary")
    assert reads("GET", f"{game}/insights/levels/players")
    assert reads("GET", f"{game}/mappings/status")
    assert reads("GET", f"{game}/mappings")
    assert reads("POST", f"{game}/insights/funnel")
    assert reads("POST", f"{game}/insights/journeys/players")
    assert reads("POST", "/mcp")
    assert reads("POST", "/mcp/test-key")
    # NutBot puts its per-tool budget inside the authenticated MCP handler.
    assert not reads("POST", f"{game}/insights/highlights")
    assert not reads("PUT", f"{game}/insights/funnels/f1")
    assert not reads("POST", f"{game}/insights/group-library")
    assert not reads("GET", f"{game}/export")
    assert not reads("POST", f"{game}/nutbot/chat")
    assert not reads("POST", f"{game}/mappings/preview")
    assert not reads("POST", "/v1/events")
    assert not reads("GET", "/v1/overview")
    assert not reads("GET", "/mcp")
    assert not reads("POST", "/nutbot/mcp")


def test_a_read_over_its_ceiling_ends_with_a_clear_504(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN, read_deadline_seconds=1)
    with TestClient(create_app(settings, admin=True)) as admin:
        game = register(admin)

        def slow_summary(storage, game_id, *args, **kwargs):
            run_forever(storage, storage.game_path(game_id))

        monkeypatch.setattr(insights, "summary", slow_summary)
        began = time.monotonic()
        response = admin.get(
            f"/v1/games/{game['id']}/insights/summary",
            headers=AUTH,
            params={"start": "2026-10-01", "end": "2026-10-02"},
        )
        assert response.status_code == 504, response.text
        assert "took too long" in response.json()["detail"]
        assert time.monotonic() - began < 15
        # the same server still answers normally afterwards
        assert admin.get(f"/v1/games/{game['id']}", headers=AUTH).status_code == 200


@pytest.mark.parametrize("abandoned", [False, True])
def test_levels_stop_during_python_reduction(abandoned):
    budget = Budget(0)

    class Reader:
        calls = 0
        # player_levels asks the labeler which unselected rows could be level events.
        labeler = SimpleNamespace(may_be_level=lambda name, app_version: True)

        def level(self, *args):
            self.calls += 1
            if self.calls == 1024:
                if abandoned:
                    budget.abandoned.set()
                else:
                    budget.deadline = 0
            return {}, None

    reader = Reader()
    row = {"name": "session_start", "params": "{}", "app_version": None, "selected": True}
    token = readbudget._current.set(budget)
    try:
        with pytest.raises(Exception) as caught:
            journeys.player_levels("player", [row] * 4000, None, "all", "2026-01-01", reader)
    finally:
        readbudget._current.reset(token)
    assert getattr(caught.value, "status_code", None) == 504
    assert reader.calls == 1024


def test_abandoned_cache_wait_does_not_wait_for_or_cancel_the_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(readcache, "_fingerprint", lambda *args: "unchanged")
    cache = readcache.ReadCache(60, 2)
    storage = SimpleNamespace(game_path=lambda game: tmp_path / game)
    began, release = threading.Event(), threading.Event()

    def compute():
        began.set()
        assert release.wait(5)
        return 42

    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(cache.get, storage, "game", ("levels",), compute)
        assert began.wait(5)
        budget = Budget(0)
        budget.abandoned.set()
        token = readbudget._current.set(budget)
        try:
            with pytest.raises(Exception) as caught:
                cache.get(storage, "game", ("levels",), lambda: pytest.fail("second scan"))
        finally:
            readbudget._current.reset(token)
            release.set()
        assert getattr(caught.value, "status_code", None) == 504
        assert owner.result(timeout=5) == 42
    assert cache.get(storage, "game", ("levels",), lambda: pytest.fail("lost result")) == 42
