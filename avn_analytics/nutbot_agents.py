"""The AI agents an admin has added, beside the built-in ones from the environment.

The same idea as T3 Code's provider instances: one CLI (Claude or Codex) can be signed in more
than once, for example a personal and a work Claude. Each instance has its own config folder,
which is where that CLI keeps its sign-in, and optionally its own CLI binary and default model.
NutBot's chat picker and the test planner choose among the built-ins plus these.

An instance never reads the server's environment tokens: it uses only the sign-in in its own
folder, so two instances can't end up on the same account by accident.
"""

import re
from pathlib import Path
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .models import timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS nutbot_agents (
    id TEXT PRIMARY KEY,
    driver TEXT NOT NULL,
    label TEXT NOT NULL,
    home TEXT NOT NULL DEFAULT '',
    bin TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nutbot_agent_defaults (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
DRIVERS = ("claude", "codex")
BUILT_IN = ("claude", "codex", "opencode")
MAX_AGENTS = 12
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._:/\-\[\]]{0,80}$")


class AgentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    driver: Literal["claude", "codex"]
    label: Annotated[str, Field(min_length=1, max_length=40)]
    # Where this sign-in lives: empty = a folder of its own under NutBot's home; relative = under
    # NutBot's home; absolute = exactly there (the CLI's own config folder).
    home: Annotated[str, Field(max_length=300)] = ""
    bin: Annotated[str, Field(max_length=300)] = ""
    model: Annotated[str, Field(max_length=80)] = ""
    enabled: bool = True


class AgentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Annotated[str, Field(min_length=1, max_length=40)] | None = None
    home: Annotated[str, Field(max_length=300)] | None = None
    bin: Annotated[str, Field(max_length=300)] | None = None
    model: Annotated[str, Field(max_length=80)] | None = None
    enabled: bool | None = None


class AgentDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat: Annotated[str, Field(max_length=20)] | None = None
    planner: Annotated[str, Field(max_length=20)] | None = None


def slug(label):
    value = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:16].strip("-")
    return value or "agent"


def _check_home(home):
    home = home.strip()
    if not home:
        return ""
    if "\x00" in home or any(part == ".." for part in Path(home).parts):
        raise HTTPException(400, "That folder isn't allowed")
    return home


def _check_bin(binary):
    binary = binary.strip()
    if not binary:
        return ""
    path = Path(binary).expanduser()
    if not path.is_absolute():
        raise HTTPException(400, "Give the full path of the command, or leave it empty")
    if not path.is_file() or not path.stat().st_mode & 0o111:
        raise HTTPException(400, "That command wasn't found or can't be run on the server")
    return str(path)


def _check_model(model):
    model = model.strip()
    if not MODEL_PATTERN.fullmatch(model):
        raise HTTPException(400, "Unknown model name")
    return model


class Agents:
    """The registry rows; NutBot turns them into specs (`nutbot_acp.instance_spec`)."""

    def __init__(self, storage):
        self.storage = storage

    def _connect(self):
        return self.storage.connect(self.storage.root / "registry.sqlite3")

    def initialize(self):
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    def list(self):
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM nutbot_agents ORDER BY created_at, id")
            return [self._row(row) for row in rows]

    @staticmethod
    def _row(row):
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        return item

    def get(self, agent_id):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM nutbot_agents WHERE id=?", (agent_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Agent not found")
        return self._row(row)

    def _check_name(self, label, own_id=None):
        taken = {"claude", "codex", "opencode"}
        taken |= {row["label"].lower() for row in self.list() if row["id"] != own_id}
        if label.lower() in taken:
            raise HTTPException(409, "Another agent already has that name")

    def create(self, body, actor):
        label = body.label.strip()
        if not label:
            raise HTTPException(400, "Give the agent a name")
        self._check_name(label)
        values = {
            "home": _check_home(body.home),
            "bin": _check_bin(body.bin),
            "model": _check_model(body.model),
        }
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            taken = {row[0] for row in connection.execute("SELECT id FROM nutbot_agents")}
            if len(taken) >= MAX_AGENTS:
                raise HTTPException(409, f"At most {MAX_AGENTS} extra agents")
            base = slug(label)
            agent_id, number = base, 1
            while agent_id in taken or agent_id in BUILT_IN:
                number += 1
                agent_id = f"{base[: 19 - len(str(number))]}-{number}"
            now = timestamp()
            connection.execute(
                "INSERT INTO nutbot_agents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    agent_id,
                    body.driver,
                    label,
                    values["home"],
                    values["bin"],
                    values["model"],
                    1 if body.enabled else 0,
                    actor,
                    now,
                    now,
                ),
            )
        return self.get(agent_id)

    def update(self, agent_id, body):
        self.get(agent_id)
        changes = body.model_dump(exclude_none=True)
        if "label" in changes:
            changes["label"] = changes["label"].strip()
            if not changes["label"]:
                raise HTTPException(400, "Give the agent a name")
            self._check_name(changes["label"], agent_id)
        if "home" in changes:
            changes["home"] = _check_home(changes["home"])
        if "bin" in changes:
            changes["bin"] = _check_bin(changes["bin"])
        if "model" in changes:
            changes["model"] = _check_model(changes["model"])
        if "enabled" in changes:
            changes["enabled"] = 1 if changes["enabled"] else 0
        if changes:
            sets = ", ".join(f"{column}=?" for column in changes)
            with self._connect() as connection:
                connection.execute(
                    f"UPDATE nutbot_agents SET {sets}, updated_at=? WHERE id=?",  # noqa: S608
                    (*changes.values(), timestamp(), agent_id),
                )
        return self.get(agent_id)

    def delete(self, agent_id):
        self.get(agent_id)
        with self._connect() as connection:
            connection.execute("DELETE FROM nutbot_agents WHERE id=?", (agent_id,))
            connection.execute("DELETE FROM nutbot_agent_defaults WHERE value=?", (agent_id,))

    # ---- which agent chats and the planner use when nobody picks one

    def defaults(self):
        with self._connect() as connection:
            return {
                row["key"]: row["value"]
                for row in connection.execute("SELECT key, value FROM nutbot_agent_defaults")
            }

    def set_defaults(self, chat=None, planner=None, known=()):
        for value in (chat, planner):
            if value and value not in known:
                raise HTTPException(400, "Unknown agent")
        with self._connect() as connection:
            for key, value in (("chat", chat), ("planner", planner)):
                if value is None:
                    continue
                if value == "":
                    connection.execute("DELETE FROM nutbot_agent_defaults WHERE key=?", (key,))
                else:
                    connection.execute(
                        "INSERT OR REPLACE INTO nutbot_agent_defaults VALUES (?, ?)", (key, value)
                    )
        return self.defaults()
