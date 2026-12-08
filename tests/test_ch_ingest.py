import json
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime
from threading import Barrier

import pytest
from clickhouse_connect.driver.exceptions import Error as ClickHouseError
from fastapi.testclient import TestClient
from test_backend import event, send

from avn_analytics.api import create_app
from avn_analytics.ch import events
from avn_analytics.config import Settings
from avn_analytics.models import Batch, GameCreate
from avn_analytics.storage import received_event


def register(app, bundle="test.clickhouse"):
    return app.state.storage.register_game(
        GameCreate(name="Test", bundle_id=bundle, platform="ios")
    )


def tally(clickhouse):
    return clickhouse.read(
        "SELECT sum(accepted), sum(duplicates), sum(rejected) FROM ingest_tally"
    ).first_row


def test_clickhouse_round_trips_every_field(clickhouse, clickhouse_settings):
    app = create_app(replace(clickhouse_settings))
    with TestClient(app) as ingest:
        game = register(app)
        incoming = event(
            client_ts="2026-10-05T02:00:00.123456+03:00",
            user_id="signed-in",
            environment="Development",
            params={"mode": "雪", "level": 7, "value": -0.125, "number_text": "007"},
        )
        headers = {
            "X-API-Key": game["key"]["api_key"],
            "CF-IPCountry": "gb",
            "X-AVN-Delivery": "worker",
        }
        response = ingest.post(
            "/v1/events",
            headers=headers,
            json={
                "events": [incoming, incoming],
                "context": {"standard": "avn-events", "standard_version": 2},
            },
        )
        assert response.status_code == 200, response.text
        assert (response.json()["accepted"], response.json()["duplicates"]) == (1, 1)
        dup = send(ingest, game, [incoming])
        assert (dup.json()["accepted"], dup.json()["duplicates"]) == (0, 1)
        assert ingest.post("/v1/events", headers=headers, json={"events": []}).status_code == 400

    resolved = Batch.model_validate(
        {"events": [incoming], "context": {"standard": "avn-events", "standard_version": 2}}
    ).resolved[0]
    expected = received_event(resolved, response.json()["server_ts"], "GB", "worker")
    (stored,) = clickhouse.read("SELECT *, event_date, player FROM events").named_results()
    assert stored["raw"] == json.dumps(expected, ensure_ascii=True, separators=(",", ":"))
    for key in (
        "event_id",
        "name",
        "user_id",
        "device_id",
        "session_id",
        "app_version",
        "build",
        "platform",
        "environment",
        "country",
        "delivery",
        "standard",
        "standard_version",
    ):
        assert stored[key] == expected[key]
    assert stored["params"] == {"mode": "雪", "level": "7", "value": "-0.125", "number_text": "007"}
    assert str(stored["game_id"]) == game["id"]
    assert stored["event_date"] == date(2026, 10, 4)
    assert stored["client_time"] == datetime.fromisoformat(expected["client_ts"]).replace(
        tzinfo=None
    )
    assert stored["server_time"] == datetime.fromisoformat(expected["server_ts"]).replace(
        tzinfo=None
    )
    assert stored["player"] == "signed-in"
    assert stored["client_ts_raw"] is None
    assert tally(clickhouse) == (1, 2, 1)


def test_clickhouse_concurrent_retries_and_game_scope(clickhouse, clickhouse_settings, monkeypatch):
    app = create_app(replace(clickhouse_settings))
    clickhouse.writer.command("SYSTEM STOP MERGES events")
    incoming = event()
    barrier = Barrier(2)
    real = events._new_rows

    def race(*args):
        new = real(*args)
        barrier.wait(timeout=10)
        return new

    with TestClient(app) as ingest:
        game = register(app)
        another = register(app, "test.another")
        with monkeypatch.context() as patch:
            patch.setattr(events, "_new_rows", race)
            with ThreadPoolExecutor(2) as pool:
                results = list(
                    pool.map(lambda _: send(ingest, game, [incoming, incoming]), range(2))
                )
        assert [response.status_code for response in results] == [200, 200]
        assert clickhouse.read("SELECT count() FROM events FINAL").first_row == (1,)
        retry = send(ingest, game, [incoming])
        assert (retry.json()["accepted"], retry.json()["duplicates"]) == (0, 1)
        separate = send(ingest, another, [incoming])
        assert (separate.json()["accepted"], separate.json()["duplicates"]) == (1, 0)
        assert (
            ingest.post(
                "/v1/events", headers={"X-API-Key": game["key"]["api_key"]}, json={"events": []}
            ).status_code
            == 400
        )
    assert clickhouse.read("SELECT count() FROM events FINAL").first_row == (2,)
    assert not list(clickhouse_settings.data_dir.glob("**/*.sqlite*"))


def test_hot_inserts_coalesce_and_skip_table_descriptions(
    clickhouse, clickhouse_settings, monkeypatch
):
    app = create_app(clickhouse_settings)
    for table in ("events", "ingest_tally"):
        clickhouse.writer.command(f"SYSTEM STOP MERGES {table}")
    # Give the concurrent inserts a deterministic window to join the same flush.
    monkeypatch.setitem(events.ASYNC_INSERT, "async_insert_busy_timeout_max_ms", 500)
    barrier = Barrier(4)
    new_rows = events._new_rows

    def find_new_rows(*args):
        found = new_rows(*args)
        barrier.wait(timeout=10)
        return found

    incoming = event(client_ts="2026-11-05T14:00:00Z", environment="Development")
    with TestClient(app) as ingest:
        games = [register(app, f"test.game{i}") for i in range(4)]
        writer = app.state.clickhouse.writer
        execute = writer._execute_operation

        def no_describe(operation):
            assert not operation.text.upper().startswith("DESCRIBE TABLE")
            return execute(operation)

        monkeypatch.setattr(writer, "_execute_operation", no_describe)
        with monkeypatch.context() as patch, ThreadPoolExecutor(4) as pool:
            patch.setattr(events, "_new_rows", find_new_rows)
            results = list(pool.map(lambda game: send(ingest, game, [incoming]), games))
        assert [response.status_code for response in results] == [200] * 4
        assert tally(clickhouse) == (4, 0, 0)
        assert clickhouse.read("SELECT count() FROM session_environments FINAL").first_row == (4,)
        assert clickhouse.read(
            """SELECT table, count() FROM system.parts
               WHERE database = currentDatabase() AND active
                 AND table IN ('events', 'ingest_tally') GROUP BY table ORDER BY table"""
        ).result_rows == [("events", 1), ("ingest_tally", 1)]
        part_bytes = clickhouse.read(
            """SELECT sum(bytes_on_disk) FROM system.parts
               WHERE database = currentDatabase() AND table = 'events' AND active"""
        ).first_row[0]
        assert [app.state.storage.events_bytes(game["id"]) for game in games] == [
            part_bytes // 4
        ] * 4

        # Both identical retries are counted once each, even with async inserts and no merges.
        for _ in range(2):
            retry = send(ingest, games[0], [incoming])
            assert (retry.json()["accepted"], retry.json()["duplicates"]) == (0, 1)
        for _ in range(2):
            app.state.storage.record_rejected(games[0]["id"], "android", "1.0.0")
        assert tally(clickhouse) == (4, 2, 2)


def test_clickhouse_unreachable_at_startup(tmp_path):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        settings = Settings(
            data_dir=tmp_path, clickhouse_url=f"http://127.0.0.1:{reserved.getsockname()[1]}"
        )
        with pytest.raises(ClickHouseError):
            with TestClient(create_app(settings)):
                pass
    assert not list(tmp_path.glob("**/*.sqlite*"))


def test_retry_preserves_original_receipt(clickhouse, clickhouse_settings):
    app = create_app(clickhouse_settings)
    incoming = event(client_ts="1850-01-01T00:00:00Z")
    with TestClient(app) as ingest:
        game = register(app)
        first = send(ingest, game, [incoming]).json()
        assert first["accepted"] == 1
        assert send(ingest, game, [incoming]).json()["duplicates"] == 1
        assert send(ingest, game, [incoming]).json()["duplicates"] == 1
    (stored,) = clickhouse.read(
        "SELECT client_time, server_time, client_ts_raw, raw FROM events"
    ).result_rows
    assert stored[:3] == (
        datetime.fromisoformat(first["server_ts"]).replace(tzinfo=None),
        datetime.fromisoformat(first["server_ts"]).replace(tzinfo=None),
        "1850-01-01T00:00:00.000000+00:00",
    )
    assert json.loads(stored[3])["server_ts"] == first["server_ts"]


def test_legacy_numbers_in_envelope_text_fields_are_kept_as_text():
    """Rows stored before the API checked types may hold a number where text is expected; the
    backfill maps them with row_for, which must not hand the client a number for a text column."""
    envelope = {
        "event_id": "00000000-0000-4000-8000-000000000001",
        "name": "level_start",
        "params": {"level": 3},
        "client_ts": "2026-01-02T03:04:05.000000+00:00",
        "server_ts": "2026-01-02T03:04:06.000000+00:00",
        "device_id": 42,
        "session_id": 7,
        "app_version": 7,
        "build": 101,
        "platform": "android",
        "environment": None,
    }
    row = events.row_for(envelope, "11111111-1111-4111-8111-111111111111")
    assert (row.device_id, row.session_id, row.app_version, row.build) == ("42", "7", "7", "101")
    assert row.platform == "android" and row.environment is None
    assert row.params == {"level": "3"}
