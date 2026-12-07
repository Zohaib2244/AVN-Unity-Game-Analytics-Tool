from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import activity, event_stats, insights

ASSETS = Path(__file__).parent / "static"


def overview(storage, allowed=None, timezone_offset_minutes=0, *, totals=True, clickhouse=None):
    """Workspace totals; `allowed` limits them to the games a team member can see. With a
    `clickhouse` connection the per-game totals come from it in one query (ch/pages/games.py)."""
    games = [game for game in storage.list_games() if allowed is None or game["id"] in allowed]
    offset = timedelta(minutes=timezone_offset_minutes)
    local_now = datetime.now(UTC) + offset
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_moment = (local_midnight - offset).replace(tzinfo=UTC)
    today = today_moment.isoformat(timespec="microseconds")
    yesterday = (today_moment - timedelta(days=1)).isoformat(timespec="microseconds")
    tomorrow = (today_moment + timedelta(days=1)).isoformat(timespec="microseconds")
    real_players = {"exclude_environments": insights.TEST_ENVIRONMENTS}
    if storage.records:
        active_keys = storage.records.query(
            "SELECT count() AS n FROM api_keys FINAL WHERE revoked_at IS NULL"
        )[0]["n"]
    else:
        with storage.connect(storage.root / "registry.sqlite3") as registry:
            active_keys = registry.execute(
                "SELECT count(*) FROM api_keys WHERE revoked_at IS NULL"
            ).fetchone()[0]
    for game in games:
        # What the game's files take on disk: cheap (a stat), so it is there before the totals are.
        game["storage_bytes"] = sum(
            path.stat().st_size for path in storage.game_files(game["id"]) if path.exists()
        )
    if totals and clickhouse is not None:
        from .ch.pages import games as ch_games

        found = ch_games.totals(
            clickhouse, [game["id"] for game in games], today, yesterday, tomorrow
        )
        for game in games:
            game.update(found[game["id"]])
    for game in games if totals and clickhouse is None else []:
        with storage.connect(storage.game_path(game["id"])) as connection:
            source = insights.read_source(storage, connection)
            count = (
                event_stats.total_events(connection)
                if source.facts and event_stats.enabled(storage.settings)
                else None
            )
            if count is None and source.facts and activity.SUMMARY.enabled(storage.settings):
                count = activity.total_events(connection)
            game["events"] = (
                connection.execute("SELECT count(*) FROM events").fetchone()[0]
                if count is None
                else count
            )
            game["last_event"] = connection.execute("SELECT max(server_ts) FROM events").fetchone()[
                0
            ]
            game["today"] = connection.execute(
                "SELECT count(*) FROM events WHERE server_ts>=?", (today,)
            ).fetchone()[0]
            scoped = insights.scope_events(
                connection,
                yesterday,
                tomorrow,
                real_players,
                source=source,
                rollup=storage.settings.activity_rollup,
                offset_minutes=timezone_offset_minutes,
            )
            daily = connection.execute(
                f"SELECT count(DISTINCT CASE WHEN client_ts>=? THEN player END), "
                f"count(DISTINCT CASE WHEN client_ts<? THEN player END) FROM {scoped}",
                (today, today),
            ).fetchone()
            game["dau_today"], game["dau_yesterday"] = daily
            game["anonymous_today"] = connection.execute(
                f"SELECT count(*) FROM {source.table} WHERE {source.anonymous} "
                f"AND {source.between()}",
                (source.bound(today), source.bound(tomorrow)),
            ).fetchone()[0]
    return {
        "games": games,
        "totals_ready": totals,
        "events": sum(game["events"] for game in games) if totals else None,
        "today": sum(game["today"] for game in games) if totals else None,
        "dau_today": sum(game["dau_today"] for game in games) if totals else None,
        "anonymous_today": sum(game["anonymous_today"] for game in games) if totals else None,
        "storage_bytes": sum(game["storage_bytes"] for game in games),
        "timezone_offset_minutes": timezone_offset_minutes,
        "active_keys": active_keys,
        "ingest_url": (storage.settings.public_ingest_url or "http://127.0.0.1:8100")
        + "/v1/events",
    }


def add_website(app):
    app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")

    @app.middleware("http")
    async def browser_headers(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/assets/build/") and response.status_code == 200:
            # Built files are named after a hash of their content, so a new build is a new name
            # and the old one can be kept for good (the page itself is never cached, below).
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        elif path.startswith("/assets/") and response.status_code in (200, 304):
            # Fonts, icons and the theme script keep their names: reuse them, but ask each time
            # (a small "not modified" answer when nothing changed).
            response.headers.setdefault("Cache-Control", "no-cache")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "object-src 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def page():
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    for route in (
        "/",
        "/games",
        "/games/new",
        "/games/{game_id}",
        "/games/{game_id}/{section}",
        "/keys",
        "/exports",
        "/dictionary",
        "/funnels",
        "/players",
        "/status",
        "/usage",
        "/settings",
        "/team",
        "/agent-access",
        "/workspaces",
    ):
        app.add_api_route(route, page, methods=["GET"], include_in_schema=False)
