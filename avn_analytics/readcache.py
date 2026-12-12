"""Per-process admin read cache and coalescing for concurrent requests."""

import asyncio
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass
from functools import wraps
from inspect import Parameter, iscoroutinefunction, signature
from threading import Lock
from time import monotonic

from fastapi import Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from . import usage
from .models import timestamp

_INSIGHTS = "/v1/games/{game_id}/insights/"
_POST_READS = frozenset(
    _INSIGHTS + name
    for name in ("funnel", "journeys", "journeys/players", "events/activity", "player-groups")
)
_OTHER_READS = frozenset(
    {
        "/v1/games",
        "/v1/overview",
        "/v1/games/{game_id}/health",
        "/v1/games/{game_id}/history",
        "/v1/games/{game_id}/about",
        "/v1/db-health",
    }
)
_PREVIEWS = frozenset(
    {"/v1/games/{game_id}/mappings/preview", "/v1/games/{game_id}/dictionary/import/prepare"}
)
# A move can also change the workspace (and grants) of sibling games on other platforms.
_MOVE = "/v1/games/{game_id}/move"


@dataclass(frozen=True)
class Answer:
    body: bytes
    cached_at: str
    expires: float

    @property
    def size(self):
        # Charge a fixed allowance for the key, timestamp, and entry bookkeeping.
        return len(self.body) + 512


class ReadCache:
    def __init__(self, seconds, max_bytes):
        self.seconds = seconds
        self.max_bytes = max_bytes
        self._items = OrderedDict()
        self._bytes = 0
        self._running = {}
        self._lock = Lock()  # invalidation may run in a background worker thread

    def _remove(self, key):
        self._bytes -= self._items.pop(key).size

    def invalidate(self, game_id=None):
        """Drop a game's answers and aggregates covering multiple games. None clears all."""
        with self._lock:
            for key in list(self._items):
                if game_id is None or key[0] in (None, game_id):
                    self._remove(key)
            for key in list(self._running):
                if game_id is None or key[0] in (None, game_id):
                    # Existing waiters can finish. New requests must start a fresh calculation.
                    del self._running[key]

    async def get(self, key, compute):
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                if item.expires > monotonic():
                    self._items.move_to_end(key)
                    return item, True
                self._remove(key)
            task = self._running.get(key)
            shared = task is not None
            if task is None:
                task = asyncio.create_task(self._fill(key, compute))
                self._running[key] = task
                task.add_done_callback(_observe_failure)

        # Disconnecting one caller must leave the work running for the others.
        return await asyncio.shield(task), shared

    async def _fill(self, key, compute):
        task = asyncio.current_task()
        try:
            body = await compute()
            item = Answer(body, timestamp(), monotonic() + self.seconds)
            with self._lock:
                if (
                    self._running.get(key) is task
                    and self.seconds > 0
                    and item.size <= self.max_bytes
                ):
                    while self._bytes + item.size > self.max_bytes:
                        self._remove(next(iter(self._items)))
                    self._items[key] = item
                    self._bytes += item.size
            return item
        finally:
            with self._lock:
                if self._running.get(key) is task:
                    del self._running[key]


def _observe_failure(task):
    # Retrieve the error even if all callers disconnected before a shared task finished.
    if not task.cancelled():
        task.exception()


def _render(result):
    return JSONResponse(jsonable_encoder(result)).body


def _wrap(endpoint, path, method, *, read):
    args = signature(endpoint)
    request_arg = next((p.name for p in args.parameters.values() if p.annotation is Request), None)
    injected = request_arg is None
    if injected:
        request_arg = "_read_cache_request"
        args = args.replace(
            parameters=[
                *args.parameters.values(),
                Parameter(request_arg, Parameter.KEYWORD_ONLY, annotation=Request),
            ]
        )
    asynchronous = iscoroutinefunction(endpoint)

    @wraps(endpoint)
    async def wrapped(**values):
        # FastAPI has already checked dependencies and validated inputs, even on a cache hit.
        request = values.pop(request_arg) if injected else values[request_arg]
        cache = request.app.state.read_cache
        game_id = values.get("game_id")
        game_id = str(game_id) if game_id is not None else None

        if not read:
            invalidate = True
            try:
                if asynchronous:
                    return await endpoint(**values)
                return await run_in_threadpool(endpoint, **values)
            except HTTPException as error:
                # Some writes check permissions inside the endpoint, before changing anything.
                invalidate = error.status_code not in (401, 403)
                raise
            finally:
                # The endpoint may have changed state before an error or a failed audit write.
                if invalidate:
                    cache.invalidate(None if path == _MOVE else game_id)

        # Use validated arguments, including the workspace/game visibility on aggregate reads.
        # All callers who passed the game access check see the same answer to a game read.
        inputs = {name: value for name, value in values.items() if name != request_arg}
        normalized = json.dumps(jsonable_encoder([method, path, inputs]), sort_keys=True)
        key = (game_id, hashlib.sha256(normalized.encode()).digest())

        async def compute():
            if asynchronous:
                return _render(await endpoint(**values))
            return await run_in_threadpool(lambda: _render(endpoint(**values)))

        answer, shared = await cache.get(key, compute)
        if shared:
            usage.mark("cache")
        return Response(
            answer.body,
            media_type="application/json",
            headers={"X-AVN-Cached-At": answer.cached_at},
        )

    wrapped.__signature__ = args
    return wrapped


class AdminRoute(APIRoute):
    """Keep cache policy with the authenticated admin router and default every write to clear."""

    def __init__(self, path, endpoint, *, methods=None, **options):
        (method,) = methods or ["GET"]
        read = (
            method == "GET"
            and (
                path in _OTHER_READS
                or (path.startswith(_INSIGHTS) and not path.endswith("/export"))
            )
        ) or (method == "POST" and path in _POST_READS)
        write = method in {"POST", "PUT", "PATCH", "DELETE"} and not (
            method == "POST" and path in _PREVIEWS
        )
        if read or write:
            endpoint = _wrap(endpoint, path, method, read=read)
        super().__init__(path, endpoint, methods=methods, **options)
