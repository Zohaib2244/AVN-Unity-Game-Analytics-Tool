import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi import HTTPException
from test_backend import ADMIN_EMAIL, DAY, TOKEN, event, register, send
from test_backend import backend as backend
from test_backend import team as team
from test_group_library import saved
from test_highlights import rule

from avn_analytics import readcache
from avn_analytics.api import (
    ch_funnel,
    ch_levels,
    ch_players_chips,
    ch_summary,
    cleanup,
    create_app,
)
from avn_analytics.config import Settings


@pytest.fixture
def summary_count(monkeypatch):
    calls = []

    def summary(_clickhouse, _storage, game_id, *_inputs):
        calls.append(game_id)
        return {"calls": len(calls)}

    monkeypatch.setattr(ch_summary, "summary", summary)
    return calls


def summary_path(game):
    return f"/v1/games/{game['id']}/insights/summary"


def test_normalized_get_and_ttl(backend, monkeypatch, summary_count):
    admin, ingest, _ = backend
    game = register(admin)
    url = summary_path(game)
    now = 10
    monkeypatch.setattr(readcache, "monotonic", lambda: now)
    first = admin.get(url, params=DAY)
    assert first.json() == {"calls": 1}
    assert first.headers["cache-control"] == "no-store"
    # An event receipt leaves the answer in place until its TTL expires.
    assert send(ingest, game, [event()]).is_success
    same = admin.get(url, params={"end": DAY["end"], "tz_offset": 0, "start": DAY["start"]})
    assert same.json() == first.json()
    assert same.headers["x-avn-cached-at"] == first.headers["x-avn-cached-at"]
    assert admin.get(url, params={**DAY, "version": "different"}).json() == {"calls": 2}
    now += 60
    third = admin.get(url, params=DAY)
    assert third.json() == {"calls": 3}
    assert third.headers["x-avn-cached-at"] > first.headers["x-avn-cached-at"]
    assert len(summary_count) == 3


def test_post_reads_normalize_json_and_keep_list_order(backend, monkeypatch):
    admin, _, _ = backend
    game = register(admin)
    url = f"/v1/games/{game['id']}/insights/funnel"
    calls = []

    def funnel(_clickhouse, _storage, _game, _start, _end, body):
        calls.append(body)
        return {"calls": len(calls)}

    monkeypatch.setattr(ch_funnel, "funnel", funnel)
    steps = [{"event": "first_open"}, {"event": "session_start"}]
    assert admin.post(url, json={**DAY, "steps": steps}).json() == {"calls": 1}
    assert admin.post(url, json={"steps": steps, "filters": {}, **DAY}).json() == {"calls": 1}
    assert admin.post(url, json={**DAY, "steps": steps[::-1]}).json() == {"calls": 2}


def test_levels_with_and_without_labels_are_cached_apart(backend, monkeypatch):
    admin, _, _ = backend
    url = f"/v1/games/{register(admin)['id']}/insights/levels"
    calls = []

    def level_progress(*_args, labels=True, **_options):
        calls.append(labels)
        return {"labels": labels, "calls": len(calls)}

    monkeypatch.setattr(ch_levels, "level_progress", level_progress)
    assert admin.get(url, params=DAY).json() == {"labels": True, "calls": 1}
    assert admin.get(url, params={**DAY, "labels": "false"}).json() == {"labels": False, "calls": 2}
    assert admin.get(url, params=DAY).json() == {"labels": True, "calls": 1}
    assert admin.get(url, params={**DAY, "labels": "false"}).json()["calls"] == 2
    assert calls == [True, False]


def test_hit_skips_player_group_resolution(backend, monkeypatch, summary_count):
    admin, _, _ = backend
    url = summary_path(register(admin))
    resolutions = []

    def resolve(*_):
        resolutions.append(1)
        return []

    monkeypatch.setattr(ch_players_chips, "resolved", resolve)
    for chips in (
        '[{"kind":"install_type","value":"paid"}]',
        '[{"value":"paid","kind":"install_type"}]',
    ):
        assert admin.get(url, params={**DAY, "player_group": chips}).json() == {"calls": 1}
    assert len(resolutions) == 1


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("PATCH", "", {"name": "Renamed"}),
        ("PATCH", "/analytics-thresholds", {"levels_min_players": 21}),
        ("PUT", "/cost-settings", {"first_sdk_version": "1.0"}),
        ("POST", "/environment-fixes", {"from_environment": "test", "to_environment": "prod"}),
        ("PUT", "/dictionary/GameStarted", {"description": "Start of a game"}),
        ("DELETE", "/dictionary/GameStarted", None),
        ("PUT", "/dictionary/GameStarted/mappings", {"canonical": [{"action": "session_start"}]}),
        ("POST", "/insights/highlights", rule()),
        ("POST", "/insights/group-library", saved()),
        (
            "POST",
            "/insights/funnels",
            {"name": "Start", "steps": [{"event": "first_open"}, {"event": "session_start"}]},
        ),
        ("PUT", "/access", {"emails": []}),
    ],
)
def test_game_writes_invalidate_game_and_aggregates(backend, summary_count, method, suffix, body):
    admin, _, _ = backend
    game, other = register(admin), register(admin, "com.avn.other")
    base = f"/v1/games/{game['id']}"
    if method == "DELETE":
        assert admin.put(base + suffix, json={"description": "Start"}).is_success
    assert admin.get(summary_path(game), params=DAY).json() == {"calls": 1}
    assert admin.get(summary_path(other), params=DAY).json() == {"calls": 2}
    aggregate = admin.get("/v1/games").headers["x-avn-cached-at"]
    written = admin.request(method, base + suffix, json=body)
    assert written.is_success, written.text
    assert admin.get(summary_path(game), params=DAY).json() == {"calls": 3}
    assert admin.get(summary_path(other), params=DAY).json() == {"calls": 2}
    assert admin.get("/v1/games").headers["x-avn-cached-at"] > aggregate


def test_global_write_invalidates_all_games(backend, summary_count):
    admin, _, _ = backend
    games = [register(admin), register(admin, "com.avn.other")]
    for game in games:
        assert admin.get(summary_path(game), params=DAY).is_success
    workspace = admin.get("/v1/workspaces").json()[0]["id"]
    response = admin.patch(f"/v1/workspaces/{workspace}/analytics-thresholds", json={})
    assert response.is_success, response.text
    for game in games:
        assert admin.get(summary_path(game), params=DAY).is_success
    assert summary_count == [game["id"] for game in games] * 2


def test_every_admin_write_is_wrapped_for_invalidation(tmp_path, monkeypatch):
    wrapped = set()
    wrap = readcache._wrap

    def record(endpoint, path, method, *, read):
        if not read:
            wrapped.add((method, path))
        return wrap(endpoint, path, method, read=read)

    monkeypatch.setattr(readcache, "_wrap", record)
    app = create_app(Settings(data_dir=tmp_path, admin_token=TOKEN), admin=True)
    read_suffixes = (
        "insights/funnel",
        "insights/journeys",
        "insights/journeys/players",
        "insights/events/activity",
        "insights/player-groups",
        "mappings/preview",
        "dictionary/import/prepare",
    )
    post_reads = {f"/v1/games/{{game_id}}/{suffix}" for suffix in read_suffixes}
    writes = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method in {"post", "put", "patch", "delete"}
        and not (method == "post" and path in post_reads)
    }
    assert writes == wrapped


def test_background_version_deletion_invalidates_again_on_completion(
    backend, monkeypatch, summary_count
):
    admin, _, _ = backend
    game = register(admin)
    url = summary_path(game)
    callbacks = []

    def begin(_storage, _game, _versions, _confirm, _done, *, clickhouse, finished):
        callbacks.append(finished)
        return {"status": "deleting"}

    monkeypatch.setattr(cleanup, "start", begin)
    assert admin.get(url, params=DAY).json() == {"calls": 1}
    response = admin.post(
        f"/v1/games/{game['id']}/versions/delete",
        json={"versions": ["1.0"], "confirm": game["bundle_id"]},
    )
    assert response.status_code == 202, response.text
    assert admin.get(url, params=DAY).json() == {"calls": 2}
    (complete,) = callbacks
    complete()
    assert admin.get(url, params=DAY).json() == {"calls": 3}


def test_access_checked_on_hits_and_games_list_key_includes_grants(team, summary_count):  # noqa: F811
    admin, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = admin.get("/v1/workspaces", headers=boss).json()[0]["id"]
    game = register(admin)
    for name, ids in (("allowed", [game["id"]]), ("blocked", [])):
        result = admin.post(
            "/v1/team",
            headers=boss,
            json={
                "email": f"{name}@example.com",
                "role": "member",
                "workspace_id": workspace,
                "game_ids": ids,
            },
        )
        assert result.is_success, result.text
    allowed = as_user("allowed@example.com")
    blocked = as_user("blocked@example.com")
    url = summary_path(game)
    assert admin.get(url, params=DAY, headers=boss).json() == {"calls": 1}
    assert admin.get(url, params=DAY, headers=allowed).json() == {"calls": 1}
    assert admin.get(url, params=DAY, headers=blocked).status_code == 404
    assert admin.get(url, params=DAY).status_code == 401
    forbidden = admin.post(
        "/v1/games",
        headers=allowed,
        json={"name": "Denied", "bundle_id": "example.denied", "platform": "android"},
    )
    assert forbidden.status_code == 403
    assert admin.get(url, params=DAY, headers=boss).json() == {"calls": 1}
    assert [g["id"] for g in admin.get("/v1/games", headers=allowed).json()] == [game["id"]]
    assert admin.get("/v1/games", headers=blocked).json() == []
    assert admin.get("/v1/db-health", headers=boss).is_success
    assert admin.get("/v1/db-health", headers=allowed).status_code == 403
    assert admin.put(f"/v1/games/{game['id']}/access", headers=boss, json={"emails": []}).is_success
    assert admin.get("/v1/games", headers=allowed).json() == []
    assert admin.get(url, params=DAY, headers=allowed).status_code == 404


@pytest.mark.parametrize("ttl", [0, 60])
def test_concurrent_requests_share_one_computation(backend, monkeypatch, ttl):
    admin, _, _ = backend
    url = summary_path(register(admin))
    cache = admin.app.state.read_cache
    cache.seconds = ttl
    entered = Event()
    second_waiting = Event()
    release = Event()
    calls = []
    get = cache.get
    requests = []

    def summary(*_):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return {"calls": len(calls)}

    async def watch_get(*args):
        requests.append(1)
        if len(requests) == 2:
            second_waiting.set()
        return await get(*args)

    monkeypatch.setattr(ch_summary, "summary", summary)
    monkeypatch.setattr(cache, "get", watch_get)
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(admin.get, url, params=DAY)
        try:
            assert entered.wait(10)
            second = threads.submit(admin.get, url, params=DAY)
            assert second_waiting.wait(10)
        finally:
            release.set()
        assert first.result().json() == second.result().json() == {"calls": 1}
    assert admin.get(url, params=DAY).json() == {"calls": 2 if ttl == 0 else 1}


def test_byte_cap_evicts_least_recently_used_and_skips_oversize():
    async def run():
        cache = readcache.ReadCache(60, 2300)

        async def small():
            return b"a" * 600

        async def large():
            return b"a" * 2300

        a, b, c, big = [("game", key) for key in "abcd"]
        assert (await cache.get(a, small))[1] is False
        assert (await cache.get(b, small))[1] is False
        assert (await cache.get(a, small))[1] is True
        assert (await cache.get(c, small))[1] is False
        assert (await cache.get(a, small))[1] is True
        assert (await cache.get(b, small))[1] is False
        assert (await cache.get(big, large))[1] is False
        assert (await cache.get(big, large))[1] is False
        assert (await cache.get(a, small))[1] is True

    asyncio.run(run())


def test_invalidating_running_read_prevents_stale_repopulation_and_new_waiters():
    async def run():
        cache = readcache.ReadCache(60, 10_000)
        key = ("game", b"request")
        started = asyncio.Event()
        finish = asyncio.Event()

        async def before():
            started.set()
            await finish.wait()
            return b"old"

        async def after():
            return b"new"

        old = asyncio.create_task(cache.get(key, before))
        await started.wait()
        cache.invalidate("game")
        answer, shared = await cache.get(key, after)
        assert answer.body == b"new" and not shared
        finish.set()
        assert (await old)[0].body == b"old"
        assert (await cache.get(key, after))[0] == answer

    asyncio.run(run())


def test_failed_read_can_retry(backend, monkeypatch):
    admin, _, _ = backend
    url = summary_path(register(admin))
    calls = []

    def summary(*_):
        calls.append(1)
        if len(calls) == 1:
            raise HTTPException(503, "Busy")
        return {"ok": True}

    monkeypatch.setattr(ch_summary, "summary", summary)
    failure = admin.get(url, params=DAY)
    assert failure.status_code == 503
    assert "x-avn-cached-at" not in failure.headers
    assert admin.get(url, params=DAY).json() == {"ok": True}
    assert admin.get(url, params=DAY).json() == {"ok": True}
    assert len(calls) == 2
