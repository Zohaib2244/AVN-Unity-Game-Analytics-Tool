"""API agents: NutBot and the test planner on a model API instead of a CLI sign-in.

An admin adds an agent of driver `anthropic-api` (the Anthropic Messages API) or `openai-api`
(OpenAI Chat Completions; also what OpenAI-compatible gateways and local servers speak). The API
key is pasted once on the AI agents page and kept in a file of its own (mode 600) in the agent's
folder under NutBot's home; it is never shown again, never put in the registry and never sent to
the browser. The agent's host must be api.anthropic.com or api.openai.com, or one the owner
listed in `AVN_NUTBOT_API_HOSTS`: an admin can't aim the key at an arbitrary address.

There is no adapter process. `run` is the tool loop the CLIs do for themselves: ask the model,
run the tools it wants against this app's own NutBot tools (in-process, the same path as the MCP
endpoint, with the same budgets and audit), give the results back, repeat until it answers. The
chat is rebuilt from this app's own record on every turn (the same replay the CLIs fall back on),
since an API has no session to continue.
"""

import asyncio
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .nutbot_acp import AgentSpec, scrub

API_DRIVERS = ("anthropic-api", "openai-api")
DEFAULT_HOSTS = ("api.anthropic.com", "api.openai.com")
KEY_FILE = "api-key"
MAX_STEPS = 30  # model calls in one answer (tool calls are capped separately by NutBot)
REQUEST_SECONDS = 120
MAX_TOOL_TEXT = 60000
NOT_CHAT_MODELS = (
    "embedding",
    "whisper",
    "tts",
    "dall-e",
    "image",
    "moderation",
    "audio",
    "realtime",
    "transcribe",
    "davinci",
    "babbage",
)


class ApiError(Exception):
    """A problem worth showing as it is (the text never holds the key)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a key must go only to the host the admin named


_opener = urllib.request.build_opener(_NoRedirect)


def allowed_hosts(settings):
    return set(DEFAULT_HOSTS) | set(settings.nutbot_api_hosts)


def check_base_url(settings, url):
    """The cleaned base URL, or "" for the default; raises ValueError with a sentence to show."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("Use a plain https address, for example https://api.openai.com/v1")
    if parts.query or parts.fragment:
        raise ValueError("The address can't hold a query or a #")
    if parts.hostname.lower() not in allowed_hosts(settings):
        raise ValueError(
            f"{parts.hostname} isn't an allowed host. The server's owner can allow it with "
            "AVN_NUTBOT_API_HOSTS."
        )
    return url


def key_path(settings, agent_id):
    return settings.nutbot_home / "agents" / agent_id / KEY_FILE


def write_key(settings, agent_id, key):
    path = key_path(settings, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(key)
    path.chmod(0o600)


def remove_key(settings, agent_id):
    path = key_path(settings, agent_id)
    try:
        path.unlink()
        path.parent.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------------------- the two APIs


def _request(method, url, headers, body, secret):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(  # noqa: S310 - https only, host checked
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "User-Agent": "avn-analytics", **headers},
    )
    try:
        with _opener.open(request, timeout=REQUEST_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise ApiError(_http_message(error, secret)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise ApiError(f"Couldn't reach the API: {_clean(reason, secret)}") from None
    except ValueError:
        raise ApiError("The API answered something that isn't JSON") from None


def _clean(text, secret):
    text = str(text)
    if secret:
        text = text.replace(secret, "[hidden]")
    return scrub(text)[:300]


def _http_message(error, secret):
    detail = ""
    try:
        data = json.loads(error.read().decode("utf-8", "replace"))
        inner = data.get("error")
        detail = inner.get("message") if isinstance(inner, dict) else str(inner or "")
    except (ValueError, AttributeError, OSError):
        pass
    if error.code in (401, 403):
        return "The API refused the key. Edit the agent and paste a working one."
    if error.code == 429:
        return "The API's rate or spending limit is reached for now. Try again later."
    if error.code == 404 and detail:
        return f"The API doesn't know that: {_clean(detail, secret)}"
    return f"The API answered {error.code}" + (f": {_clean(detail, secret)}" if detail else "")


class Step:
    """One model answer: its text, the tools it asked for and what it used."""

    def __init__(self, text, calls, usage, message):
        self.text, self.calls, self.usage, self.message = text, calls, usage, message


class AnthropicWire:
    def __init__(self, base, key):
        self.base = base or "https://api.anthropic.com"
        self.key = key

    def _headers(self):
        return {"x-api-key": self.key, "anthropic-version": "2023-06-01"}

    def models(self):
        data = _request("GET", f"{self.base}/v1/models?limit=100", self._headers(), None, self.key)
        return [item["id"] for item in data.get("data") or [] if item.get("id")]

    def step(self, model, system, messages, tools):
        body = {
            "model": model,
            "max_tokens": 8192,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
        }
        if tools:
            body["tools"] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "input_schema": t.get("inputSchema") or {"type": "object", "properties": {}},
                }
                for t in tools
            ]
        data = _request("POST", f"{self.base}/v1/messages", self._headers(), body, self.key)
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        calls = [
            (b["id"], b["name"], b.get("input") or {})
            for b in blocks
            if b.get("type") == "tool_use"
        ]
        usage = data.get("usage") or {}
        return Step(
            text,
            calls,
            {
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "cache_read_tokens": usage.get("cache_read_input_tokens"),
                "cache_write_tokens": usage.get("cache_creation_input_tokens"),
            },
            {"role": "assistant", "content": blocks},
        )

    def results(self, outcomes):
        blocks = [
            {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": error}
            for call_id, text, error in outcomes
        ]
        return [{"role": "user", "content": blocks}]

    def start(self, prompt):
        return [{"role": "user", "content": prompt}]


class OpenAIWire:
    def __init__(self, base, key):
        self.base = base or "https://api.openai.com/v1"
        self.key = key

    def _headers(self):
        return {"Authorization": f"Bearer {self.key}"}

    def models(self):
        data = _request("GET", f"{self.base}/models", self._headers(), None, self.key)
        ids = [item["id"] for item in data.get("data") or [] if item.get("id")]
        return [m for m in ids if not any(word in m.lower() for word in NOT_CHAT_MODELS)]

    def step(self, model, system, messages, tools):
        body = {"model": model, "messages": [{"role": "system", "content": system}, *messages]}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ]
        data = _request("POST", f"{self.base}/chat/completions", self._headers(), body, self.key)
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        calls = []
        for item in message.get("tool_calls") or []:
            function = item.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            calls.append((item.get("id", ""), function.get("name", ""), arguments))
        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        return Step(
            message.get("content") or "",
            calls,
            {
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
                "cache_read_tokens": details.get("cached_tokens"),
            },
            {k: v for k, v in message.items() if k in ("role", "content", "tool_calls")},
        )

    def results(self, outcomes):
        return [
            {"role": "tool", "tool_call_id": call_id, "content": text}
            for call_id, text, _error in outcomes
        ]

    def start(self, prompt):
        return [{"role": "user", "content": prompt}]


WIRES = {"anthropic-api": AnthropicWire, "openai-api": OpenAIWire}


# ---------------------------------------------------------------------------- the spec


class ApiSpec(AgentSpec):
    """An API agent as the harness sees it (no adapter, no CLI)."""

    api = True
    builtin = False
    label_default = ""

    def __init__(self, settings, row):
        super().__init__(settings)
        self.row = row
        self.id = row["id"]
        self.label = row["label"]

    def config_dir(self):
        return self.settings.nutbot_home / "agents" / self.id

    def key(self):
        try:
            return key_path(self.settings, self.id).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def has_key(self):
        return bool(self.key())

    def base_url(self):
        return (self.row.get("base_url") or "").strip()

    def endpoint(self):
        return self.base_url() or self.wire_class(self.base_url(), "").base

    def wire(self):
        return self.wire_class(self.base_url(), self.key())

    @property
    def wire_class(self):
        return WIRES[self.driver]

    def credentials(self):
        return {"AVN_LOGIN_FILE": KEY_FILE} if self.has_key() else {}

    def login_hint(self):
        return ""

    def status(self):
        if not self.has_key():
            return False, "It has no API key yet. Edit the agent and paste one."
        return True, ""

    def default_model(self):
        return self.row.get("model") or ""

    def env(self, home):
        return {}


class AnthropicApiSpec(ApiSpec):
    driver = "anthropic-api"

    def default_model(self):
        return self.row.get("model") or "claude-sonnet-5-5"


class OpenAIApiSpec(ApiSpec):
    driver = "openai-api"


API_SPECS = {"anthropic-api": AnthropicApiSpec, "openai-api": OpenAIApiSpec}


# ---------------------------------------------------------------------------- the loop


async def list_models(spec):
    return await asyncio.to_thread(spec.wire().models)


def _run_tool(tool_server, token, name, arguments):
    status, body = tool_server(
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments if isinstance(arguments, dict) else {}},
        },
    )
    if status != 200 or not body or "result" not in body:
        return "That tool isn't available.", True
    result = body["result"]
    text = "".join(c.get("text", "") for c in result.get("content") or [])
    return text[:MAX_TOOL_TEXT], bool(result.get("isError"))


def _tool_list(tool_server, token):
    status, body = tool_server(token, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    if status != 200 or not body:
        raise ApiError("NutBot's tools aren't available for this answer")
    return body["result"]["tools"]


async def run(harness, spec, turn, events, log):
    """One answer on an API. Same contract as `AcpHarness.run`: ends with None on the queue and
    never raises (problems become `turn.error`)."""
    from .nutbot_acp import _compact

    try:
        model = turn.model or spec.default_model()
        if not model:
            raise ApiError("This agent has no model yet. Edit it and enter a default model.")
        wire = spec.wire()
        tools = _tool_list(harness.tool_server, turn.token)
        prompt = turn.prompt
        if turn.replay:
            prompt = f"{turn.replay}\n\n---\n\n{turn.prompt}"
        messages = wire.start(prompt)
        totals = {}
        said = False
        for _ in range(MAX_STEPS):
            step = await asyncio.to_thread(wire.step, model, turn.system, messages, tools)
            for key, value in step.usage.items():
                if value:
                    totals[key] = totals.get(key, 0) + value
            if step.text:
                events.put_nowait({"type": "text", "text": ("\n\n" if said else "") + step.text})
                said = True
            messages.append(step.message)
            if not step.calls:
                break
            outcomes = []
            for call_id, name, arguments in step.calls:
                entry = {"tool": name, "input": _compact(arguments), "started": time.time()}
                log.append(entry)
                events.put_nowait({"type": "tool", "id": call_id, "name": name})
                text, error = await asyncio.to_thread(
                    _run_tool, harness.tool_server, turn.token, name, arguments
                )
                entry["ok"] = not error
                entry["ms"] = int((time.time() - entry.pop("started")) * 1000)
                entry["output"] = _compact(text, 2000)
                events.put_nowait({"type": "tool_result", "id": call_id, "ok": not error})
                outcomes.append((call_id, text, error))
            messages.extend(wire.results(outcomes))
        else:
            raise ApiError(
                "The model kept asking for tools, so I stopped. Try a narrower question."
            )
        turn.stop_reason = "end_turn"
        if totals:
            totals["total_tokens"] = (totals.get("input_tokens") or 0) + (
                totals.get("output_tokens") or 0
            )
        turn.usage = totals
    except asyncio.CancelledError:
        turn.error = "Stopped."
        raise
    except ApiError as error:
        turn.error = _clean(error, spec.key())
    except Exception as error:  # noqa: BLE001 - never let a bad answer take the stream down
        turn.error = _clean(f"{type(error).__name__}: {error}", spec.key())
    finally:
        events.put_nowait(None)
