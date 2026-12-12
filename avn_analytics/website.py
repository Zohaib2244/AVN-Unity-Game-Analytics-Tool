from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import features
from .ch import event_parts

ASSETS = Path(__file__).parent / "static"


def overview(storage, allowed=None, timezone_offset_minutes=0, *, totals=True, clickhouse):
    """Workspace totals; `allowed` limits them to the games a team member can see. The per-game
    totals come from ClickHouse in one query (ch/pages/games.py)."""
    from .ch.pages import games as ch_games

    games = [game for game in storage.list_games() if allowed is None or game["id"] in allowed]
    for game in games:
        game["features"] = features.for_game(storage, game["id"])
    offset = timedelta(minutes=timezone_offset_minutes)
    local_now = datetime.now(UTC) + offset
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_moment = (local_midnight - offset).replace(tzinfo=UTC)
    today = today_moment.isoformat(timespec="microseconds")
    yesterday = (today_moment - timedelta(days=1)).isoformat(timespec="microseconds")
    tomorrow = (today_moment + timedelta(days=1)).isoformat(timespec="microseconds")
    active_keys = storage.records.query(
        "SELECT count() AS n FROM api_keys FINAL WHERE revoked_at IS NULL"
    )[0]["n"]
    if totals:
        found = ch_games.totals(
            clickhouse, [game["id"] for game in games], today, yesterday, tomorrow
        )
        parts = event_parts.totals(storage.records)
        for game in games:
            game.update(found[game["id"]])
            game["storage_bytes"] = event_parts.share(
                parts["bytes_on_disk"], game["events"], parts["rows"]
            )
    else:
        # Use the worker's latest estimate until the full list comes back, with no event scan.
        sizes = {
            row["game_id"]: row["bytes"]
            for row in storage.records.query(
                """SELECT game_id, argMax(bytes_on_disk, date) AS bytes
                   FROM db_health FINAL WHERE is_deleted = 0 GROUP BY game_id"""
            )
        }
        for game in games:
            game["storage_bytes"] = sizes.get(game["id"], 0)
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
        "/experimental",
        "/requests",
        "/workspaces",
    ):
        app.add_api_route(route, page, methods=["GET"], include_in_schema=False)
