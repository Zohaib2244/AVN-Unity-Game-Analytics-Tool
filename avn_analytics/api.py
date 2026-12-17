import asyncio
import faulthandler
import json
import logging
import signal
import threading
import time
import zlib
from contextlib import ExitStack, aclosing, asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from math import ceil
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID

from clickhouse_connect.driver.exceptions import Error as ClickHouseError
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import Field
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

from . import (
    avn_events_standard,
    ch,
    cleanup,
    costs,
    device_specs,
    dictionary_import,
    events,
    features,
    game_info,
    game_memory,
    group_library,
    highlights,
    ingest_meter,
    insights,
    level_difficulty,
    materialize,
    nutbot_commands,
    releases,
    remote_config,
    sdk_package,
    segments,
    usage,
)
from .auth import AccessVerifier, Accounts, Principal, client_ip
from .ch.pages import acquisition as ch_acquisition
from .ch.pages import ads as ch_ads
from .ch.pages import catalog as ch_catalog
from .ch.pages import device_specs as ch_device_specs
from .ch.pages import dictionary as ch_dictionary
from .ch.pages import events_page as ch_events
from .ch.pages import facets as ch_facets
from .ch.pages import funnel as ch_funnel
from .ch.pages import health as ch_health
from .ch.pages import insights as ch_insights
from .ch.pages import journeys as ch_journeys
from .ch.pages import levels as ch_levels
from .ch.pages import levels_difficulty as ch_levels_difficulty
from .ch.pages import mappings_status as ch_mappings_status
from .ch.pages import performance as ch_performance
from .ch.pages import player_groups as ch_player_groups
from .ch.pages import players_chips as ch_players_chips
from .ch.pages import players_list as ch_players_list
from .ch.pages import players_summary as ch_players_summary
from .ch.pages import retention as ch_retention
from .ch.pages import sessions as ch_sessions
from .ch.pages import setup as ch_setup
from .ch.pages import story as ch_story
from .ch.pages import summary as ch_summary
from .ch.pages import versions as ch_versions
from .config import Settings
from .config_api import add_routes as add_config_routes
from .connect import Connect
from .experiment_models import ConfigRequest, FeatureSwitch
from .exports import build_export, period_bounds
from .mcp_keys import McpKeys
from .mcp_server import McpServer
from .models import (
    AccessUpdate,
    AnalyticsThresholdOverrides,
    AnalyticsThresholds,
    Batch,
    ConnectBody,
    ConnectDecision,
    ConnectEdit,
    CostSettingsUpdate,
    DeleteVersions,
    EnvironmentFix,
    EventActivityQuery,
    EventDefinition,
    EventMappings,
    Filters,
    FunnelQuery,
    GameCreate,
    GameUpdate,
    ImportPrepare,
    ImportRequest,
    JourneyPlayersQuery,
    JourneyQuery,
    MappingPreview,
    McpKeyCreate,
    McpKeyUpdate,
    Name,
    NutBotChat,
    NutBotChatCreate,
    NutBotChatRename,
    NutBotReportChange,
    NutBotReportCreate,
    PlayerGroupsQuery,
    PlayerRules,
    SavedFunnel,
    SavedHighlight,
    SavedPlayerGroup,
    TeamAdd,
    TeamUpdate,
    WorkerControl,
    WorkspaceCreate,
    WorkspaceMove,
    WorkspaceNutBot,
    delivery_path,
    normalize_country,
    timestamp,
)
from .nutbot import NutBot
from .nutbot_base import ToolError
from .readcache import AdminRoute, ReadCache
from .storage import Storage
from .website import add_website
from .website import overview as website_overview

logger = logging.getLogger(__name__)


class _NutBotResponse(StreamingResponse):
    async def stream_response(self, send):
        # Close the answer even if sending a chunk fails while its generator is suspended.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


class BodyLimit:
    """Caps request size; inflates gzip bodies transparently (also capped, against zip bombs)."""

    def __init__(self, app, max_bytes):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        encoding = headers.get(b"content-encoding", b"identity").strip().lower()
        if encoding not in (b"identity", b"gzip"):
            await JSONResponse({"detail": "Unsupported Content-Encoding"}, 415)(
                scope, receive, send
            )
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_bytes:
                await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        data = bytes(body)
        if encoding == b"gzip":
            inflater = zlib.decompressobj(wbits=31)  # gzip container only
            try:
                data = inflater.decompress(data, self.max_bytes + 1)
                if not inflater.eof and not inflater.unconsumed_tail and not data:
                    raise zlib.error("incomplete gzip stream")
            except zlib.error:
                await JSONResponse({"detail": "Invalid gzip body"}, 400)(scope, receive, send)
                return
            if len(data) > self.max_bytes or inflater.unconsumed_tail:
                await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send)
                return
            if not inflater.eof:
                await JSONResponse({"detail": "Invalid gzip body"}, 400)(scope, receive, send)
                return
            scope = dict(scope)
            scope["headers"] = [
                (name, value)
                for name, value in scope["headers"]
                if name not in (b"content-encoding", b"content-length")
            ] + [(b"content-length", str(len(data)).encode())]
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def create_app(settings: Settings, *, admin: bool = False, access_keys=None):
    if admin and len(settings.admin_token) < 32:
        raise ValueError("Set AVN_ADMIN_TOKEN to a random token of at least 32 characters")
    storage = Storage(settings)

    def ch_reads():
        """The ClickHouse connection every page reads from."""
        return app.state.clickhouse

    def on_ch(compute, *args, **kwargs):
        """A page's computation, called with the ClickHouse connection and storage first."""
        return lambda: compute(app.state.clickhouse, storage, *args, **kwargs)

    verifier = (
        AccessVerifier(settings.access_team_domain, settings.access_audience, access_keys)
        if settings.access_enabled
        else None
    )
    accounts = Accounts(storage, settings, verifier)
    read_cache = (
        ReadCache(settings.read_cache_seconds, settings.read_cache_bytes) if admin else None
    )
    from .remote_config_stats import DeliveryBuffer

    config_stats = DeliveryBuffer()

    def note_config_stats(*args, **kwargs):
        """A telemetry bug must never change the config endpoint's response."""
        try:
            config_stats.record(*args, **kwargs)
        except Exception as error:
            logger.warning("Could not buffer Remote Config stats (%s)", type(error).__name__)

    nutbot = NutBot(
        settings, storage, accounts, invalidate_reads=read_cache.invalidate if admin else None
    )
    mcp_keys = McpKeys(storage, accounts)
    connect = Connect(storage, accounts, settings)
    mcp_server = McpServer(
        settings,
        accounts,
        nutbot,
        mcp_keys,
        invalidate_reads=read_cache.invalidate if admin else None,
    )
    export_slot = BoundedSemaphore(1)

    async def usage_loop(stop):
        """The app's own loop for the usage log: write the buffer, then a little upkeep."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=usage.FLUSH_SECONDS)
                break
            except TimeoutError:
                pass
            try:
                await asyncio.to_thread(storage.usage.step)
            except Exception:
                logger.exception("Usage log step failed")

    def close_old_key_requests():
        """Each game has one key and Connect hands it out: requests for a key that are still
        open are closed (idempotent, no alert)."""
        try:
            closed = connect.close_key_requests()
            if closed:
                logger.info("Closed %d old key request(s)", closed)
        except Exception:
            logger.exception("Could not close the old key requests")

    async def planner_loop(stop):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
            except TimeoutError:
                try:
                    await run_planner_task()
                except Exception:
                    logger.exception("Planner run failed")

    async def run_planner_task():
        from . import experiment_ai

        if (await asyncio.to_thread(materialize.current_control, storage))["desired"] != "running":
            return
        task = await asyncio.to_thread(experiment_ai.next_task, storage)
        if task is None:
            return
        chat_id, error = None, ""
        try:
            game = storage.get_game(task["game_id"])
            workspace_id = accounts.workspace_of_game(task["game_id"])
            principal = Principal(
                email=experiment_ai.AGENT_PRINCIPAL,
                name="NutBot planner",
                is_admin=False,
                source="local",
                roles={workspace_id: "member"} if workspace_id else {},
            )
            prep = nutbot.prepare(
                principal, game, workspace_id, {"message": experiment_ai.task_prompt(task)}
            )
            chat_id = prep["chat"]["id"]
            async for event in nutbot.stream(prep):
                if event.get("type") == "error":
                    error = str(event.get("message") or "The planner failed")
        except HTTPException as exception:
            error = str(exception.detail)
        except Exception:
            logger.exception("Could not run the experiment planner")
            error = "The planner failed"
        await asyncio.to_thread(
            experiment_ai.finish_task,
            storage,
            task["id"],
            "failed" if error else "done",
            chat_id,
            error,
        )

    @asynccontextmanager
    async def lifespan(app):
        with ExitStack() as connections:
            app.state.clickhouse = connections.enter_context(ch.connect(settings))
            storage.bind(app.state.clickhouse)
            nutbot.clickhouse = app.state.clickhouse
            storage.initialize()
            if admin:
                materialize.install_record_control(storage)
                accounts.initialize()
                close_old_key_requests()
                nutbot.initialize()
                mcp_keys.initialize()
                try:
                    storage.usage.initialize()
                except Exception as error:
                    storage.usage.complain("initialize", error)
                # Signal the loop and await any in-flight write before the shutdown flush.
                stop = asyncio.Event()
                from . import experiment_ai
                from .experiment_pass import run

                experiment_ai.recover_tasks(storage)

                flusher = asyncio.create_task(usage_loop(stop))
                rollout = asyncio.create_task(run(storage, stop))
                planner = (
                    asyncio.create_task(planner_loop(stop)) if settings.nutbot_enabled else None
                )
                try:
                    yield
                finally:
                    stop.set()
                    await asyncio.gather(flusher, rollout)
                    if planner is not None:
                        await planner
                    await asyncio.to_thread(storage.usage.drain)
            else:
                close_old_key_requests()
                stop = asyncio.Event()

                async def config_stats_loop():
                    while not stop.is_set():
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=30)
                        except TimeoutError:
                            await asyncio.to_thread(config_stats.flush, app.state.clickhouse)

                flusher = asyncio.create_task(config_stats_loop())
                try:
                    yield
                finally:
                    stop.set()
                    await flusher
                    await asyncio.to_thread(config_stats.flush, app.state.clickhouse)

    def current(request: Request) -> Principal:
        """Who is calling; for game routes, also whether they may see that game."""
        principal = accounts.authenticate(request)
        request.state.principal = principal
        game_id = request.path_params.get("game_id")
        if game_id and not accounts.can_see_game(principal, str(game_id)):
            raise HTTPException(404, "Game not found")  # same answer as for a game that isn't there
        request.state.usage_game_id = game_id or ""
        return principal

    Current = Annotated[Principal, Depends(current)]

    def manager(request: Request, principal: Current) -> Principal:
        """Admins, or the lead of the workspace the game in the URL belongs to."""
        game_id = request.path_params.get("game_id")
        workspace_id = accounts.workspace_of_game(str(game_id)) if game_id else None
        if not workspace_id or not principal.manages_games_in(workspace_id):
            raise HTTPException(403, "Only admins and team leads can do this")
        return principal

    def team_admin(principal: Current) -> Principal:
        if not principal.manages_team:
            raise HTTPException(403, "Only the admin can do this")
        return principal

    Manager = Annotated[Principal, Depends(manager)]
    TeamAdmin = Annotated[Principal, Depends(team_admin)]

    def bounds(period, selected_date, end_date):
        if period == "custom":
            if end_date is None or end_date < selected_date:
                raise HTTPException(400, "Choose an end date on or after the start date")
            if (end_date - selected_date).days > 365:
                raise HTTPException(400, "Choose a range of 366 days or fewer")
        return period_bounds(period, selected_date, end_date)

    app = FastAPI(
        title="AVN Analytics Admin" if admin else "AVN Analytics Ingest",
        version="0.2.8",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.storage = storage
    app.state.accounts = accounts
    app.state.nutbot = nutbot
    app.state.connect = connect
    app.state.config_stats = config_stats
    if admin:
        app.state.read_cache = read_cache
        app.add_middleware(usage.UsageMiddleware, usage=storage.usage)
    app.add_middleware(BodyLimit, max_bytes=settings.max_body_bytes)

    @app.exception_handler(StarletteHTTPException)
    async def usage_http_error(request, exception):
        usage.note(outcome=usage.outcome_for(exception.status_code, exception.detail))
        if not admin and request.url.path == "/v1/config":
            game_id = getattr(request.state, "game_id", None)
            meta = getattr(request.state, "config_stats_meta", {})
            if game_id and getattr(request.state, "config_stats_enabled", False):
                outcome = (
                    "rate_limited"
                    if exception.status_code == 429
                    else "refused"
                    if exception.status_code in (401, 403)
                    else "error"
                )
                note_config_stats(game_id, meta, outcome, player=meta.get("player"))
        return await http_exception_handler(request, exception)

    @app.exception_handler(RequestValidationError)
    async def invalid_payload(request, exception):
        errors = [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exception.errors()
        ]
        game_id = getattr(request.state, "game_id", None)
        if game_id:
            await run_in_threadpool(note_rejected, game_id, exception.body, request.headers)
        return JSONResponse({"detail": "Invalid request", "errors": errors}, status_code=400)

    def note_rejected(game_id, body, headers):
        """Count a refused batch for the Data quality table. It must never change the answer."""
        context = body.get("context") if isinstance(body, dict) else None
        context = context if isinstance(context, dict) else {}

        def text(name):
            value = context.get(name)
            return value if isinstance(value, str) and 0 < len(value) <= 128 else None

        delivery = delivery_path(headers.get("x-avn-delivery"))
        try:
            storage.record_rejected(game_id, text("platform"), text("app_version"), delivery)
        except ClickHouseError as error:
            logger.warning("Could not count a rejected batch: %s", type(error).__name__)

    @app.exception_handler(ch.QueryStopped)
    async def query_stopped(request, error):
        logger.warning("ClickHouse read %s stopped (%s)", error.query_id, error.reason)
        return JSONResponse(
            {"detail": "This took too long to work out. Try a shorter range or fewer filters."},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(ClickHouseError)
    async def clickhouse_unavailable(request, exception):
        logger.error(
            "ClickHouse operation failed (%s, code %s)",
            type(exception).__name__,
            getattr(exception, "code", None),
        )
        return JSONResponse(
            {"detail": "Storage temporarily unavailable"},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(OSError)
    async def filesystem_unavailable(request, exception):
        logger.error("Filesystem operation failed: %s", type(exception).__name__)
        return JSONResponse(
            {"detail": "Storage temporarily unavailable"},
            status_code=503,
            headers={"Retry-After": "60"},
        )

    @app.get("/healthz", dependencies=[Depends(current)] if admin else [])
    def healthz():
        storage.list_games()
        return {"status": "ok", "server_ts": timestamp()}

    if not admin:

        def authorize(request: Request, x_api_key: Annotated[str | None, Header()] = None):
            request.state.game_id = storage.authorize_ingest(x_api_key)
            return request.state.game_id

        # The editor plugin's "is my game sending data?" check, on the path the proxy already routes
        # to this app. The same key check as POST; its own limit (one a second per key), not the
        # key's batch budget. Never on the admin app (GET /v1/events is not defined there).
        status_calls = {}
        status_lock = threading.Lock()
        app.state.status_calls = status_calls

        def status_authorize(request: Request, x_api_key: Annotated[str | None, Header()] = None):
            game_id = storage.authorize_ingest(x_api_key, counted=False)
            now = time.monotonic()
            with status_lock:
                wait = 1 - (now - status_calls.get(game_id, -10))
                if wait > 0:
                    raise HTTPException(
                        429, "Rate limit exceeded", headers={"Retry-After": str(max(1, ceil(wait)))}
                    )
                if len(status_calls) > 10_000:
                    status_calls.clear()
                status_calls[game_id] = now
            return game_id

        @app.get("/v1/events")
        def events_status(game_id: Annotated[str, Depends(status_authorize)]):
            return JSONResponse(
                storage.events_status(game_id), headers={"Cache-Control": "no-store"}
            )

        config_cache = remote_config.SnapshotCache()
        config_limiter = remote_config.PlayerLimiter()

        @app.post("/v1/config")
        def remote_config_answer(
            body: ConfigRequest,
            request: Request,
            x_api_key: Annotated[str | None, Header()] = None,
            cf_ipcountry: Annotated[str | None, Header()] = None,
            if_none_match: Annotated[str | None, Header()] = None,
        ):
            game_id = storage.authorize_ingest(x_api_key, counted=False)
            payload = body.model_dump()
            request.state.game_id = game_id
            request.state.config_stats_meta = {
                **payload,
                "player": remote_config.player_of(payload),
            }
            enabled = features.enabled(storage, game_id)
            request.state.config_stats_enabled = enabled
            if not config_limiter.allow(game_id, remote_config.player_of(payload)):
                raise HTTPException(429, "Too many config requests", headers={"Retry-After": "60"})
            # Off is an answer, not an error: the game drops the values it had cached.
            if enabled:
                try:
                    answer = remote_config.answer(
                        storage, config_cache, game_id, payload, normalize_country(cf_ipcountry)
                    )
                except StarletteHTTPException:
                    raise
                except Exception:
                    note_config_stats(
                        game_id,
                        payload,
                        "error",
                        player=remote_config.player_of(payload),
                    )
                    raise
            else:
                answer = remote_config.empty_answer(3600, off=True)
                answer.update(_sources={}, _outcome="no_config")
            sources = answer.pop("_sources", {})
            outcome = answer.pop("_outcome", "served")
            tag = remote_config.etag(answer)
            not_modified = tag in (if_none_match, (body.have or {}).get("etag"))
            if enabled:
                note_config_stats(
                    game_id,
                    payload,
                    outcome,
                    version=answer.get("config_version", 0),
                    variables={} if not_modified else sources,
                    player=remote_config.player_of(payload),
                )
            if not_modified:
                return Response(status_code=304, headers={"ETag": tag})
            return JSONResponse(
                {**answer, "etag": tag}, headers={"ETag": tag, "Cache-Control": "no-store"}
            )

        @app.post("/v1/events")
        def ingest(
            batch: Batch,
            game_id: Annotated[str, Depends(authorize)],
            cf_ipcountry: Annotated[str | None, Header()] = None,
            x_avn_delivery: Annotated[str | None, Header()] = None,
        ):
            result = storage.ingest(
                game_id,
                batch,
                country=normalize_country(cf_ipcountry),
                delivery=delivery_path(x_avn_delivery),
            )
            storage.note_sdk(game_id, batch.context)
            return result

        # The editor plugin's one call (docs/connect.md): the provisioning token is its only login.
        # The token is checked as a dependency, which FastAPI runs before it checks the body.
        def provisioning_token(
            request: Request,
            x_avn_provision_token: Annotated[str | None, Header()] = None,
        ):
            return connect.authenticate((x_avn_provision_token or "").strip(), client_ip(request))

        # Also at /v1/provision: a path the admin website never uses, so a proxy that serves both
        # apps on one address can send it to this app by path alone (GET /v1/connect is the
        # website's Requests page).
        @app.post("/v1/provision", dependencies=[Depends(provisioning_token)])
        @app.post("/v1/connect", dependencies=[Depends(provisioning_token)])
        def connect_game(body: ConnectBody, request: Request):
            status, answer = connect.connect(
                body, ip=client_ip(request), base_url=str(request.base_url)
            )
            return JSONResponse(answer, status, headers={"Cache-Control": "no-store"})

        # What changed in a build, sent by the editor plugin after building it (docs/history.md).
        # The same token as connecting: the game's own key ships inside the build.
        @app.post("/v1/releases", dependencies=[Depends(provisioning_token)])
        def report_release(body: releases.ReleaseBody):
            game = connect.game_for(body.platform, body.bundle_id)
            if game is None:
                raise HTTPException(404, "No game with this bundle ID and platform is connected")
            return releases.record_release(storage, game["id"], body)

        # Approve / Deny buttons of the push notification: signed, short-lived, one request.
        @app.post("/v1/connect/actions/{request_id}/{action}/{expires}/{signature}")
        def connect_action(
            request: Request, request_id: str, action: str, expires: str, signature: str
        ):
            return JSONResponse(
                connect.run_action(request_id, action, expires, signature, ip=client_ip(request)),
                headers={"Cache-Control": "no-store"},
            )

        return app

    admin_api = APIRouter(dependencies=[Depends(current)], route_class=AdminRoute)
    add_website(app)
    # Compress answers and the website's files for browsers that accept it: JSON and scripts
    # shrink to a fifth or less. Streams (NutBot's answers, MCP events) go out as they are, so
    # every line still arrives at once; files that are compressed already are left alone.
    app.add_middleware(
        GZipMiddleware,
        minimum_size=1024,
        compresslevel=5,
        exclude_content_types=(
            *DEFAULT_EXCLUDED_CONTENT_TYPES,
            "application/x-ndjson",
            "application/octet-stream",
        ),
    )

    # The agent CLI that NutBot starts calls back here with a one-off token.
    def mcp_caller(request: Request):
        host = request.client.host if request.client else ""
        token = request.headers.get("authorization", "")
        if host not in ("127.0.0.1", "::1") or not token.lower().startswith("bearer "):
            raise HTTPException(403, "Not available")
        return token[7:].strip()

    @app.post("/nutbot/mcp", include_in_schema=False)
    async def nutbot_mcp(request: Request):
        token = mcp_caller(request)
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": "Invalid JSON"}, 400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Batches are not supported"}, 400)
        status, reply = await asyncio.to_thread(nutbot.mcp, token, payload)
        return Response(status_code=202) if reply is None else JSONResponse(reply, status)

    @app.get("/nutbot/mcp", include_in_schema=False)
    def nutbot_mcp_stream(request: Request):
        mcp_caller(request)
        return Response(status_code=405, headers={"Allow": "POST"})

    # ---- the read-only MCP server for outside agents: the key is the login (see mcp_keys.py)

    async def mcp_call(request: Request, url_secret: str | None):
        if not settings.mcp_enabled:
            raise HTTPException(404, "Not found")
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            key = await asyncio.to_thread(mcp_keys.find, header[7:])
        elif url_secret:
            key = await asyncio.to_thread(mcp_keys.find, url_secret, from_url=True)
        else:
            key = None
        if key is None:
            return JSONResponse(
                {"error": "A valid MCP key is needed"},
                401,
                headers={"WWW-Authenticate": 'Bearer realm="avn-analytics"'},
            )
        usage.note(actor=key["name"])
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": "Invalid JSON"}, 400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "Batches are not supported"}, 400)
        status, reply = await asyncio.to_thread(mcp_server.handle, key, payload)
        if reply and "error" in reply:
            usage.note(outcome="error")
        return Response(status_code=202) if reply is None else JSONResponse(reply, status)

    @app.post("/mcp", include_in_schema=False)
    async def mcp_with_header(request: Request):
        return await mcp_call(request, None)

    @app.post("/mcp/{url_secret}", include_in_schema=False)
    async def mcp_with_link(request: Request, url_secret: str):
        return await mcp_call(request, url_secret)

    @app.get("/mcp", include_in_schema=False)
    @app.get("/mcp/{url_secret}", include_in_schema=False)
    def mcp_stream(url_secret: str = ""):
        return Response(status_code=405, headers={"Allow": "POST"})

    def mcp_key_view(request: Request, key):
        base = settings.mcp_public_url or str(request.base_url).rstrip("/")
        return {
            **key,
            "endpoint": f"{base}/mcp",
            "link": f"{base}/mcp/{key['secret']}" if key["url_access"] else None,
            "workspaces": len(key["workspace_ids"]),
            "games": len(mcp_keys.games(key)),
        }

    @admin_api.get("/v1/mcp-keys")
    def list_mcp_keys(request: Request, principal: TeamAdmin):
        return {
            "enabled": settings.mcp_enabled,
            "keys": [mcp_key_view(request, key) for key in mcp_keys.list()],
        }

    @admin_api.post("/v1/mcp-keys", status_code=201)
    def create_mcp_key(request: Request, body: McpKeyCreate, principal: TeamAdmin):
        key = mcp_keys.create(
            principal,
            body.name,
            [str(item) for item in body.workspace_ids],
            [str(item) for item in body.game_ids],
            body.url_access,
            body.can_write,
            body.can_run_tests,
            body.can_edit_config,
        )
        return mcp_key_view(request, key)

    @admin_api.patch("/v1/mcp-keys/{key_id}")
    def update_mcp_key(request: Request, key_id: UUID, body: McpKeyUpdate, principal: TeamAdmin):
        changes = body.model_dump(exclude_none=True)
        for field in ("workspace_ids", "game_ids"):
            if field in changes:
                changes[field] = [str(item) for item in changes[field]]
        return mcp_key_view(request, mcp_keys.update(principal, str(key_id), changes))

    @admin_api.post("/v1/mcp-keys/{key_id}/regenerate")
    def regenerate_mcp_key(request: Request, key_id: UUID, principal: TeamAdmin):
        return mcp_key_view(request, mcp_keys.regenerate(principal, str(key_id)))

    @admin_api.delete("/v1/mcp-keys/{key_id}", status_code=204)
    def delete_mcp_key(key_id: UUID, principal: TeamAdmin):
        mcp_keys.delete(principal, str(key_id))

    # ---- Connect to AVN Analytics: the provisioning token and the requests (admins only)

    def connect_overview(response: Response):
        response.headers["Cache-Control"] = "no-store"
        base = settings.public_ingest_url or None
        return {
            "token": connect.token_view(),
            "endpoint": f"{base}/v1/provision" if base else None,
            "push": {
                "ntfy": connect.push_on,
                "actions": connect.push_on and bool(settings.public_ingest_url),
                "open_link": connect.push_on and bool(settings.connect_admin_url),
            },
            "requests": connect.list_requests(),
        }

    @admin_api.get("/v1/connect")
    def connect_state(response: Response, principal: TeamAdmin):
        usage.mark("registry")
        return connect_overview(response)

    @admin_api.post("/v1/connect/token", status_code=201)
    def connect_token_make(response: Response, principal: TeamAdmin):
        """Make the token, or replace it: the old one stops working."""
        response.headers["Cache-Control"] = "no-store"
        return connect.issue_token(principal)

    @admin_api.get("/v1/connect/token")
    def connect_token_text(response: Response, principal: TeamAdmin):
        """The active token's text, for the admin's Show and Copy. Never part of a list read."""
        response.headers["Cache-Control"] = "no-store"
        return connect.token_text(principal)

    @admin_api.post("/v1/connect/secret/rotate")
    def connect_secret_rotate(response: Response, principal: TeamAdmin):
        response.headers["Cache-Control"] = "no-store"
        return connect.rotate_secret(principal)

    @admin_api.delete("/v1/connect/token")
    def connect_token_revoke(response: Response, principal: TeamAdmin):
        response.headers["Cache-Control"] = "no-store"
        return connect.revoke_token(principal)

    @admin_api.post("/v1/connect/requests/{request_id}/approve")
    def connect_approve(
        request_id: UUID, principal: TeamAdmin, body: ConnectDecision | None = None
    ):
        workspace = body.workspace_id if body else None
        return connect.decide(str(request_id), "approve", principal, workspace_id=workspace)

    @admin_api.post("/v1/connect/requests/{request_id}/deny")
    def connect_deny(request_id: UUID, principal: TeamAdmin):
        return connect.decide(str(request_id), "deny", principal)

    @admin_api.patch("/v1/connect/requests/{request_id}")
    def connect_edit(request_id: UUID, body: ConnectEdit, principal: TeamAdmin):
        return connect.edit(str(request_id), body.model_dump(exclude_none=True), principal)

    @admin_api.put("/v1/connect/requests/{request_id}/icon")
    async def connect_icon_set(request_id: UUID, request: Request, principal: TeamAdmin):
        return connect.set_icon(str(request_id), await request.body(), principal)

    @admin_api.get("/v1/connect/requests/{request_id}/icon")
    def connect_icon(request_id: UUID, principal: TeamAdmin):
        return FileResponse(
            connect.icon_path(str(request_id)),
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @admin_api.get("/v1/nutbot")
    async def nutbot_status(principal: Current):
        return await nutbot.describe()

    @admin_api.get("/v1/nutbot/limits")
    async def nutbot_limits(principal: Current, refresh: bool = False):
        return await nutbot.limits_view(force=refresh)

    @admin_api.get("/v1/nutbot/usage")
    def nutbot_usage(principal: Current, days: int = 7, everyone: bool = False):
        days = max(1, min(days, 90))
        if everyone and not principal.is_admin:
            raise HTTPException(403, "Only the admin can see everyone's usage")
        return nutbot.chats.usage(None if everyone else principal.email, days)

    def nutbot_user(principal, game_id):
        workspace_id = accounts.workspace_of_game(str(game_id))
        if not workspace_id or not accounts.can_use_nutbot(principal, workspace_id):
            raise HTTPException(403, "NutBot isn't switched on for you in this workspace")
        return workspace_id

    def own_chat(principal, game_id, chat_id):
        chat = nutbot.chats.get(str(chat_id), principal.email)
        if chat is None or chat["game_id"] != str(game_id):
            raise HTTPException(404, "That chat doesn't exist")
        return chat

    @admin_api.get("/v1/games/{game_id}/nutbot/chats")
    def nutbot_chats(game_id: UUID, principal: Current):
        nutbot_user(principal, game_id)
        return {"chats": nutbot.chats.list(str(game_id), principal.email)}

    @admin_api.post("/v1/games/{game_id}/nutbot/chats", status_code=201)
    def nutbot_chat_create(game_id: UUID, body: NutBotChatCreate, principal: Current):
        nutbot_user(principal, game_id)
        storage.get_game(str(game_id))
        spec = nutbot._spec(body.harness)
        return nutbot.chats.create(
            str(game_id), principal.email, spec.id, nutbot.model_for(spec, body.model), body.title
        )

    @admin_api.get("/v1/games/{game_id}/nutbot/chats/{chat_id}")
    def nutbot_chat_read(game_id: UUID, chat_id: UUID, principal: Current):
        nutbot_user(principal, game_id)
        chat = own_chat(principal, game_id, chat_id)
        return {"chat": chat, "messages": nutbot.chats.messages(chat["id"])}

    @admin_api.get("/v1/games/{game_id}/nutbot/chats/{chat_id}/trace")
    def nutbot_chat_trace(game_id: UUID, chat_id: UUID, principal: Current):
        """What the agent called and what came back, for finding out why an answer went wrong."""
        nutbot_user(principal, game_id)
        if not principal.is_admin:
            raise HTTPException(403, "Only the admin can read a chat's trace")
        chat = own_chat(principal, game_id, chat_id)
        return {"chat": chat, "messages": nutbot.chats.messages(chat["id"], with_trace=True)}

    @admin_api.patch("/v1/games/{game_id}/nutbot/chats/{chat_id}")
    def nutbot_chat_rename(
        game_id: UUID, chat_id: UUID, body: NutBotChatRename, principal: Current
    ):
        nutbot_user(principal, game_id)
        own_chat(principal, game_id, chat_id)
        nutbot.chats.rename(str(chat_id), principal.email, body.title)
        return {"status": "saved"}

    @admin_api.delete("/v1/games/{game_id}/nutbot/chats/{chat_id}")
    def nutbot_chat_delete(game_id: UUID, chat_id: UUID, principal: Current):
        nutbot_user(principal, game_id)
        own_chat(principal, game_id, chat_id)
        nutbot.chats.delete(str(chat_id), principal.email)
        return {"status": "deleted"}

    @admin_api.post("/v1/games/{game_id}/nutbot/chats/{chat_id}/restore")
    def nutbot_chat_restore(game_id: UUID, chat_id: UUID, principal: Current):
        nutbot_user(principal, game_id)
        if not nutbot.chats.restore(str(chat_id), principal.email):
            raise HTTPException(404, "That chat can't be restored")
        return {"status": "restored"}

    @admin_api.post("/v1/games/{game_id}/nutbot/chat")
    async def nutbot_chat(game_id: UUID, body: NutBotChat, principal: Current):
        workspace_id = nutbot_user(principal, game_id)
        game = storage.get_game(str(game_id))
        prepared = nutbot.prepare(principal, game, workspace_id, body.model_dump(mode="json"))

        async def lines():
            async with aclosing(nutbot.stream(prepared)) as events:
                async for event in events:
                    yield json.dumps(event, ensure_ascii=False, default=str) + "\n"

        return _NutBotResponse(
            lines(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @admin_api.get("/v1/nutbot/skills")
    def nutbot_skills(principal: Current):
        return {"skills": nutbot_commands.listing()}

    def own_report(principal, game_id, report_id, workspace_id):
        report = nutbot.reports.get(str(report_id), str(game_id))
        if report is None:
            raise HTTPException(404, "That report doesn't exist")
        if report["email"] != principal.email and not (
            principal.is_admin or principal.manages_games_in(workspace_id)
        ):
            raise HTTPException(403, "Only its author or a team lead can change this report")
        return report

    @admin_api.get("/v1/games/{game_id}/nutbot/reports")
    def nutbot_reports(game_id: UUID, principal: Current, pinned: bool = False):
        nutbot_user(principal, game_id)
        return {"reports": nutbot.reports.list(str(game_id), pinned=pinned)}

    @admin_api.post("/v1/games/{game_id}/nutbot/reports", status_code=201)
    def nutbot_report_create(game_id: UUID, body: NutBotReportCreate, principal: Current):
        nutbot_user(principal, game_id)
        report = nutbot.reports.create(
            str(game_id),
            principal.email,
            body.title,
            body.body,
            body.headline.model_dump() if body.headline else None,
            str(body.chat_id or ""),
        )
        accounts.audit(principal, "nutbot.report", str(game_id), report["title"])
        return report

    @admin_api.get("/v1/games/{game_id}/nutbot/reports/{report_id}")
    def nutbot_report_read(game_id: UUID, report_id: UUID, principal: Current):
        nutbot_user(principal, game_id)
        report = nutbot.reports.get(str(report_id), str(game_id))
        if report is None:
            raise HTTPException(404, "That report doesn't exist")
        return report

    @admin_api.patch("/v1/games/{game_id}/nutbot/reports/{report_id}")
    def nutbot_report_change(
        game_id: UUID, report_id: UUID, body: NutBotReportChange, principal: Current
    ):
        workspace_id = nutbot_user(principal, game_id)
        own_report(principal, game_id, report_id, workspace_id)
        return nutbot.reports.update(str(report_id), str(game_id), body.title, body.pinned)

    @admin_api.delete("/v1/games/{game_id}/nutbot/reports/{report_id}", status_code=204)
    def nutbot_report_delete(game_id: UUID, report_id: UUID, principal: Current):
        workspace_id = nutbot_user(principal, game_id)
        own_report(principal, game_id, report_id, workspace_id)
        nutbot.reports.delete(str(report_id), str(game_id))

    @admin_api.post("/v1/games/{game_id}/nutbot/reports/{report_id}/restore")
    def nutbot_report_restore(game_id: UUID, report_id: UUID, principal: Current):
        workspace_id = nutbot_user(principal, game_id)
        report = nutbot.reports.get(str(report_id), str(game_id), include_deleted=True)
        if report is None or (
            report["email"] != principal.email
            and not (principal.is_admin or principal.manages_games_in(workspace_id))
        ):
            raise HTTPException(404, "That report doesn't exist")
        if not nutbot.reports.restore(str(report_id), str(game_id)):
            raise HTTPException(404, "That report can't come back any more")
        return nutbot.reports.get(str(report_id), str(game_id))

    @admin_api.patch("/v1/workspaces/{workspace_id}/nutbot")
    def set_workspace_nutbot(workspace_id: UUID, body: WorkspaceNutBot, principal: TeamAdmin):
        accounts.set_nutbot_access(principal, str(workspace_id), body.access)
        return {"status": "saved", "access": body.access}

    @admin_api.get("/v1/me")
    def me(principal: Current):
        usage.mark("registry")
        waiting = {"pending_requests": connect.pending_count()} if principal.is_admin else {}
        return {
            **waiting,
            "email": principal.email,
            "name": principal.name,
            "is_admin": principal.is_admin,
            "source": principal.source,
            "can_manage_team": principal.manages_team,
            "workspaces": accounts.workspaces_for(principal),
        }

    def game_list_scope(principal: Current, workspace: UUID | None = None):
        workspace_id = accounts.pick_workspace(principal, str(workspace) if workspace else None)
        return workspace_id, accounts.game_grants(principal, workspace_id)

    GameListScope = Annotated[tuple[str, tuple[str, ...] | None], Depends(game_list_scope)]

    @admin_api.get("/v1/overview")
    def overview(
        scope: GameListScope,
        totals: bool = True,
        tz_offset: Annotated[int, Query(ge=-840, le=840)] = 0,
    ):
        workspace_id, grants = scope
        visible = {game["id"] for game in accounts.visible_games(workspace_id, grants)}
        usage.mark("raw" if totals and visible else "registry")
        result = website_overview(storage, visible, tz_offset, totals=totals, clickhouse=ch_reads())
        result["workspace"] = workspace_id
        result["analytics_thresholds"] = accounts.analytics_thresholds(workspace_id)
        return result

    @admin_api.get("/openapi.json")
    def schema():
        return app.openapi()

    @admin_api.get("/v1/games")
    def list_games(scope: GameListScope):
        usage.mark("registry")
        return [features.mark(storage, dict(game)) for game in accounts.visible_games(*scope)]

    @admin_api.get("/v1/experimental")
    def experimental_features(principal: TeamAdmin):
        usage.mark("registry")
        return features.listing(storage, storage.list_games())

    @admin_api.put("/v1/games/{game_id}/features/{feature}")
    def set_feature(game_id: UUID, feature: str, body: FeatureSwitch, principal: TeamAdmin):
        result = features.set_enabled(storage, str(game_id), feature, body.enabled, principal.email)
        action = "feature.on" if body.enabled else "feature.off"
        accounts.audit(principal, action, str(game_id), feature)
        return result

    @admin_api.post("/v1/games", status_code=201)
    def register_game(game: GameCreate, response: Response, principal: Current):
        response.headers["Cache-Control"] = "no-store"
        workspace_id = accounts.pick_workspace(
            principal, str(game.workspace_id) if game.workspace_id else None
        )
        if not principal.manages_games_in(workspace_id):
            raise HTTPException(403, "Only admins and team leads can do this")
        registered = storage.register_game(game, workspace_id)
        accounts.audit(
            principal, "game.register", registered["id"], f"{game.name} ({game.platform})"
        )
        return registered

    @admin_api.get("/v1/games/{game_id}")
    def game_details(game_id: UUID):
        return storage.game_details(str(game_id))

    @admin_api.patch("/v1/games/{game_id}/analytics-thresholds")
    def set_game_analytics_thresholds(
        game_id: UUID, update: AnalyticsThresholdOverrides, principal: Manager
    ):
        result = storage.set_analytics_thresholds(str(game_id), update)
        accounts.audit(principal, "game.analytics", str(game_id))
        return result

    @admin_api.get("/v1/workspaces/{workspace_id}/analytics-thresholds")
    def workspace_analytics_thresholds(workspace_id: UUID, principal: Current):
        if not principal.sees_workspace(str(workspace_id)):
            raise HTTPException(404, "Workspace not found")
        return accounts.analytics_thresholds(str(workspace_id))

    @admin_api.patch("/v1/workspaces/{workspace_id}/analytics-thresholds")
    def set_workspace_analytics_thresholds(
        workspace_id: UUID, update: AnalyticsThresholds, principal: TeamAdmin
    ):
        return accounts.set_analytics_thresholds(principal, str(workspace_id), update)

    @admin_api.get("/v1/games/{game_id}/environment-fixes")
    def list_environment_fixes(game_id: UUID):
        return insights.environment_fixes(storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/environment-fixes", status_code=201)
    def add_environment_fix(game_id: UUID, fix: EnvironmentFix, principal: Manager):
        result = insights.add_environment_fix(storage, str(game_id), fix.model_dump())
        detail = f"{fix.from_environment} → {fix.to_environment}" + (
            f" · {fix.app_version}" if fix.app_version else ""
        )
        accounts.audit(principal, "environment.fix", str(game_id), detail)
        return result

    @admin_api.delete("/v1/games/{game_id}/environment-fixes/{fix_id}", status_code=204)
    def delete_environment_fix(game_id: UUID, fix_id: int, principal: Manager):
        insights.delete_environment_fix(storage, str(game_id), fix_id)
        accounts.audit(principal, "environment.unfix", str(game_id), str(fix_id))

    @admin_api.get("/v1/games/{game_id}/versions")
    def list_versions(game_id: UUID, principal: Current):
        return on_ch(ch_versions.versions, str(game_id))()

    @admin_api.post("/v1/games/{game_id}/versions/delete", status_code=202)
    def delete_versions(game_id: UUID, body: DeleteVersions, principal: Manager):
        game = str(game_id)
        listed = ", ".join(sorted(body.versions))

        def done(removed):
            accounts.audit(principal, "events.deleted", game, f"{removed} · {listed}")

        result = cleanup.start(
            storage,
            game,
            body.versions,
            body.confirm,
            done,
            clickhouse=ch_reads(),
            finished=lambda: read_cache.invalidate(game),
        )
        accounts.audit(principal, "events.delete", game, listed)
        return result

    @admin_api.patch("/v1/games/{game_id}")
    def update_game(game_id: UUID, update: GameUpdate, principal: Manager):
        changes = ", ".join(sorted(update.model_dump(exclude_none=True)))
        result = storage.update_game(str(game_id), update)
        accounts.audit(principal, "game.update", str(game_id), changes)
        return result

    @admin_api.delete("/v1/games/{game_id}")
    def delete_game(
        game_id: UUID, principal: Manager, confirm: Annotated[str, Query(max_length=255)] = ""
    ):
        name = storage.get_game(str(game_id))["name"]
        result = storage.delete_game(str(game_id), confirm)
        accounts.forget_game(str(game_id))
        accounts.audit(principal, "game.delete", str(game_id), name)
        return result

    @admin_api.put("/v1/games/{game_id}/icon")
    async def set_icon(game_id: UUID, request: Request, principal: Manager):
        result = storage.set_icon(str(game_id), await request.body())
        accounts.audit(principal, "icon.set", str(game_id))
        return result

    @admin_api.delete("/v1/games/{game_id}/icon", status_code=204)
    def clear_icon(game_id: UUID, principal: Manager):
        storage.clear_icon(str(game_id))
        accounts.audit(principal, "icon.clear", str(game_id))

    @admin_api.get("/v1/games/{game_id}/icon")
    def get_icon(game_id: UUID):
        storage.get_game(str(game_id))
        path = storage.icon_path(str(game_id))
        if not path.exists():
            raise HTTPException(404, "No icon")
        # The dashboard adds ?v=<icon_updated_at>, so a new upload gets a new URL.
        return FileResponse(
            path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"}
        )

    @admin_api.get("/v1/games/{game_id}/key")
    def game_key(game_id: UUID, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return storage.game_key(str(game_id))

    @admin_api.post("/v1/games/{game_id}/key/replace")
    def replace_key(game_id: UUID, response: Response, principal: Manager):
        response.headers["Cache-Control"] = "no-store"
        created = storage.replace_key(str(game_id))
        accounts.audit(principal, "key.replace", str(game_id), created["prefix"])
        return created

    @admin_api.put("/v1/games/{game_id}/dictionary/{name}")
    def set_definition(game_id: UUID, name: Name, definition: EventDefinition, principal: Current):
        storage.set_definition(str(game_id), name, definition)
        accounts.audit(principal, "dictionary.set", str(game_id), name)
        return {"status": "saved"}

    @admin_api.delete("/v1/games/{game_id}/dictionary/{name}", status_code=204)
    def delete_definition(game_id: UUID, name: Name, principal: Current):
        storage.delete_definition(str(game_id), name)
        accounts.audit(principal, "dictionary.delete", str(game_id), name)

    @admin_api.get("/v1/games/{game_id}/dictionary")
    def get_dictionary(game_id: UUID):
        return storage.get_dictionary(str(game_id))

    @admin_api.put("/v1/games/{game_id}/dictionary/{name}/mappings")
    def set_event_mappings(game_id: UUID, name: Name, body: EventMappings, principal: Current):
        result = events.set_mappings(
            storage, str(game_id), name, [item.model_dump() for item in body.canonical]
        )
        accounts.audit(principal, "dictionary.mapping", str(game_id), name)
        return {"canonical": result}

    @admin_api.get("/v1/games/{game_id}/mappings")
    def get_mappings(game_id: UUID, version: str = ""):
        return on_ch(ch_dictionary.mappings, str(game_id), version)()

    @admin_api.get("/v1/games/{game_id}/mappings/status")
    def get_mapping_status(game_id: UUID):
        # Not cached: Event setup uses it to tell whether the events someone just sent have arrived.
        return on_ch(ch_mappings_status.mapping_status, str(game_id))()

    @admin_api.post("/v1/games/{game_id}/mappings/preview")
    def preview_mapping(game_id: UUID, body: MappingPreview):
        return on_ch(ch_dictionary.preview, str(game_id), body.event, body.rule.model_dump())()

    @admin_api.post("/v1/games/{game_id}/dictionary/import/prepare")
    def prepare_dictionary_import(game_id: UUID, body: ImportPrepare):
        return on_ch(ch_dictionary.prepare, str(game_id), body.options)()

    @admin_api.post("/v1/games/{game_id}/dictionary/import")
    def dictionary_import_run(game_id: UUID, body: ImportRequest, principal: Current):
        result = on_ch(ch_dictionary.run, str(game_id), body, principal)()
        if result["applied"]:
            accounts.audit(
                principal,
                "dictionary.import",
                str(game_id),
                f"{result['batch_id']}: {result['summary']['fields_changed']} fields",
            )
        return result

    @admin_api.get("/v1/games/{game_id}/dictionary/imports")
    def dictionary_imports(game_id: UUID):
        return dictionary_import.history(storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/dictionary/imports/{batch_id}/undo")
    def dictionary_import_undo(game_id: UUID, batch_id: UUID, principal: Current):
        result = dictionary_import.undo(storage, str(game_id), str(batch_id))
        accounts.audit(principal, "dictionary.import_undo", str(game_id), str(batch_id))
        return result

    def workspace_seen(principal, workspace_id):
        if not principal.sees_workspace(workspace_id):
            raise HTTPException(404, "Workspace not found")
        return workspace_id

    def workspace_managed(principal, workspace_id):
        if not principal.manages_games_in(workspace_id):
            raise HTTPException(403, "Only admins and team leads can do this")
        return workspace_id

    @admin_api.get("/v1/workspaces/{workspace_id}/standard")
    def workspace_standard(workspace_id: UUID, principal: Current):
        return avn_events_standard.describe(storage, workspace_seen(principal, str(workspace_id)))

    @admin_api.put("/v1/workspaces/{workspace_id}/standard")
    async def upload_standard(workspace_id: UUID, request: Request, principal: Current):
        chosen = workspace_managed(principal, str(workspace_id))
        try:
            version = avn_events_standard.upload(
                storage, chosen, await request.body(), principal.email or principal.name
            )
        except avn_events_standard.StandardError as error:
            raise HTTPException(422, str(error)) from error
        accounts.audit(principal, "standard.upload", None, f"version {version}")
        return avn_events_standard.describe(storage, chosen)

    @admin_api.delete("/v1/workspaces/{workspace_id}/standard")
    def reset_standard(workspace_id: UUID, principal: Current):
        chosen = workspace_managed(principal, str(workspace_id))
        avn_events_standard.reset(storage, chosen)
        accounts.audit(principal, "standard.reset", None, "built-in")
        return avn_events_standard.describe(storage, chosen)

    @admin_api.get("/v1/workspaces/{workspace_id}/standard/download")
    def download_standard(workspace_id: UUID, principal: Current):
        text = avn_events_standard.text_for(storage, workspace_seen(principal, str(workspace_id)))
        return Response(
            avn_events_standard.bundle(text),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="avn-events-setup.zip"',
                "Cache-Control": "no-store",
            },
        )

    @admin_api.get("/v1/games/{game_id}/standard")
    def game_standard(game_id: UUID):
        """Which standard version the game's newest events follow, and the workspace's."""
        storage.get_game(str(game_id))
        workspace_id = accounts.workspace_of_game(str(game_id))
        sent = ch_setup.game_version(ch_reads(), storage, str(game_id))
        current = avn_events_standard.version_of(
            avn_events_standard.text_for(storage, workspace_id)
        )
        return {
            "game_version": sent,
            "workspace_version": current,
            "outdated": sent is not None and current is not None and sent < current,
        }

    @admin_api.get("/v1/sdk")
    def sdk_info():
        return sdk_package.info()

    @admin_api.get("/v1/sdk/download")
    def sdk_download():
        return FileResponse(
            sdk_package.PACKAGE,
            media_type="application/octet-stream",
            filename=sdk_package.FILENAME,
            headers={"Cache-Control": "no-store"},
        )

    @admin_api.get("/v1/games/{game_id}/dictionary/drafts")
    def dictionary_drafts(game_id: UUID):
        return storage.get_drafts(str(game_id))

    @admin_api.post("/v1/games/{game_id}/dictionary/{name}/confirm")
    def confirm_definition(game_id: UUID, name: Name, principal: Current):
        confirmed = storage.confirm_definition(str(game_id), name)
        if confirmed:
            accounts.audit(principal, "dictionary.confirm", str(game_id), name)
        return {"confirmed": confirmed}

    @admin_api.get("/v1/games/{game_id}/dictionary/discovery")
    def dictionary_discovery(game_id: UUID):
        return on_ch(ch_dictionary.discovery, str(game_id))()

    DateParam = Annotated[date, Query(ge=date(1970, 1, 1), le=date(9998, 12, 31))]
    Values = Annotated[list[Annotated[str, Field(max_length=128)]], Query(max_length=100)]

    TimezoneOffset = Annotated[int, Query(ge=-840, le=840)]

    def day_range(start, end, timezone_offset_minutes=0):
        if end < start:
            raise HTTPException(400, "Choose an end date on or after the start date")
        if (end - start).days > 365:
            raise HTTPException(400, "Choose a range of 366 days or fewer")
        zone = timezone(timedelta(minutes=timezone_offset_minutes))
        first = datetime.combine(start, datetime.min.time(), zone).astimezone(UTC)
        after = datetime.combine(end + timedelta(days=1), datetime.min.time(), zone).astimezone(UTC)
        return timestamp(first), timestamp(after)

    def filters(
        env: Values = None,
        not_env: Values = None,
        version: Values = None,
        build: Values = None,
        country: Values = None,
        platform: Values = None,
        not_version: Values = None,
        not_build: Values = None,
        not_country: Values = None,
        not_platform: Values = None,
        source: Values = None,
        campaign: Values = None,
        no_install_record: bool = False,
        paid_installs: bool = False,
        player_group: Annotated[str, Query(max_length=8000)] = "",
    ):
        chosen = Filters(
            environments=env or [],
            exclude_environments=not_env or [],
            app_versions=version or [],
            builds=build or [],
            countries=country or [],
            platforms=platform or [],
            exclude_app_versions=not_version or [],
            exclude_builds=not_build or [],
            exclude_countries=not_country or [],
            exclude_platforms=not_platform or [],
        ).model_dump()
        # Install source (segments.py): players from these media sources or campaigns, or with
        # no install record at all. Only reads that go through insights.where apply it, so the
        # website offers it only on pages whose reads do.
        wanted = {
            **({"media_source": source} if source else {}),
            **({"campaign": campaign} if campaign else {}),
            **({"unattributed": True} if no_install_record else {}),
            **({"attribution_status": ["Non-organic"]} if paid_installs else {}),
        }
        if wanted:
            try:
                chosen["segments"] = segments.parse(wanted)
            except ToolError as error:
                raise HTTPException(400, str(error)) from None
        if player_group:
            try:
                chosen["player_group"] = json.loads(player_group) or []
            except ValueError as error:
                raise HTTPException(400, f"Group: {error}") from None
        return chosen

    Filtered = Annotated[dict, Depends(filters)]

    def resolve_filters(game_id, chosen):
        # Cost and churn player chips can read events too. Resolve them inside the shared read.
        chips = chosen["player_group"]
        if not chips:
            return chosen
        try:
            found = on_ch(ch_players_chips.resolved, str(game_id), chips)()
        except (ValueError, TypeError) as error:
            raise HTTPException(400, f"Group: {error}") from None
        return {**chosen, "player_group": [], "segments": [*chosen.get("segments", []), *found]}

    @admin_api.get("/v1/games/{game_id}/health")
    def game_health(
        game_id: UUID,
        chosen: Filtered,
        selected_date: Annotated[
            date, Query(alias="date", ge=date(1970, 1, 1), le=date(9998, 12, 31))
        ],
        period: Literal["day", "week", "month", "custom"] = "week",
        end_date: Annotated[date | None, Query(ge=date(1970, 1, 1), le=date(9998, 12, 31))] = None,
        basis: Literal["server_ts", "client_ts"] = "server_ts",
    ):
        chosen = resolve_filters(game_id, chosen)
        start, end = bounds(period, selected_date, end_date)
        return ch_health.health(ch_reads(), storage, str(game_id), start, end, basis, chosen)

    @admin_api.get("/v1/games/{game_id}/health/live")
    def game_ingest_meter(game_id: UUID):
        return ingest_meter.ingest_meter(storage, str(game_id), clickhouse=ch_reads())

    @admin_api.get("/v1/health/live")
    def live_ingest_meters(principal: Current, games: Annotated[list[UUID], Query(max_length=100)]):
        game_ids = dict.fromkeys(str(game_id) for game_id in games)
        clickhouse = ch_reads()
        return {
            game_id: ingest_meter.ingest_meter(storage, game_id, clickhouse=clickhouse)
            for game_id in game_ids
            if accounts.can_see_game(principal, game_id)
        }

    @admin_api.get("/v1/games/{game_id}/export")
    def export(
        game_id: UUID,
        principal: Current,
        chosen: Filtered,
        selected_date: Annotated[
            date, Query(alias="date", ge=date(1970, 1, 1), le=date(9998, 12, 31))
        ],
        period: Literal["day", "week", "month", "custom"] = "day",
        basis: Literal["server_ts", "client_ts"] = "server_ts",
        end_date: Annotated[date | None, Query(ge=date(1970, 1, 1), le=date(9998, 12, 31))] = None,
    ):
        chosen = resolve_filters(game_id, chosen)
        bounds(period, selected_date, end_date)
        if not export_slot.acquire(blocking=False):
            raise HTTPException(429, "An export is already running", headers={"Retry-After": "10"})
        try:
            output = build_export(
                storage, str(game_id), period, selected_date, basis, end_date, chosen
            )
        finally:
            export_slot.release()
        accounts.audit(
            principal, "export.download", str(game_id), f"{period} {selected_date} {end_date or ''}"
        )
        return FileResponse(
            output,
            media_type="application/zip",
            filename=f"{game_id}-{period}-{selected_date}"
            + (f"_to_{end_date}" if period == "custom" else "")
            + f"-{basis}.zip",
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(output.unlink, missing_ok=True),
        )

    @admin_api.get("/v1/games/{game_id}/insights/processing")
    def insights_processing(game_id: UUID):
        # Scoped game authorization is inherited from the router. Do not expose global jobs,
        # control revisions, identities, or errors to ordinary game readers.
        storage.get_game(str(game_id))
        desired = materialize.current_control(storage)["desired"]
        return {"paused": desired == "stopped"}

    @admin_api.get("/v1/games/{game_id}/insights/facets")
    def insights_facets(
        game_id: UUID, start: DateParam, end: DateParam, tz_offset: TimezoneOffset = 0
    ):
        return on_ch(
            ch_facets.facets_with_builds, str(game_id), *day_range(start, end, tz_offset)
        )()

    @admin_api.get("/v1/games/{game_id}/insights/summary")
    def insights_summary(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_summary.summary, str(game_id), *days, chosen, tz_offset)()

    @admin_api.get("/v1/games/{game_id}/insights/sessions")
    def insights_sessions(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_sessions.report, str(game_id), *days, chosen, tz_offset)()

    @admin_api.get("/v1/games/{game_id}/insights/retention")
    def insights_retention(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_retention.retention, str(game_id), *days, chosen, tz_offset)()

    # ─── Ads and Acquisition pages (ads.py, acquisition_report.py, costs.py) ───
    def _readable(compute):
        try:
            return compute()
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    @admin_api.get("/v1/games/{game_id}/insights/ads/revenue")
    def insights_ad_revenue(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
        group_by: Annotated[str, Query(max_length=20)] = "format",
        then_by: Annotated[str, Query(max_length=20)] = "",
        player: Annotated[str, Query(max_length=128)] = "",
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return _readable(
            on_ch(
                ch_ads.revenue,
                str(game_id),
                *days,
                chosen,
                group_by,
                40,
                then_by or None,
                player or None,
            )
        )

    @admin_api.get("/v1/games/{game_id}/insights/ads/states")
    def insights_ad_states(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
        player: Annotated[str, Query(max_length=128)] = "",
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_ads.states, str(game_id), *days, chosen, player or None)()

    @admin_api.get("/v1/games/{game_id}/insights/ads/failures")
    def insights_ad_failures(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
        player: Annotated[str, Query(max_length=128)] = "",
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_ads.failures, str(game_id), *days, chosen, player or None)()

    @admin_api.get("/v1/games/{game_id}/insights/ads/failure")
    def insights_ad_failure(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        format: Annotated[str, Query(max_length=40)],
        kind: Annotated[str, Query(max_length=20)],
        reason: Annotated[str, Query(max_length=200)],
        tz_offset: TimezoneOffset = 0,
        player: Annotated[str, Query(max_length=128)] = "",
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return _readable(
            on_ch(
                ch_ads.failure,
                str(game_id),
                *days,
                chosen,
                format,
                kind,
                reason,
                player or None,
            )
        )

    @admin_api.get("/v1/games/{game_id}/insights/ads/delivery")
    def insights_ad_delivery(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_ads.delivery, str(game_id), *days, chosen)()

    @admin_api.get("/v1/games/{game_id}/insights/ads/placements")
    def insights_ad_placements(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)

        return on_ch(ch_ads.placements, str(game_id), *days, chosen)()

    @admin_api.get("/v1/games/{game_id}/insights/ads/creatives")
    def insights_ad_creatives(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_ads.creatives, str(game_id), *days, chosen, 40)()

    @admin_api.get("/v1/games/{game_id}/events/live")
    def events_live(
        game_id: UUID,
        after: Annotated[int | None, Query(ge=0)] = None,
        player: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=ch_setup.MAX_EVENTS)] = 100,
        exclude_player: Annotated[list[str] | None, Query()] = None,
    ):
        """What the game is sending now (ch/pages/setup.py); never cached."""
        return on_ch(
            ch_setup.tail,
            str(game_id),
            after,
            player or None,
            limit,
            excluded=exclude_player,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/performance")
    def insights_performance(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_performance.report, str(game_id), *days, chosen)()

    @admin_api.get("/v1/games/{game_id}/insights/acquisition")
    def insights_acquisition(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        group_by: Annotated[str, Query(max_length=20)] = "campaign",
    ):
        # Install days are UTC days, like the cost service's rows.
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end)
        return _readable(
            on_ch(
                ch_acquisition.report,
                str(game_id),
                *days,
                chosen,
                start,
                end,
                group_by,
            )
        )

    @admin_api.get("/v1/games/{game_id}/insights/acquisition/cohorts")
    def insights_acquisition_cohorts(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        cohort: Annotated[str, Query(max_length=200)] = "",
        cohort_source: Annotated[str, Query(max_length=200)] = "",
    ):
        # cohort: a campaign name or "All paid"; cohort_source: its media source (or, with "All
        # paid", every campaign of that source).
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end)
        return _readable(
            on_ch(
                ch_acquisition.cohorts,
                str(game_id),
                *days,
                chosen,
                start,
                end,
                cohort or None,
                cohort_source or None,
            )
        )

    @admin_api.get("/v1/games/{game_id}/cost-settings")
    def get_cost_settings(game_id: UUID):
        game = storage.get_game(str(game_id))
        return {**costs.settings(storage, game), "configured": bool(settings.cost_api_url)}

    @admin_api.put("/v1/games/{game_id}/cost-settings")
    def put_cost_settings(game_id: UUID, update: CostSettingsUpdate, principal: Manager):
        game = storage.get_game(str(game_id))
        try:
            result = costs.save_settings(
                storage,
                game,
                update.app_id,
                update.goals.model_dump() if update.goals else None,
                update.first_sdk_version,
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        accounts.audit(
            principal, "game.cost_settings", str(game_id), "app ID, first AVN build or return goals"
        )
        return {**result, "configured": bool(settings.cost_api_url)}

    @admin_api.get("/v1/games/{game_id}/insights/catalog")
    def insights_catalog(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_catalog.catalog, str(game_id), *days, chosen)()

    @admin_api.post("/v1/games/{game_id}/insights/funnel")
    def insights_funnel(game_id: UUID, query: FunnelQuery):
        days = day_range(query.start, query.end, query.timezone_offset_minutes)
        body = query.model_dump()
        body["filters"] = on_ch(
            ch_players_chips.apply_filters,
            str(game_id),
            body["filters"],
        )()
        return on_ch(ch_funnel.funnel, str(game_id), *days, body)()

    @admin_api.post("/v1/games/{game_id}/insights/journeys")
    def insights_journeys(game_id: UUID, query: JourneyQuery):
        days = day_range(query.start, query.end, query.timezone_offset_minutes)
        body = query.model_dump()
        body["filters"] = on_ch(
            ch_players_chips.apply_filters,
            str(game_id),
            body["filters"],
        )()
        return on_ch(ch_journeys.journeys_page, str(game_id), *days, body)()

    @admin_api.post("/v1/games/{game_id}/insights/journeys/players")
    def insights_journey_players(game_id: UUID, query: JourneyPlayersQuery):
        days = day_range(query.start, query.end, query.timezone_offset_minutes)
        body = query.model_dump()
        body["filters"] = on_ch(
            ch_players_chips.apply_filters,
            str(game_id),
            body["filters"],
        )()
        return on_ch(ch_journeys.journey_players, str(game_id), *days, body)()

    @admin_api.get("/v1/games/{game_id}/insights/story")
    def insights_story(
        game_id: UUID,
        player: Annotated[str, Query(min_length=1, max_length=128)],
        start: DateParam,
        end: DateParam,
        hidden: bool = False,
        tz_offset: TimezoneOffset = 0,
    ):
        return on_ch(
            ch_story.player_story,
            str(game_id),
            player,
            *day_range(start, end, tz_offset),
            show_hidden=hidden,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/player-summary")
    def insights_player_summary(
        game_id: UUID,
        player: Annotated[str, Query(min_length=1, max_length=128)],
    ):
        return on_ch(
            ch_players_summary.player_summary_page,
            str(game_id),
            player,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/device-specs")
    def insights_device_specs(
        game_id: UUID,
        player: Annotated[str, Query(min_length=1, max_length=128)],
    ):
        try:
            return on_ch(ch_device_specs.for_player, str(game_id), player)()
        except device_specs.DeviceSpecsNotFound as error:
            raise HTTPException(404, str(error)) from error
        except device_specs.DeviceSpecsUnavailable as error:
            raise HTTPException(502, str(error)) from error

    @admin_api.get("/v1/games/{game_id}/insights/events")
    def insights_events(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_events.overview, str(game_id), *days, chosen, tz_offset)()

    @admin_api.post("/v1/games/{game_id}/insights/events/activity")
    def insights_event_activity(game_id: UUID, query: EventActivityQuery):
        return on_ch(
            ch_events.activity,
            str(game_id),
            query.name,
            *day_range(query.start, query.end, query.timezone_offset_minutes),
            on_ch(
                ch_players_chips.apply_filters,
                str(game_id),
                query.filters.model_dump(),
            )(),
            query.conditions.model_dump() if query.conditions else None,
            query.timezone_offset_minutes,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/events/detail")
    def insights_event_detail(
        game_id: UUID,
        name: Name,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(ch_events.detail, str(game_id), name, *days, chosen, tz_offset)()

    @admin_api.post("/v1/games/{game_id}/insights/player-groups")
    def insights_player_groups(game_id: UUID, query: PlayerGroupsQuery):
        days = day_range(query.start, query.end, query.timezone_offset_minutes)
        body = query.model_dump(mode="json")
        return on_ch(ch_player_groups.compare, str(game_id), *days, body)()

    @admin_api.get("/v1/games/{game_id}/insights/levels")
    def insights_levels(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        scope: Literal["all", "first_session"] = "all",
        exclude_returners: bool = False,
        tz_offset: TimezoneOffset = 0,
        limit: Annotated[int, Query(ge=1, le=ch_levels.MAX_PAGE_SIZE)] = ch_levels.PAGE_SIZE,
        offset: Annotated[int, Query(ge=0)] = 0,
        sort: ch_levels.LevelSort = "level",
        level: int | None = None,
        view: ch_levels.LevelView = "table",
        labels: bool = True,
        group_tail: bool = False,
    ):
        chosen = resolve_filters(game_id, chosen)
        return on_ch(
            ch_levels.level_progress,
            str(game_id),
            *day_range(start, end, tz_offset),
            chosen,
            scope,
            exclude_returners=exclude_returners,
            limit=limit,
            offset=offset,
            sort=sort,
            level=level,
            view=view,
            labels=labels,
            group_tail=group_tail,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/levels/difficulty")
    def insights_level_difficulty(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
        min_attempts: Annotated[int, Query(ge=1, le=100_000)] = level_difficulty.MIN_ATTEMPTS,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        return on_ch(
            ch_levels_difficulty.find,
            str(game_id),
            *days,
            chosen,
            min_attempts,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/levels/features")
    def insights_level_features(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        scope: Literal["all", "first_session"] = "all",
        exclude_returners: bool = False,
        tz_offset: TimezoneOffset = 0,
        shape: Literal["rows", "columns"] = "rows",
        group_tail: bool = False,
    ):
        chosen = resolve_filters(game_id, chosen)
        answer = on_ch(
            ch_levels.level_features,
            str(game_id),
            *day_range(start, end, tz_offset),
            chosen,
            scope,
            exclude_returners=exclude_returners,
            group_tail=group_tail,
        )()
        # The website reads columns (ch_levels.features_columns); tools read the rows.
        return ch_levels.features_columns(answer) if shape == "columns" else answer

    @admin_api.get("/v1/games/{game_id}/insights/levels/players")
    def insights_level_players(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        level: Annotated[int, Query(ge=0, le=1_000_000)],
        group: Literal[
            "total_drop",
            "left",
            "finished_stopped",
            "kept_going",
            "straight_on",
            "came_back_later",
            "unknown_progress",
            "stuck",
            "failed",
            "failed_left",
            "failed_kept_playing",
            "started",
            "returning",
            "missing_history",
        ] = "total_drop",
        sort: Literal["exit_at", "tries", "fails"] = "exit_at",
        scope: Literal["all", "first_session"] = "all",
        exclude_returners: bool = False,
        last_action: Annotated[str | None, Query(max_length=500)] = None,
        cause: Annotated[str | None, Query(max_length=200)] = None,
        ending: Annotated[str | None, Query(max_length=100)] = None,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        limit: Annotated[int, Query(ge=1, le=2000)] = 50,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        return on_ch(
            ch_levels.level_players,
            str(game_id),
            *day_range(start, end, tz_offset),
            chosen,
            level,
            group=group,
            offset=offset,
            limit=limit,
            sort=sort,
            scope=scope,
            last_action=last_action,
            exclude_returners=exclude_returners,
            cause=cause,
            ending=ending,
        )()

    @admin_api.get("/v1/games/{game_id}/insights/players")
    def insights_players(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        search: Annotated[str, Query(max_length=128)] = "",
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
        sort: Annotated[str, Query(max_length=20)] = "last_seen",
        order: Literal["asc", "desc"] = "desc",
        rules: Annotated[str, Query(max_length=8000)] = "",
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        try:
            parsed = PlayerRules.model_validate_json(rules) if rules else PlayerRules()
        except ValueError as error:
            raise HTTPException(400, "Those player rules aren't valid") from error
        days = day_range(start, end, tz_offset)
        conditions = [item.model_dump() for item in parsed.conditions]
        metrics = [item.model_dump() for item in parsed.metrics]
        question = {
            "game_id": str(game_id),
            "start": days[0],
            "end": days[1],
            "filters": chosen,
            "search": search,
            "offset": offset,
            "sort": sort,
            "order": order,
            "conditions": conditions,
            "metrics": metrics,
        }
        return _with_values(game_id, on_ch(ch_players_list.players, **question)())

    def _with_values(game_id, result):
        """Each listed player's campaign, ad revenue, cost and paid-back share (player_chips.py)."""
        found = on_ch(
            ch_players_chips.player_values,
            str(game_id),
            [row["player"] for row in result["players"]],
        )()
        for row in result["players"]:
            row["value"] = found.get(row["player"])
        return result

    @admin_api.get("/v1/games/{game_id}/insights/player-chip-options")
    def insights_player_chip_options(game_id: UUID):
        return on_ch(ch_players_chips.options, str(game_id))()

    @admin_api.get("/v1/games/{game_id}/insights/player-group-counts")
    def insights_player_group_counts(
        game_id: UUID,
        start: DateParam,
        end: DateParam,
        chosen: Filtered,
        tz_offset: TimezoneOffset = 0,
    ):
        chosen = resolve_filters(game_id, chosen)
        days = day_range(start, end, tz_offset)
        items = group_library.list_items(storage, str(game_id), ("players",))
        return on_ch(ch_players_chips.counts, str(game_id), *days, chosen, items)()

    @admin_api.get("/v1/games/{game_id}/insights/journey")
    def insights_journey(
        game_id: UUID,
        player: Annotated[str, Query(min_length=1, max_length=128)],
        start: DateParam,
        end: DateParam,
        tz_offset: TimezoneOffset = 0,
        offset: Annotated[int, Query(ge=0)] = 0,
        snapshot: Annotated[int, Query(ge=0, le=2**63 - 1)] | None = None,
        recent_only: bool = False,
    ):
        return ch_insights.journey(
            ch_reads(),
            storage,
            str(game_id),
            player,
            *day_range(start, end, tz_offset),
            offset=offset,
            snapshot=snapshot,
            recent_only=recent_only,
        )

    @admin_api.get("/v1/games/{game_id}/insights/group-library")
    def list_player_group_library(
        game_id: UUID, kind: Literal["comparisons", "players"] = "comparisons"
    ):
        kinds = ("players",) if kind == "players" else group_library.COMPARISON_KINDS
        return group_library.list_items(storage, str(game_id), kinds)

    @admin_api.post("/v1/games/{game_id}/insights/group-library", status_code=201)
    def create_player_group_item(game_id: UUID, saved: SavedPlayerGroup):
        return group_library.save(storage, str(game_id), None, saved.model_dump(mode="json"))

    @admin_api.put("/v1/games/{game_id}/insights/group-library/{item_id}")
    def update_player_group_item(game_id: UUID, item_id: UUID, saved: SavedPlayerGroup):
        return group_library.save(
            storage, str(game_id), str(item_id), saved.model_dump(mode="json")
        )

    @admin_api.delete("/v1/games/{game_id}/insights/group-library/{item_id}", status_code=204)
    def delete_player_group_item(game_id: UUID, item_id: UUID):
        group_library.remove(storage, str(game_id), str(item_id))

    @admin_api.post("/v1/games/{game_id}/insights/group-library/{item_id}/restore")
    def restore_player_group_item(game_id: UUID, item_id: UUID):
        return group_library.restore(storage, str(game_id), str(item_id))

    @admin_api.get("/v1/games/{game_id}/insights/highlights")
    def list_highlights(game_id: UUID):
        return highlights.list_rules(storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/insights/highlights", status_code=201)
    def create_highlight(game_id: UUID, saved: SavedHighlight):
        return highlights.save_rule(storage, str(game_id), None, saved.model_dump())

    @admin_api.put("/v1/games/{game_id}/insights/highlights/{rule_id}")
    def update_highlight(game_id: UUID, rule_id: UUID, saved: SavedHighlight):
        return highlights.save_rule(storage, str(game_id), str(rule_id), saved.model_dump())

    @admin_api.delete("/v1/games/{game_id}/insights/highlights/{rule_id}", status_code=204)
    def delete_highlight(game_id: UUID, rule_id: UUID):
        highlights.delete_rule(storage, str(game_id), str(rule_id))

    @admin_api.get("/v1/games/{game_id}/insights/funnels")
    def list_funnels(game_id: UUID):
        return insights.saved_funnels(storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/insights/funnels", status_code=201)
    def create_funnel(game_id: UUID, saved: SavedFunnel):
        return insights.save_funnel(storage, str(game_id), None, saved.model_dump())

    @admin_api.put("/v1/games/{game_id}/insights/funnels/{funnel_id}")
    def update_funnel(game_id: UUID, funnel_id: UUID, saved: SavedFunnel):
        return insights.save_funnel(storage, str(game_id), str(funnel_id), saved.model_dump())

    @admin_api.delete("/v1/games/{game_id}/insights/funnels/{funnel_id}", status_code=204)
    def delete_funnel(game_id: UUID, funnel_id: UUID):
        insights.delete_funnel(storage, str(game_id), str(funnel_id))

    @admin_api.get("/v1/games/{game_id}/access")
    def game_access(game_id: UUID, principal: Manager):
        return accounts.game_members(str(game_id))

    @admin_api.put("/v1/games/{game_id}/access")
    def set_game_access(game_id: UUID, update: AccessUpdate, principal: Manager):
        accounts.set_game_members(principal, str(game_id), update.emails)
        return accounts.game_members(str(game_id))

    @admin_api.get("/v1/workspaces")
    def list_workspaces(principal: Current):
        return accounts.workspaces_for(principal, counts=principal.is_admin)

    @admin_api.post("/v1/workspaces", status_code=201)
    def create_workspace(body: WorkspaceCreate, principal: TeamAdmin):
        return accounts.create_workspace(principal, body.name)

    @admin_api.patch("/v1/workspaces/{workspace_id}")
    def rename_workspace(workspace_id: UUID, body: WorkspaceCreate, principal: TeamAdmin):
        accounts.rename_workspace(principal, str(workspace_id), body.name)
        return {"status": "saved"}

    @admin_api.delete("/v1/workspaces/{workspace_id}")
    def delete_workspace(
        workspace_id: UUID,
        principal: TeamAdmin,
        confirm: Annotated[str, Query(max_length=255)] = "",
        move_to: UUID | None = None,
        delete_games: bool = False,
    ):
        return accounts.delete_workspace(
            principal, str(workspace_id), confirm, str(move_to) if move_to else None, delete_games
        )

    @admin_api.post("/v1/games/{game_id}/move")
    def move_game(game_id: UUID, body: WorkspaceMove, principal: TeamAdmin):
        return accounts.move_game(principal, str(game_id), str(body.workspace_id))

    @admin_api.get("/v1/team")
    def list_team(principal: TeamAdmin):
        return accounts.list_people()

    @admin_api.post("/v1/team", status_code=201)
    def add_team_member(person: TeamAdd, principal: TeamAdmin):
        email = accounts.add_person(
            principal,
            person.email,
            person.name,
            person.role,
            str(person.workspace_id) if person.workspace_id else None,
            [str(g) for g in person.game_ids],
            person.all_games,
        )
        return {"email": email}

    @admin_api.patch("/v1/team/{email}")
    def update_team_member(email: str, update: TeamUpdate, principal: TeamAdmin):
        accounts.update_person(
            principal,
            email,
            update.name,
            update.admin,
            str(update.workspace_id) if update.workspace_id else None,
            update.role,
            [str(g) for g in update.game_ids] if update.game_ids is not None else None,
            update.all_games,
        )
        return {"status": "saved"}

    @admin_api.delete("/v1/team/{email}", status_code=204)
    def remove_team_member(email: str, principal: TeamAdmin, workspace_id: UUID | None = None):
        accounts.remove_person(principal, email, str(workspace_id) if workspace_id else None)

    @admin_api.get("/v1/usage")
    def usage_report(response: Response, principal: TeamAdmin, days: int = Query(30, ge=1, le=365)):
        """Who read what, how fast and how it ended (usage.py). Admins only."""
        response.headers["Cache-Control"] = "no-store"
        return storage.usage.report(days)

    @admin_api.get("/v1/audit")
    def audit_log(principal: TeamAdmin):
        return accounts.audit_log()

    @admin_api.get("/v1/db-health", dependencies=[Depends(team_admin)])
    def database_health():
        return ch_health.describe(ch_reads(), storage)

    # The analytics worker serves every game and workspace: only global admins see or change it.
    @admin_api.get("/v1/admin/analytics-worker")
    def analytics_worker(response: Response, principal: TeamAdmin):
        response.headers["Cache-Control"] = "no-store"
        return materialize.describe(storage)

    @admin_api.put("/v1/admin/analytics-worker")
    def set_analytics_worker(body: WorkerControl, response: Response, principal: TeamAdmin):
        response.headers["Cache-Control"] = "no-store"
        control = materialize.set_desired(storage, body.desired, principal.email)
        if control["changed"]:
            action = "analytics.start" if body.desired == "running" else "analytics.stop"
            accounts.audit(principal, action, None, f"control revision {control['revision']}")
        return materialize.describe(storage)

    @admin_api.get("/v1/games/{game_id}/history")
    def game_history(game_id: UUID, principal: Current):
        usage.mark("raw")
        return releases.timeline(ch_reads(), storage, str(game_id))

    @admin_api.get("/v1/games/{game_id}/about")
    def game_about(game_id: UUID):
        usage.mark("raw")
        return game_info.about(ch_reads(), storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/history/notes", status_code=201)
    def history_note_add(game_id: UUID, body: releases.HistoryNoteIn, principal: Current):
        return releases.add_note(storage, str(game_id), body, principal.email)

    @admin_api.delete("/v1/games/{game_id}/history/notes/{note_id}", status_code=204)
    def history_note_delete(game_id: UUID, note_id: UUID, principal: Current):
        row = releases.note(storage, str(game_id), str(note_id))
        if row["actor"] != principal.email:
            manager(game_id, principal)
        releases.delete_note(storage, str(game_id), str(note_id))

    @admin_api.get("/v1/games/{game_id}/next-build")
    def next_build_list(game_id: UUID, principal: Current):
        usage.mark("registry")
        return game_memory.next_build(storage, str(game_id))

    @admin_api.post("/v1/games/{game_id}/next-build", status_code=201)
    def next_build_add(game_id: UUID, body: game_memory.NextBuildIn, principal: Current):
        return game_memory.add_item(storage, str(game_id), body, principal.email)

    @admin_api.patch("/v1/games/{game_id}/next-build/{item_id}")
    def next_build_change(
        game_id: UUID, item_id: UUID, body: game_memory.NextBuildChange, principal: Current
    ):
        return game_memory.change_item(storage, str(game_id), str(item_id), body)

    @admin_api.delete("/v1/games/{game_id}/next-build/{item_id}", status_code=204)
    def next_build_delete(game_id: UUID, item_id: UUID, principal: Current):
        row = game_memory.item(storage, str(game_id), str(item_id))
        if row["actor"] != principal.email:
            manager(game_id, principal)
        game_memory.delete_item(storage, str(game_id), str(item_id))

    add_config_routes(admin_api, storage, accounts, Current, Manager)
    app.include_router(admin_api)
    return app


def dump_on_signal():
    """`kill -USR1` the server to print every thread's stack to the log, to see what a hung
    server is waiting on before restarting it. The server keeps running."""
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, all_threads=True)


def create_ingest_app():
    dump_on_signal()
    return create_app(Settings.from_env())


def create_admin_app():
    dump_on_signal()
    return create_app(Settings.from_env(), admin=True)
