import re

import pytest
from fastapi.testclient import TestClient

from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.website import ASSETS

needs_build = pytest.mark.skipif(
    not (ASSETS / "index.html").exists(), reason="website not built (cd web && npm run build)"
)


@pytest.fixture
def website(tmp_path):
    settings = Settings(data_dir=tmp_path, admin_token="a" * 48)
    with TestClient(create_app(settings, admin=True), base_url="http://localhost") as client:
        yield client, settings


@needs_build
def test_pages_assets_and_api_separation(website):
    client, settings = website
    for page in [
        "/",
        "/games",
        "/games/new",
        "/keys",
        "/exports",
        "/dictionary",
        "/status",
        "/settings",
        "/team",
        "/agent-access",
        "/ai-agents",
        "/experimental",
        "/workspaces",
        "/games/some-game/event-setup",
        "/games/some-game/mappings",
    ]:
        response = client.get(page)
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    # The Vite build: index.html references hashed files under /assets/build/ and nothing inline
    # (the Content-Security-Policy allows only this origin, no inline scripts or styles).
    page = client.get("/").text
    scripts = re.findall(r'<script[^>]*src="([^"]+)"', page)
    assert scripts and all(src.startswith("/assets/") for src in scripts)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page), "inline script"
    assert "<style" not in page and ' style="' not in page
    for src in scripts:
        assert client.get(src).status_code == 200
    for href in re.findall(r'<link rel="stylesheet"[^>]*href="([^"]+)"', page):
        assert client.get(href).status_code == 200
    assert client.get("/assets/theme.js").status_code == 200
    assert client.get("/assets/icons/avn-analytics.svg").status_code == 200
    assert client.get("/v1/overview").status_code == 200
    # Caching: the page and the API are never kept, hashed build files are kept for good, and
    # the files that keep their names are checked each time (a 304 when they haven't changed).
    assert client.get("/").headers["cache-control"] == "no-store"
    assert client.get("/v1/overview").headers["cache-control"] == "no-store"
    for src in scripts:
        if src.startswith("/assets/build/"):
            assert "immutable" in client.get(src).headers["cache-control"]
    theme = client.get("/assets/theme.js")
    assert theme.headers["cache-control"] == "no-cache"
    again = client.get("/assets/theme.js", headers={"If-None-Match": theme.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"
    assert client.get("/assets/build/missing-00000000.js").headers["cache-control"] == "no-store"
    with TestClient(create_app(settings)) as ingest:
        assert ingest.get("/").status_code == 404
        assert ingest.get("/assets/theme.js").status_code == 404


def test_no_login_routes_and_writes_from_any_host(website):
    client, _ = website
    for path in ("/login", "/auth/status", "/auth/setup", "/auth/login", "/auth/logout"):
        assert client.get(path).status_code == 404
    payload = {"name": "Game", "bundle_id": "com.avn.game", "platform": "android"}
    app = create_app(website[1], admin=True)
    with TestClient(app, base_url="http://analytics.example.lan") as lan:
        assert lan.post("/v1/games", json=payload).status_code == 201


@needs_build
def test_answers_and_files_are_compressed_but_streams_are_not(website):
    client, settings = website
    page = client.get("/", headers={"Accept-Encoding": "gzip"})
    script = re.search(r'src="(/assets/build/[^"]+\.js)"', page.text).group(1)
    built = client.get(script, headers={"Accept-Encoding": "gzip"})
    assert built.headers["content-encoding"] == "gzip"
    assert built.headers["cache-control"] == "public, max-age=31536000, immutable"
    plain = client.get(script, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == built.content
    auth = {"Authorization": f"Bearer {settings.admin_token}", "Accept-Encoding": "gzip"}
    answer = client.get("/openapi.json", headers=auth)
    assert answer.status_code == 200 and answer.headers["content-encoding"] == "gzip"
    # NutBot's answers stream line by line (and MCP's as events): never held back to compress.
    from avn_analytics import api

    excluded = next(
        middleware.kwargs["exclude_content_types"]
        for middleware in client.app.user_middleware
        if middleware.cls is api.GZipMiddleware
    )
    assert "application/x-ndjson" in excluded and "text/event-stream" in excluded
