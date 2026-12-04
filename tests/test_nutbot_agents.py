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
