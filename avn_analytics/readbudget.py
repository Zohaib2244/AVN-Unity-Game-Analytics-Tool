"""Stops dashboard and MCP reads once nobody is waiting for them.

A slow page used to keep counting after the browser had given up on it (it waits a minute, then
shows an error), and whoever opened the next page queued behind that work on the same CPU. Now
each dashboard read has a budget: it is spent when the browser disconnects, or when the read has
run for AVN_READ_DEADLINE_SECONDS. A statement that is running when the budget is spent is
interrupted by SQLite (see Storage.connect), so the client receives a timeout error.

Only reads are covered: insights pages, mapping status, the external read-only MCP endpoint and
each NutBot tool call (which also ends with its answer, see nutbot.py). Writes, exports and ingest
run outside a budget.

Python loops that replay events cannot be interrupted by SQLite. They use `ticked()` to
check the budget every few hundred rows and raise the same 504 when it is spent.
"""

import asyncio
import contextlib
import contextvars
import threading
import time

from fastapi import HTTPException

CHECK_EVERY = 100_000  # SQLite virtual machine steps between two looks at the budget (a few ms)
TICK_EVERY = 500  # rows of a Python replay between two looks at the budget
TIMEOUT = "This took too long. Try fewer days or retry."

_current = contextvars.ContextVar("avn_read_budget", default=None)
# What the current read is (a route or a tool name), for the long-read log (storage.py).
_what = contextvars.ContextVar("avn_read_what", default="")

# POST requests that only read (a funnel is described in the body, so it is not a GET).
READ_POSTS = (
    "/insights/funnel",
    "/insights/journeys",
    "/insights/journeys/players",
    "/insights/player-groups",
    "/insights/events/activity",
)


class Budget:
    def __init__(self, seconds, abandoned=None, *, deadline=None):
        self.deadline = deadline
        if seconds:
            limit = time.monotonic() + seconds
            self.deadline = min(limit, deadline) if deadline is not None else limit
        # Set when nobody waits for the answer any more (the browser has gone, or NutBot's answer
        # ended); NutBot shares one with every tool call of an answer.
        self.abandoned = threading.Event() if abandoned is None else abandoned
        # SQLite virtual machine steps this read has taken, counted in CHECK_EVERY units by the
        # progress handler (so short statements count as 0). The usage log keeps it as rows_read.
        self.steps = 0

    def tick(self):
        self.steps += CHECK_EVERY
        return 1 if self.spent() else 0

    def spent(self):
        if self.abandoned.is_set():
            return True
        return self.deadline is not None and time.monotonic() >= self.deadline


def check():
    """Python reduction and cache waits must stop too, even when SQLite is not executing."""
    budget = current()
    if budget is not None and budget.spent():
        raise HTTPException(504, TIMEOUT)


def current():
    return _current.get()


def ticked(rows):
    """`rows` unchanged, looking at the budget every TICK_EVERY items: wrap the cursor or list a
    replay loop walks (`for row in readbudget.ticked(rows)`)."""
    budget = current()
    return _checked_rows(rows, budget) if budget is not None else rows


def _checked_rows(rows, budget):
    for index, row in enumerate(rows):
        if index % TICK_EVERY == 0 and budget.spent():
            raise HTTPException(504, TIMEOUT)
        yield row


@contextlib.contextmanager
def use(budget, what=""):
    """Run a block (a NutBot tool call, say) under `budget`, so every connection opened inside
    is interrupted when it is spent and Python loops stop at their next tick."""
    token = _current.set(budget)
    label = _what.set(what)
    try:
        yield budget
    finally:
        _what.reset(label)
        _current.reset(token)


def name(what):
    """Say what the current read is, for the long-read log (a tool name, a route)."""
    _what.set(what)


def what():
    return _what.get()


def watch(connection):
    """Let the current request's budget interrupt statements on this connection.

    Returns the budget (None outside a budgeted request, where nothing is interrupted)."""
    budget = _current.get()
    if budget is not None:
        connection.set_progress_handler(budget.tick, CHECK_EVERY)
    return budget


def steps():
    """VM steps the current request's reads have taken so far; None outside a budgeted read."""
    budget = _current.get()
    return None if budget is None else budget.steps


def is_read(scope):
    path, method = scope["path"], scope["method"]
    if path == "/mcp" or path.startswith("/mcp/"):
        return method == "POST"
    if not path.startswith("/v1/games/"):
        return False
    if method == "GET":
        return "/insights/" in path or path.endswith(("/mappings", "/mappings/status"))
    return method == "POST" and path.endswith(READ_POSTS)


class ReadBudget:
    """ASGI wrapper that gives reads a budget and notices when the client goes away."""

    def __init__(self, app, seconds, max_body_bytes):
        self.app = app
        self.seconds = seconds
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not is_read(scope):
            await self.app(scope, receive, send)
            return
        budget = Budget(self.seconds)
        # External clients can embed a key in the URL. Never put this path in a log label.
        path = scope["path"]
        if path.startswith("/mcp/"):
            path = "/mcp/{url_secret}"
        messages = asyncio.Queue()

        async def watch_client():
            # Nothing else listens while a read runs in its thread, so this does. What the client
            # sends is passed on to the app unchanged, up to the body limit (which then refuses it).
            queued = 0
            while True:
                message = await receive()
                messages.put_nowait(message)
                if message["type"] == "http.disconnect":
                    budget.abandoned.set()
                    return
                queued += len(message.get("body", b""))
                if queued > self.max_body_bytes:
                    return

        async def passed_on():
            if budget.abandoned.is_set() and messages.empty():
                return {"type": "http.disconnect"}
            return await messages.get()

        with use(budget, f"{scope['method']} {path}"):
            watcher = asyncio.create_task(watch_client())
            try:
                await self.app(scope, passed_on, send)
            finally:
                budget.abandoned.set()
                watcher.cancel()
