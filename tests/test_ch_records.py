from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_backend import event

from avn_analytics import avn_events_standard, costs, db_health, dictionary_import, insights
from avn_analytics.auth import Accounts, Principal
from avn_analytics.ch import usage_records
from avn_analytics.ch.copy_records import RecordMismatch, copy_records, main
from avn_analytics.ch.events import insert_events
from avn_analytics.ch.records import Records
from avn_analytics.config import Settings
from avn_analytics.mcp_keys import McpKeys
from avn_analytics.models import (
    Batch,
    EventDefinition,
    GameCreate,
    ImportOptions,
    ImportRequest,
    timestamp,
)
from avn_analytics.nutbot_chats import Chats
from avn_analytics.nutbot_reports import Reports
from avn_analytics.storage import Storage, received_event

ACTOR = Principal("admin@test", "Admin", True, "token")


@pytest.fixture
def records_storage(clickhouse_settings, clickhouse):
    settings = replace(clickhouse_settings, records_store="clickhouse", admin_email="admin@test")
    storage = Storage(settings, clickhouse=clickhouse)
    storage.initialize()
    Accounts(storage, settings).initialize()
    return storage


def game_create():
    return GameCreate(name="Test", bundle_id="com.avn.test", platform="android")


def test_game_registration_is_unique_under_concurrent_writes(records_storage):
    barrier = Barrier(2)

    def register():
        barrier.wait(timeout=10)
        try:
            return records_storage.register_game(game_create())
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: register(), range(2)))
    games = records_storage.list_games()
    assert len(games) == 1
    winner = next(result for result in results if isinstance(result, dict))
    assert 409 in results
    assert records_storage.authorize_ingest(winner["key"]["api_key"]) == games[0]["id"]


def test_registration_crash_leaves_key_unusable(records_storage, monkeypatch):
    write = records_storage.records.write

    def crash(table, rows, **kwargs):
        if table == "games":
            raise RuntimeError("injected crash")
        return write(table, rows, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(records_storage.records, "write", crash)
        with pytest.raises(RuntimeError, match="injected crash"):
            records_storage.register_game(game_create())

    assert records_storage.list_games() == []
    (key,) = records_storage.records.rows("api_keys")
    with pytest.raises(HTTPException) as error:
        records_storage.authorize_ingest(key["api_key"])
    assert error.value.status_code == 401
    assert records_storage.register_game(game_create())["id"] != key["game_id"]


class InterruptedWrite(RuntimeError):
    pass


def stop_before(patch, records, name, method="write"):
    original = getattr(records, method)

    def fail(table, *args, **kwargs):
        if table == name:
            raise InterruptedWrite(name)
        return original(table, *args, **kwargs)

    patch.setattr(records, method, fail)


def test_game_delete_retry_finishes_after_key_tombstones(records_storage, monkeypatch):
    storage = records_storage
    game = storage.register_game(game_create())
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "games")
        with pytest.raises(InterruptedWrite):
            storage.delete_game(game["id"], game["bundle_id"])
    assert storage.list_keys(game["id"]) == []
    assert storage.delete_game(game["id"], game["bundle_id"])["status"] == "deleted"
    assert storage.list_games() == []


def test_interrupted_default_workspace_bootstrap_resumes(records_storage, monkeypatch):
    storage = records_storage
    accounts = Accounts(storage, storage.settings)
    records = storage.records
    records.write("workspaces", records.rows("workspaces"), deleted=True)
    records.write(
        "team_users",
        [{"email": "legacy@test", "role": "member", "created_at": timestamp(), "added_by": "test"}],
    )
    with monkeypatch.context() as patch:
        stop_before(patch, records, "workspace_members")
        with pytest.raises(InterruptedWrite):
            accounts.initialize()
    (workspace,) = records.rows("workspaces")
    assert workspace["bootstrap_pending"]
    accounts.initialize()
    assert accounts._team_member("legacy@test").role_in(workspace["id"]) == "member"
    assert not records.one("workspaces", id=workspace["id"])["bootstrap_pending"]


@pytest.mark.parametrize("operation", ["move", "delete_workspace"])
def test_game_moves_clear_grants_before_changing_workspaces(
    records_storage, monkeypatch, operation
):
    storage = records_storage
    accounts = Accounts(storage, storage.settings)
    home = accounts.pick_workspace(ACTOR)
    other = accounts.create_workspace(ACTOR, "Other")["id"]
    game = storage.register_game(game_create(), home)
    accounts.add_person(ACTOR, "member@test", "", "member", home, [game["id"]])

    def move():
        if operation == "move":
            return accounts.move_game(ACTOR, game["id"], other)
        return accounts.delete_workspace(ACTOR, home, "Default", move_to=other)

    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "games")
        with pytest.raises(InterruptedWrite):
            move()
    assert accounts.workspace_of_game(game["id"]) == home
    assert not accounts.can_see_game(accounts._team_member("member@test"), game["id"])
    move()
    assert accounts.workspace_of_game(game["id"]) == other


def test_person_operations_follow_membership_write_order(records_storage, monkeypatch):
    storage = records_storage
    accounts = Accounts(storage, storage.settings)
    workspace = accounts.pick_workspace(ACTOR)
    game = storage.register_game(game_create(), workspace)
    email = "member@test"
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "workspace_members")
        with pytest.raises(InterruptedWrite):
            accounts.add_person(ACTOR, email, "", "member", workspace, [game["id"]])
    assert storage.records.one("team_users", email=email)
    assert storage.records.one("game_access", email=email, game_id=game["id"])
    with pytest.raises(HTTPException) as denied:
        accounts._team_member(email)
    assert denied.value.status_code == 403
    accounts.add_person(ACTOR, email, "", "member", workspace, [game["id"]])
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "workspace_members")
        with pytest.raises(InterruptedWrite):
            accounts.update_person(
                ACTOR, email, name="New name", workspace_id=workspace, role="lead"
            )
    assert accounts._team_member(email).name == "New name"
    assert accounts._team_member(email).role_in(workspace) == "member"
    assert not accounts.can_see_game(accounts._team_member(email), game["id"])
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "team_users")
        with pytest.raises(InterruptedWrite):
            accounts.remove_person(ACTOR, email)
    assert storage.records.one("team_users", email=email)
    assert not storage.records.rows("workspace_members", email=email)
    accounts.remove_person(ACTOR, email)
    assert not storage.records.one("team_users", email=email)


def test_standard_mapping_writes_the_completion_marker_last(records_storage, monkeypatch):
    storage = records_storage
    game = storage.register_game(game_create())["id"]
    storage.ingest(
        game,
        Batch.model_validate(
            {
                "events": [
                    event(
                        name="LEVEL_ANALYSIS",
                        params={
                            "STATE": "Started",
                            "LEVEL_NUMBER": 1,
                        },
                    )
                ]
            }
        ),
    )
    assert not storage.records.rows("dictionary", game_id=game)
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "standard_setup")
        with pytest.raises(InterruptedWrite):
            storage.get_dictionary(game)
    assert len(storage.records.rows("dictionary", game_id=game)) == 1
    assert not storage.records.rows("standard_setup", game_id=game)
    assert storage.get_dictionary(game)["LEVEL_ANALYSIS"]["canonical"]
    assert storage.records.one("standard_setup", game_id=game, step="level_mappings")


def test_dictionary_import_and_undo_resume_at_the_visible_step(records_storage, monkeypatch):
    storage = records_storage
    game = storage.register_game(game_create())["id"]
    storage.ingest(game, Batch.model_validate({"events": [event(name="test_event")]}))
    request = ImportRequest.model_validate(
        {
            "file": {
                "format": "avn-events/1",
                "events": {
                    "test_event": {
                        "proposed": {
                            "description": "Says what happened",
                            "confidence": "certain",
                            "source": "Game.cs:10",
                        }
                    },
                },
            }
        }
    )
    preview = dictionary_import.run(storage, game, request, ACTOR)["preview"]
    request = request.model_copy(update={"preview": preview})
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "dictionary")
        with pytest.raises(InterruptedWrite):
            dictionary_import.run(storage, game, request, ACTOR)
    (abandoned,) = dictionary_import.history(storage, game)
    assert storage.get_dictionary(game) == {}
    assert dictionary_import.undo(storage, game, abandoned["id"])["reverted"] == 0
    result = dictionary_import.run(storage, game, request, ACTOR)
    batch = result["batch_id"]
    assert batch and storage.get_dictionary(game)["test_event"]["description"]
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "dictionary_imports")
        with pytest.raises(InterruptedWrite):
            dictionary_import.undo(storage, game, batch)
    assert storage.get_dictionary(game) == {}
    assert not storage.records.one("dictionary_imports", game_id=game, id=batch)["undone_at"]
    assert dictionary_import.undo(storage, game, batch)["reverted"] == 0
    assert storage.records.one("dictionary_imports", game_id=game, id=batch)["undone_at"]


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_chat_message_survives_a_failed_chat_write_then_prune_retries(
    records_storage, monkeypatch, role
):
    storage = records_storage
    game = storage.register_game(game_create())["id"]
    chats = Chats(storage)
    chat = chats.create(game, ACTOR.email, "codex", "test")
    chat_id = chat["id"]
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "nutbot_chats")
        with pytest.raises(InterruptedWrite):
            if role == "user":
                chats.add_user(chat_id, "Hello")
            else:
                chats.add_assistant(chat_id, {"text": "Hello"})
    assert chats.get(chat_id, ACTOR.email)["updated_at"] == chat["updated_at"]
    assert [row["role"] for row in chats.messages(chat_id)] == [role]
    old = timestamp(datetime.now(UTC) - timedelta(days=2))
    storage.records.write(
        "nutbot_chats", [{**storage.records.one("nutbot_chats", id=chat_id), "deleted_at": old}]
    )
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, "nutbot_messages", "delete")
        with pytest.raises(InterruptedWrite):
            chats.prune(0)
    assert chats.messages(chat_id) == []
    assert storage.records.rows("nutbot_messages", chat_id=chat_id)
    chats.prune(0)
    assert storage.records.rows("nutbot_messages", chat_id=chat_id) == []


def test_usage_fold_survives_a_crash_and_late_rows(records_storage, monkeypatch):
    storage = records_storage
    records = storage.records
    now = datetime.now(UTC)
    old = timestamp(now - timedelta(days=50))
    base = (old, "page", ACTOR.email, "", "game", "{}")
    first = (*base, 5, "ok", "registry", 3)
    late = (*base, 20, "ok", "registry", 2)
    usage_records.flush(records, [first])

    with monkeypatch.context() as patch:
        stop_before(patch, records, "usage_log", "delete")
        with pytest.raises(InterruptedWrite):
            usage_records.maintain(records, now.date().isoformat())
    assert storage.usage.report(60, now=now)["totals"]["count"] == 1
    usage_records.flush(records, [late])
    assert storage.usage.report(60, now=now)["totals"]["count"] == 2
    assert usage_records.maintain(records, now.date().isoformat()) == 2
    assert not records.rows("usage_log")
    (folded,) = records.rows("usage_daily")
    assert (folded["count"], folded["total_ms"], folded["p95_ms"], folded["rows_read"]) == (
        2,
        25,
        20,
        5,
    )


@pytest.mark.parametrize("stop_at", ["campaign_cost_versions", "campaign_cost_fetches"])
def test_campaign_fetch_retries_until_freshness_is_written(records_storage, monkeypatch, stop_at):
    storage = records_storage
    storage.settings = replace(storage.settings, cost_api_url="http://test.invalid")
    game = storage.register_game(game_create())
    when = "2026-08-01"
    made = {"date": when, "network": "mobile", "campaign": "test", "installs": 3, "cost": 10.0}
    times = []

    def fetch(*args):
        times.append(args)
        return [made], [{**made, "appVersion": "1.0"}]

    monkeypatch.setattr(costs, "fetch", fetch)
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, stop_at)
        with pytest.raises(InterruptedWrite):
            costs.ensure(storage, game, when, when)
    assert storage.records.rows("campaign_costs")
    assert not storage.records.rows("campaign_cost_fetches")
    assert costs.ensure(storage, game, when, when)["state"] == "ok"
    assert costs.ensure(storage, game, when, when)["state"] == "ok"
    assert len(times) == 2
    assert len(storage.records.rows("campaign_cost_versions")) == 1


def test_copy_records_resumes_and_finds_a_mismatch(
    clickhouse_settings, clickhouse, monkeypatch, capsys
):
    storage = Storage(clickhouse_settings)
    storage.initialize()
    accounts = Accounts(storage, storage.settings)
    accounts.initialize()
    workspace = accounts.pick_workspace(ACTOR)
    game = storage.register_game(game_create(), workspace)
    game_id = game["id"]
    accounts.add_person(ACTOR, "member@test", "Member", "member", workspace, [game_id])
    accounts.set_nutbot_access(ACTOR, workspace, "everyone")
    avn_events_standard.upload(
        storage, workspace, avn_events_standard.builtin().encode(), ACTOR.email
    )
    mcps = McpKeys(storage, accounts)
    mcps.initialize()
    key = mcps.create(ACTOR, "Tool", [workspace], [game_id])
    mcps.used(key["id"])
    chats = Chats(storage)
    chats.initialize()
    chat = chats.create(game_id, ACTOR.email, "codex", "test")
    chats.add_user(chat["id"], "Test question")
    chats.add_assistant(chat["id"], {"text": "Test answer"})
    reports = Reports(storage)
    reports.initialize()
    reports.create(game_id, ACTOR.email, "Test report", "Some text")
    costs.save_settings(storage, game, app_id="demo")
    db_health.step(storage, game_id, datetime.now(UTC))
    storage.set_definition(game_id, "demo", EventDefinition(description="Demo definition"))
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.execute(
            "INSERT INTO dictionary_drafts VALUES (?, ?, ?, ?, ?)",
            ("demo", "description", str(uuid4()), "certain", "file.cs"),
        )
    saved = insights.save_funnel(storage, game_id, None, {"name": "Test funnel", "steps": []})
    first = copy_records(storage.root, clickhouse)
    assert (
        first["games"],
        first["dictionary"],
        first["mcp_key_use"],
        first["nutbot_messages"],
    ) == (1, 1, 1, 2)
    assert copy_records(storage.root, clickhouse) == first
    assert copy_records(storage.root, clickhouse, verify_only=True) == first
    records = Records(clickhouse)
    row = records.one("funnels", game_id=game_id, id=saved["id"])
    records.write("funnels", [{**row, "name": "Injected mismatch"}])
    with pytest.raises(RecordMismatch, match="funnels"):
        copy_records(storage.root, clickhouse, verify_only=True)
    monkeypatch.setattr(Settings, "from_env", lambda: clickhouse_settings)
    assert main(["--verify-only"]) == 1
    assert "funnels" in capsys.readouterr().err


@pytest.mark.parametrize("stop_at", ["workspace_members", "workspace_nutbot", "workspaces"])
def test_workspace_delete_keeps_workspace_until_cleanup_is_complete(
    records_storage, monkeypatch, stop_at
):
    storage = records_storage
    accounts = Accounts(storage, storage.settings)
    workspace = accounts.create_workspace(ACTOR, "Other")["id"]
    accounts.set_nutbot_access(ACTOR, workspace, "everyone")
    accounts.add_person(ACTOR, "member@test", "", "member", workspace, [])
    game = storage.register_game(game_create(), workspace)
    with monkeypatch.context() as patch:
        stop_before(patch, storage.records, stop_at)
        with pytest.raises(InterruptedWrite):
            accounts.delete_workspace(ACTOR, workspace, "Other", delete_games=True)
    assert storage.records.one("workspaces", id=workspace)
    assert not storage.records.one("games", id=game["id"])
    assert (
        accounts.delete_workspace(ACTOR, workspace, "Other", delete_games=True)["status"]
        == "deleted"
    )
    assert not storage.records.rows("workspace_members", workspace_id=workspace)
    assert not storage.records.rows("workspace_nutbot", workspace_id=workspace)


def test_records_with_clickhouse_events_use_no_sqlite_game_file(clickhouse_settings, clickhouse):
    settings = replace(clickhouse_settings, records_store="clickhouse", events_store="clickhouse")
    storage = Storage(settings, clickhouse=clickhouse)
    storage.initialize()
    game = storage.register_game(game_create())
    game_id = game["id"]
    when = datetime.now(UTC)
    events = Batch.model_validate(
        {
            "events": [
                event(
                    name="LEVEL_ANALYSIS",
                    environment="development",
                    params={"STATE": "Started", "LEVEL_NUMBER": 1},
                )
            ]
        }
    ).resolved
    insert_events(
        clickhouse,
        game_id,
        [received_event(row, timestamp(when), None, None) for row in events],
        asynchronous=False,
    )
    assert not storage.game_path(game_id).exists()
    assert storage.game_details(game_id)["events"] == 1
    assert storage.get_dictionary(game_id)["LEVEL_ANALYSIS"]["canonical"]
    result = dictionary_import.prepare(storage, game_id, ImportOptions())
    assert "LEVEL_ANALYSIS" in result["file"]["events"]
    fix = {
        "from_environment": "development",
        "to_environment": "production",
        "app_version": None,
        "build": None,
        "note": "Demo",
    }
    assert insights.add_environment_fix(storage, game_id, fix)["events"] == 1
    assert insights.environment_fixes(storage, game_id)["seen"][0]["fix"]
    assert db_health.step(storage, game_id, when)
    assert not db_health.step(storage, game_id, when)
    health = db_health.describe(storage, when)["games"][0]["snapshot"]
    assert (health["active_parts"], health["events"], health["oldest_server_ts"]) == (
        1,
        1,
        timestamp(when),
    )
    stale = db_health.describe(storage, when + timedelta(days=30))["games"][0]
    assert stale["snapshot"] == health
    assert stale["history"] == []
    storage.delete_game(game_id, game["bundle_id"])
    assert clickhouse.read("SELECT count() FROM events").result_rows == [(0,)]
    assert storage.records.rows("environment_fixes", game_id=game_id)
    assert not storage.game_path(game_id).exists()
