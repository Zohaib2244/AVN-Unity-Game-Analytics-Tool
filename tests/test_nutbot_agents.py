"""Extra AI agents: one CLI signed in more than once (a personal and a work Claude)."""

import pytest
from fastapi.testclient import TestClient
from test_backend import ADMIN_EMAIL, AUTH, TOKEN
from test_backend import team as team  # noqa: F401 - the fixture

from avn_analytics.api import create_app
from avn_analytics.config import Settings
from avn_analytics.nutbot_acp import AcpHarness, instance_spec


@pytest.fixture
def client(tmp_path):
    settings = Settings(data_dir=tmp_path, admin_token=TOKEN, nutbot_home_dir=str(tmp_path / "h"))
    with TestClient(create_app(settings, admin=True)) as admin:
        yield admin, settings, tmp_path


def _add(admin, **body):
    body = {"driver": "claude", "label": "Claude work", **body}
    return admin.post("/v1/nutbot/agents", headers=AUTH, json=body)


def test_an_added_agent_has_its_own_folder_and_only_its_own_sign_in(tmp_path):
    settings = Settings(data_dir=tmp_path, nutbot_home_dir=str(tmp_path / "h"))
    row = {"id": "work", "driver": "claude", "label": "Work", "home": "", "bin": "", "model": ""}
    spec = instance_spec(settings, row)
    folder = tmp_path / "h" / "agents" / "work"
    assert spec.config_dir() == folder and not spec.builtin
    env = spec.env(tmp_path / "h")
    assert env["CLAUDE_CONFIG_DIR"] == str(folder) and "ANTHROPIC_API_KEY" not in env
    ok, reason = spec.status()
    assert not ok and f"CLAUDE_CONFIG_DIR={folder} claude /login" in spec.login_hint()
    folder.mkdir(parents=True)
    (folder / ".credentials.json").write_text("{}")
    assert spec.credentials() and "signed in" not in spec.status()[1]
    codex = instance_spec(
        settings, {**row, "driver": "codex", "home": str(tmp_path / "elsewhere"), "model": "m1"}
    )
    assert codex.config_dir() == tmp_path / "elsewhere" and codex.default_model() == "m1"
    assert codex.env(tmp_path)["CODEX_HOME"] == str(tmp_path / "elsewhere")


def test_the_harness_lists_built_ins_and_turned_on_instances_only(tmp_path):
    settings = Settings(data_dir=tmp_path)
    harness = AcpHarness(settings)
    rows = [
        {
            "id": "a",
            "driver": "claude",
            "label": "A",
            "home": "",
            "bin": "",
            "model": "",
            "enabled": True,
        },
        {
            "id": "b",
            "driver": "codex",
            "label": "B",
            "home": "",
            "bin": "",
            "model": "",
            "enabled": False,
        },
    ]
    harness.set_instances(rows)
    assert set(harness.specs) == {"claude", "codex", "opencode", "a"}
    harness.probed["a"] = {"at": 1, "models": ["x"], "options": [], "efforts": {}, "error": ""}
    harness.set_instances([{**rows[0], "label": "A2"}])
    assert "a" not in harness.probed  # an edited agent forgets what it was asked


def test_admins_add_edit_choose_and_remove_agents(client):
    admin, _settings, tmp_path = client
    assert _add(admin, label="claude").status_code == 409  # a built-in's name
    first = _add(admin, label="Claude 2")
    assert first.status_code == 201, first.text
    assert _add(admin, label="claude 2").status_code == 409  # two agents, one name
    ids = [a["id"] for a in first.json()["agents"]]
    assert "claude" in ids and "claude-2" in ids
    shown = {a["id"]: a for a in first.json()["agents"]}
    assert shown["claude-2"]["builtin"] is False and shown["claude"]["builtin"] is True
    assert shown["claude-2"]["login_hint"].startswith("CLAUDE_CONFIG_DIR=")
    assert shown["codex"]["login_hint"].endswith("codex login") or shown["codex"]["available"]
    assert _add(admin, bin="relative/claude").status_code == 400
    assert _add(admin, bin=str(tmp_path / "missing")).status_code == 400
    assert _add(admin, home="../outside").status_code == 400
    script = tmp_path / "claude-fake"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    assert _add(admin, label="Fake", bin=str(script)).status_code == 201
    edit = admin.patch(
        "/v1/nutbot/agents/claude-2", headers=AUTH, json={"label": "Claude personal"}
    )
    assert {a["id"]: a["label"] for a in edit.json()["agents"]}["claude-2"] == "Claude personal"
    choose = admin.put(
        "/v1/nutbot/agent-defaults", headers=AUTH, json={"chat": "claude-2", "planner": "codex"}
    )
    assert choose.json()["chat"] == "claude-2" and choose.json()["planner"] == "codex"
    assert admin.get("/v1/nutbot", headers=AUTH).json()["default"] == "claude-2"
    nope = admin.put("/v1/nutbot/agent-defaults", headers=AUTH, json={"chat": "ghost"})
    assert nope.status_code == 400
    off = admin.patch("/v1/nutbot/agents/claude-2", headers=AUTH, json={"enabled": False})
    row = {a["id"]: a for a in off.json()["agents"]}["claude-2"]
    assert row["enabled"] is False and row["reason"] == "Turned off"
    assert off.json()["chat"] == "claude"  # a turned-off default falls back
    gone = admin.delete("/v1/nutbot/agents/claude-2", headers=AUTH)
    assert "claude-2" not in [a["id"] for a in gone.json()["agents"]]
    assert admin.delete("/v1/nutbot/agents/claude-2", headers=AUTH).status_code == 404


def test_only_the_admin_manages_agents(team):  # noqa: F811
    client, as_user, _ = team
    boss = as_user(ADMIN_EMAIL)
    workspace = client.get("/v1/workspaces", headers=boss).json()[0]
    body = {"email": "m@example.com", "role": "member", "workspace_id": workspace["id"]}
    assert client.post("/v1/team", headers=boss, json=body).status_code == 201
    member = as_user("m@example.com")
    assert client.get("/v1/nutbot/agents", headers=member).status_code == 403
    add = {"driver": "claude", "label": "Mine"}
    assert client.post("/v1/nutbot/agents", headers=member, json=add).status_code == 403
    assert client.post("/v1/nutbot/agents", headers=boss, json=add).status_code == 201


# ---- API agents (nutbot_api.py): a key instead of a CLI sign-in

KEY = "sk-test-0123456789abcdef"


def _api(admin, **body):
    body = {"driver": "anthropic-api", "label": "Claude API", "api_key": KEY, **body}
    return admin.post("/v1/nutbot/agents", headers=AUTH, json=body)


def test_an_api_agent_keeps_its_key_in_a_private_file_and_never_shows_it(client):
    admin, settings, tmp_path = client
    added = _api(admin)
    assert added.status_code == 201, added.text
    shown = {a["id"]: a for a in added.json()["agents"]}["claude-api"]
    assert shown["api"] is True and shown["has_key"] is True and shown["available"] is True
    assert shown["endpoint"] == "https://api.anthropic.com" and shown["login_hint"] == ""
    assert shown["default_model"] == "claude-sonnet-5-5"
    path = tmp_path / "h" / "agents" / "claude-api" / "api-key"
    assert path.read_text() == KEY and oct(path.stat().st_mode & 0o777) == "0o600"
    for text in (added.text, admin.get("/v1/nutbot/agents", headers=AUTH).text):
        assert KEY not in text and "api_key" not in text
    # Editing without a key keeps it; a new key replaces it and the agent is asked again.
    admin.patch("/v1/nutbot/agents/claude-api", headers=AUTH, json={"model": "claude-haiku-5-5"})
    assert path.read_text() == KEY
    admin.patch("/v1/nutbot/agents/claude-api", headers=AUTH, json={"api_key": KEY + "2"})
    assert path.read_text() == KEY + "2"
    turned_off = admin.patch(
        "/v1/nutbot/agents/claude-api", headers=AUTH, json={"enabled": False}
    ).json()["agents"]
    assert {a["id"]: a for a in turned_off}["claude-api"]["has_key"] is True
    admin.delete("/v1/nutbot/agents/claude-api", headers=AUTH)
    assert not path.exists()  # the key is ours to remove


def test_api_agents_refuse_odd_input_and_unlisted_hosts(client, monkeypatch):
    admin, settings, _ = client
    assert _api(admin, api_key="short").status_code == 400
    assert _api(admin, api_key="has space in it 123").status_code == 400
    assert _api(admin, home="/x").status_code == 400  # a folder is for CLIs
    cli = _add(admin, api_key=KEY)
    assert cli.status_code == 400  # a key is for APIs
    for url in (
        "http://api.openai.com/v1",
        "https://evil.example/v1",
        "https://u:p@api.openai.com",
    ):
        assert _api(admin, driver="openai-api", base_url=url).status_code == 400, url
    ok = _api(admin, driver="openai-api", label="GPT", base_url="https://api.openai.com/v1/")
    assert ok.status_code == 201 and ok.json()["agents"][-1]["endpoint"] == (
        "https://api.openai.com/v1"
    )
    from avn_analytics import nutbot_api

    assert nutbot_api.check_base_url(
        Settings(data_dir=settings.data_dir, nutbot_api_hosts=("gw.example",)),
        "https://gw.example/v1",
    )
    assert nutbot_api._NoRedirect().redirect_request() is None  # a key never follows a redirect


class _Reply:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        import json

        return json.dumps(self.data).encode()


def _fake_api(monkeypatch, replies):
    """Replaces the HTTP opener: returns each reply in turn and remembers the requests."""
    import json

    from avn_analytics import nutbot_api

    seen = []

    class Opener:
        def open(self, request, timeout=None):
            seen.append(
                (request.full_url, dict(request.headers), json.loads(request.data or b"null"))
            )
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return _Reply(reply)

    monkeypatch.setattr(nutbot_api, "_opener", Opener())
    return seen


def _run(settings, row, replies, monkeypatch):
    import asyncio

    from avn_analytics.nutbot_acp import Turn

    seen = _fake_api(monkeypatch, replies)
    harness = AcpHarness(settings)
    harness.set_instances([row])
    calls = []

    def tool_server(token, payload):
        calls.append((token, payload["method"]))
        if payload["method"] == "tools/list":
            tool = {"name": "get_overview", "description": "d", "inputSchema": {"type": "object"}}
            return 200, {"result": {"tools": [tool]}}
        return 200, {"result": {"content": [{"type": "text", "text": "42 players"}]}}

    harness.tool_server = tool_server
    turn = Turn(token="tok", prompt="How many?", system="Be brief.", model="", replay="Earlier.")
    queue, log = asyncio.Queue(), []
    asyncio.run(harness.run(harness.specs[row["id"]], turn, queue, log))
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return turn, events, log, seen, calls


def _row(driver, **extra):
    return {
        "id": "api",
        "driver": driver,
        "label": "Api",
        "home": "",
        "bin": "",
        "model": "",
        "base_url": "",
        "enabled": True,
        **extra,
    }


def test_the_anthropic_tool_loop_runs_tools_and_totals_usage(tmp_path, monkeypatch):
    from avn_analytics import nutbot_api

    settings = Settings(data_dir=tmp_path, nutbot_home_dir=str(tmp_path / "h"))
    nutbot_api.write_key(settings, "api", KEY)
    replies = [
        {
            "content": [
                {"type": "text", "text": "Let me look."},
                {"type": "tool_use", "id": "t1", "name": "get_overview", "input": {"a": 1}},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3},
        },
        {
            "content": [{"type": "text", "text": "There are 42."}],
            "usage": {"input_tokens": 20, "output_tokens": 4},
        },
    ]
    turn, events, log, seen, calls = _run(settings, _row("anthropic-api"), replies, monkeypatch)
    assert turn.error == "" and turn.stop_reason == "end_turn"
    assert [e and e["type"] for e in events] == ["text", "tool", "tool_result", "text", None]
    assert events[3]["text"].startswith("\n\n") and "42" in events[3]["text"]
    assert log[0]["tool"] == "get_overview" and log[0]["ok"] is True
    assert turn.usage["input_tokens"] == 30 and turn.usage["output_tokens"] == 9
    url, headers, body = seen[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["X-api-key"] == KEY and body["model"] == "claude-sonnet-5-5"
    assert body["messages"][0]["content"].startswith("Earlier.")  # the chat is replayed
    assert body["tools"][0]["name"] == "get_overview"
    second = seen[1][2]["messages"]
    assert second[-1]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": "42 players",
        "is_error": False,
    }
    assert [method for _t, method in calls] == ["tools/list", "tools/call"]


def test_the_openai_tool_loop_and_error_texts_never_leak_the_key(tmp_path, monkeypatch):
    import io
    import urllib.error

    from avn_analytics import nutbot_api

    settings = Settings(data_dir=tmp_path, nutbot_home_dir=str(tmp_path / "h"))
    nutbot_api.write_key(settings, "api", KEY)
    call = {"id": "c1", "function": {"name": "get_overview", "arguments": '{"x": 2}'}}
    replies = [
        {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        },
        {
            "choices": [{"message": {"role": "assistant", "content": "Done."}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1},
        },
    ]
    row = _row("openai-api", model="gpt-x")
    turn, events, log, seen, _ = _run(settings, row, replies, monkeypatch)
    assert turn.error == "" and events[-2]["text"].endswith("Done.")
    assert seen[0][0] == "https://api.openai.com/v1/chat/completions"
    assert seen[0][1]["Authorization"] == f"Bearer {KEY}" and seen[0][2]["model"] == "gpt-x"
    assert seen[1][2]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "42 players",
    }
    assert turn.usage["total_tokens"] == 19
    # The API refuses the key, or echoes it in an error: the text shown has neither.
    refused = urllib.error.HTTPError(
        "u", 401, "no", {}, io.BytesIO(b'{"error": {"message": "bad"}}')
    )
    turn, *_ = _run(settings, row, [refused], monkeypatch)
    assert "refused the key" in turn.error and KEY not in turn.error
    echo = urllib.error.HTTPError(
        "u", 400, "x", {}, io.BytesIO(f'{{"error": {{"message": "bad {KEY}"}}}}'.encode())
    )
    turn, *_ = _run(settings, row, [echo], monkeypatch)
    assert KEY not in turn.error and "[hidden]" in turn.error
    turn, *_ = _run(settings, _row("openai-api"), [], monkeypatch)  # no model chosen
    assert "no model" in turn.error


def test_checking_an_api_agent_lists_its_models(client, monkeypatch):
    admin, _settings, _ = client
    _api(admin)
    seen = _fake_api(monkeypatch, [{"data": [{"id": "claude-a"}, {"id": "claude-b"}]}])
    checked = admin.post("/v1/nutbot/agents/claude-api/check", headers=AUTH).json()["agents"]
    agent = {a["id"]: a for a in checked}["claude-api"]
    assert agent["models"] == ["claude-a", "claude-b"] and agent["models_from"] == "agent"
    assert seen[0][0] == "https://api.anthropic.com/v1/models?limit=100"
