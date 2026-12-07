import gzip
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_backend import ADMIN_EMAIL, GAME, team  # noqa: F401 - shared pytest fixture
from test_mcp import make_key, rpc

from avn_analytics import usage
from avn_analytics.api import create_app
from avn_analytics.auth import Principal
from avn_analytics.config import Settings
from avn_analytics.nutbot import Run


@pytest.fixture
def system(tmp_path, monkeypatch, request):
    monkeypatch.setattr(usage, "FLUSH_SECONDS", 60)
    settings = Settings(data_dir=tmp_path, admin_token="usage-test-admin-token" * 2)
    app = create_app(settings, admin=True)
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        registered = client.post("/v1/games", json=GAME)
        assert registered.status_code == 201
        yield app, client, registered.json()["id"]


def mcp_row_steps(log):
    """Budgeted reads (insights pages, external MCP) carry the read budget's step count."""
    return next(row["rows_read"] for row in rows(log) if row["surface"] == "mcp")


def rows(log):
    return log.storage.records.query("SELECT * FROM usage_log ORDER BY id")


def test_page_and_mcp_usage_preserve_shape_only(system):
    app, client, game = system
    dates = {"start": "2026-10-01", "end": "2026-10-05"}
    path = f"/v1/games/{game}/insights/summary"
    params = {**dates, "version": "private-build", "secret_filter_value": "ignored"}
    assert client.get(path, params=params).status_code == 200
    assert client.get(path, params=params).status_code == 200

    post = {
        **dates,
        "filters": {"countries": ["XX"]},
        "steps": [{"event": "CUSTOM_QUESTION"}, {"event": "FIRST_OPEN"}],
    }
    assert (
        client.post(
            f"/v1/games/{game}/insights/funnel",
            content=gzip.compress(json.dumps(post).encode()),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        ).status_code
        == 200
    )

    key = make_key(client, game_ids=[game], url_access=True)
    call = rpc(
        client,
        None,
        "tools/call",
        {
            "name": "get_overview",
            "arguments": {
                **dates,
                "filters": {"builds": ["hidden-build"], "unexpected_secret": "ignored"},
                "player_id": "player-secret",
            },
        },
        path=f"/mcp/{key['secret']}",
    )
    assert call.status_code == 200
    assert call.json()["result"]["isError"] is False
    failed = rpc(client, key["secret"], "tools/call", {"name": "player-secret"})
    assert failed.json()["result"]["isError"] is True

    log = app.state.storage.usage
    assert rows(log) == []
    assert log.flush() == 5
    page, cache, funnel, mcp, unknown = rows(log)
    assert (page["surface"], page["actor"], page["what"], page["game_id"]) == (
        "page",
        "local",
        "/v1/games/{game_id}/insights/summary",
        game,
    )
    assert page["source"] == "unknown"
    assert cache["source"] == "unknown"
    assert page["outcome"] == "ok" and page["ms"] >= 0
    assert page["rows_read"] is None and mcp_row_steps(log) is None
    assert json.loads(page["shape"]) == {
        "range_days": 5,
        "filters": ["version"],
        "has_segment": False,
        "search": "none",
    }
    assert funnel["source"] == "unknown"
    assert json.loads(funnel["shape"])["filters"] == ["countries"]
    assert (mcp["surface"], mcp["actor"], mcp["what"], mcp["game_id"]) == (
        "mcp",
        "Partner",
        "get_overview",
        game,
    )
    assert json.loads(mcp["shape"])["filters"] == ["builds"]
    assert json.loads(mcp["shape"])["range_days"] == 5
    assert (unknown["what"], unknown["outcome"]) == ("/mcp", "error")
    encoded = json.dumps(rows(log))
    for secret in (
        key["secret"],
        "unexpected_secret",
        "secret_filter_value",
        "private-build",
        "hidden-build",
        "player-secret",
        "CUSTOM_QUESTION",
    ):
        assert secret not in encoded
    response = client.get("/v1/usage?days=7")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["totals"] == {"count": 5, "failed": 1, "background": 0}
    assert report["by_game"][0]["game_id"] == game
    assert report["failing"][0]["what"] == "/mcp"
    assert all(not item.get("facts") for item in report["reads_events"])


def test_nutbot_and_export_are_recorded(system):
    app, client, game = system
    bot = app.state.nutbot
    principal = Principal("reader@example.test", "Reader", True, "access")
    run = Run("one-run", principal, game, None, False, bot._defaults({}))
    bot.runs[run.token] = run
    answer = client.post(
        "/nutbot/mcp",
        headers={"Authorization": "Bearer one-run"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_overview", "arguments": {"question": "hidden question"}},
        },
    )
    assert answer.json()["result"]["isError"] is False
    download = client.get(f"/v1/games/{game}/export", params={"date": "2026-10-01"})
    assert download.status_code == 200
    log = app.state.storage.usage
    log.drain()
    tool, export = rows(log)
    assert (tool["surface"], tool["actor"], tool["what"], tool["game_id"]) == (
        "nutbot",
        "nutbot:reader@example.test",
        "get_overview",
        game,
    )
    assert json.loads(tool["shape"])["range_days"] == 30
    assert "hidden question" not in json.dumps(tool)
    assert tool["rows_read"] is None and export["rows_read"] is None  # no read budget there
    assert (export["surface"], export["source"], json.loads(export["shape"])["range_days"]) == (
        "export",
        "raw",
        1,
    )


def test_lifespan_flushes_remaining_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "FLUSH_SECONDS", 60)
    app = create_app(
        Settings(data_dir=tmp_path, admin_token="usage-test-admin-token" * 2), admin=True
    )
    log = app.state.storage.usage
    with TestClient(app) as client:
        assert client.get("/v1/me").status_code == 200
        assert rows(log) == []
    assert [row["what"] for row in rows(log)] == ["/v1/me"]


def test_admin_only(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]
    for role in ("member", "lead"):
        email = f"{role}@example.test"
        response = client.post(
            "/v1/team",
            headers=boss,
            json={
                "email": email,
                "role": role,
                "workspace_id": workspace["id"],
            },
        )
        assert response.status_code == 201
        assert client.get("/v1/usage", headers=as_user(email)).status_code == 403
    assert client.get("/v1/usage", headers=boss).status_code == 200


def test_usage_failures_do_not_fail_reads(system, monkeypatch):
    app, client, _ = system
    log = app.state.storage.usage

    def broken(*args, **kwargs):
        raise OSError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(log, "record", broken)
        assert client.get("/v1/me").status_code == 200
    assert client.get("/v1/me").status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(log, "initialize", broken)
        assert log.flush() == 0
        assert log.maintain() == 0
        assert client.get("/v1/me").status_code == 200
    assert log.flush() == 1


def test_usage_outcomes_are_classified(system, monkeypatch):
    from avn_analytics.ch.pages import funnel as insights

    app, client, game = system

    def stopped(*args, **kwargs):
        raise HTTPException(400, "Too many events in this range. Pick fewer days.")

    monkeypatch.setattr(insights, "funnel", stopped)
    path = f"/v1/games/{game}/insights/funnel"
    body = {"start": "2026-10-01", "end": "2026-10-02", "steps": [{"event": "A"}, {"event": "B"}]}
    assert client.post(path, json=body).status_code == 400
    log = app.state.storage.usage
    log.flush()
    assert rows(log)[0]["outcome"] == "too_many"


def test_polled_reads_are_kept_apart_from_use(system):
    """The website marks reads it repeats by itself; they don't count as use."""
    app, client, game = system
    live = f"/v1/games/{game}/versions"
    assert client.get(live).status_code == 200
    for _ in range(3):
        assert client.get(live, headers={"X-AVN-Background": "1"}).status_code == 200
    log = app.state.storage.usage
    log.drain()
    assert [row["surface"] for row in rows(log)] == [
        "page",
        "background",
        "background",
        "background",
    ]
    report = client.get("/v1/usage?days=7").json()
    assert report["totals"] == {"count": 1, "failed": 0, "background": 3}
    assert [item["surface"] for item in report["by_surface"]] == ["page"]
    assert [item["count"] for item in report["by_what"]] == [1]
    assert report["by_game"] == [
        {
            "game_id": game,
            "name": GAME["name"],
            "platform": GAME["platform"],
            "count": 1,
            "total_ms": report["by_game"][0]["total_ms"],
        }
    ]
    assert [(item["surface"], item["count"]) for item in report["actors"]] == [("page", 1)]
    # Still shown apart where speed and failures are read.
    polled = [item for item in report["slowest"] if item["surface"] == "background"]
    assert polled[0]["count"] == 3 and polled[0]["game"] == GAME["name"]


def test_every_recorded_route_has_a_name_on_the_usage_page(system):
    """web/src/pages/usage/model.ts names each route the log records, so Usage shows no slugs."""
    import re
    from pathlib import Path

    app, _, _ = system
    model = Path(__file__).parents[1] / "web/src/pages/usage/model.ts"
    named = set(re.findall(r"^\s+'(/[^']+)': '", model.read_text(), re.MULTILINE))
    recorded = {
        path
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if usage.surface_of({"path": path, "method": method.upper(), "headers": []})
    }
    assert len(recorded) > 50
    assert recorded - named == set()


def test_loading_games_adds_no_page_reads_to_any_game(system):
    """Rules R7.2: the Games page reads the live states, every game's icon, and the account on
    every load. None of it is use, even from a client that doesn't mark it."""
    app, client, first = system
    ids = [first]
    for index in range(3):
        game = {**GAME, "name": f"Listed {index}", "bundle_id": f"com.avn.listed{index}"}
        ids.append(client.post("/v1/games", json=game).json()["id"])
    log = app.state.storage.usage
    log.drain()
    log.storage.records.delete("usage_log", "1", None)
    for _ in range(2):  # two visits to Games
        assert client.get("/v1/me").status_code == 200
        assert client.get("/v1/health/live", params={"games": ids}).status_code == 200
        for game_id in ids:
            assert client.get(f"/v1/games/{game_id}/icon").status_code in (200, 404)
    log.drain()
    report = client.get("/v1/usage?days=7").json()
    assert [item for item in report["by_game"] if item["game_id"] in ids] == []
    assert report["totals"]["count"] == 0
    assert report["totals"]["background"] == 2 * (2 + len(ids))
