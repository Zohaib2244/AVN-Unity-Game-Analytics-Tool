import json
from datetime import datetime

import pytest
from synthetic import generate
from test_backend import event

from avn_analytics.ch import backfill, events
from avn_analytics.models import Batch, GameCreate
from avn_analytics.storage import Storage, full_event


def _game(settings, *, bundle="test.synthetic"):
    storage = Storage(settings)
    storage.initialize()
    game_id = storage.register_game(
        GameCreate(name="Synthetic", bundle_id=bundle, platform="android")
    )["id"]
    return storage, game_id, storage.game_path(game_id)


def _counts(clickhouse):
    return clickhouse.read("SELECT count() FROM events").first_row[0]


def test_backfill_matches_synthetic_and_rerun_is_noop(
    clickhouse, clickhouse_settings, monkeypatch, capsys
):
    storage, game_id, path = _game(clickhouse_settings)
    total = sum(
        storage.ingest(game_id, Batch.model_validate(batch), country=country)["accepted"]
        for country, batch in generate(900, days=8)
    )
    assert backfill.copy_game(clickhouse, game_id, path, block_rows=137) == total
    assert backfill.verify_game(clickhouse, game_id, path)
    output = capsys.readouterr().out
    assert "2026-09-" in output and "MISMATCH" not in output
    assert "ClickHouse events 0" not in output
    assert _counts(clickhouse) == total
    progress = clickhouse.read("SELECT * FROM backfill_progress FINAL").result_rows

    def no_copy(*args, **kwargs):
        pytest.fail("A completed backfill should not attempt to insert a block")

    monkeypatch.setattr(backfill, "insert_events", no_copy)
    assert backfill.copy_game(clickhouse, game_id, path, block_rows=137) == 0
    assert clickhouse.read("SELECT * FROM backfill_progress FINAL").result_rows == progress
    assert _counts(clickhouse) == total


def test_backfill_resume_after_insert_before_checkpoint(
    clickhouse, clickhouse_settings, monkeypatch
):
    storage, game_id, path = _game(clickhouse_settings)
    storage.ingest(game_id, Batch.model_validate({"events": [event() for _ in range(9)]}))
    original = clickhouse.writer.insert
    commits = 0

    def interrupt(table, *args, **kwargs):
        nonlocal commits
        if table == "backfill_progress":
            commits += 1
            if commits == 2:
                raise KeyboardInterrupt
        return original(table, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(clickhouse.writer, "insert", interrupt)
        with pytest.raises(KeyboardInterrupt):
            backfill.copy_game(clickhouse, game_id, path, block_rows=3)
    assert _counts(clickhouse) == 6
    assert clickhouse.read("SELECT last_rowid FROM backfill_progress FINAL").first_row == (3,)
    assert backfill.copy_game(clickhouse, game_id, path, block_rows=3) == 3
    assert _counts(clickhouse) == 9
    assert backfill.verify_game(clickhouse, game_id, path)


def test_cli_verify_detects_wrong_sum_without_writing(
    clickhouse, clickhouse_settings, monkeypatch, capsys
):
    storage, game_id, path = _game(clickhouse_settings)
    storage.ingest(
        game_id, Batch.model_validate({"events": [event(params={"LEVEL_NUMBER": "2.5"})]})
    )
    monkeypatch.setattr(backfill.Settings, "from_env", lambda: clickhouse_settings)
    assert backfill.main(["--all", "--pause-ms", "1"]) == 0
    assert "inserted 1 events" in capsys.readouterr().out
    clickhouse.writer.command(
        """ALTER TABLE events UPDATE params = map('LEVEL_NUMBER', '4.5')
           WHERE game_id = {game:UUID} SETTINGS mutations_sync = 1""",
        parameters={"game": game_id},
    )
    assert backfill.main(["--game", game_id, "--verify-only"]) == 1
    assert _counts(clickhouse) == 1
    output = capsys.readouterr().out
    assert "MISMATCH" in output and "| 2.5 |" in output and "| 4.5 |" in output
    assert "2026-10-04" in output
    assert not backfill.verify_game(clickhouse, game_id, path)


def test_backfill_preserves_legacy_envelopes_and_unusual_dates(clickhouse, clickhouse_settings):
    storage, game_id, path = _game(clickhouse_settings)
    versions = {
        "bad": "not a timestamp",
        "legacy": "Sun, 04 Oct 2026 09:00:00 GMT",
        "old": "1940-01-03T12:00:00+00:00",
        "future": "2201-04-06T10:03:00+00:00",
    }
    expected = {}
    with storage.connect(path) as db:
        for name, client_ts in versions.items():
            moment = "2026-10-05T01:00:00.003201+00:00"
            legacy = event(name=name, client_ts=client_ts, server_ts=moment, country=None)
            db.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                (legacy["event_id"], legacy["name"], client_ts, moment, json.dumps(legacy)),
            )
            expected[name] = full_event(
                db.execute(
                    "SELECT * FROM events WHERE event_id = ?", (legacy["event_id"],)
                ).fetchone()
            )
    assert backfill.copy_game(clickhouse, game_id, path) == 4
    assert backfill.verify_game(clickhouse, game_id, path)
    by_name = {
        name: (client, original, json.loads(payload))
        for name, client, original, payload in clickhouse.read(
            "SELECT name, client_time, client_ts_raw, raw FROM events"
        ).result_rows
    }
    assert by_name == {
        "bad": (datetime(2026, 10, 5, 1, microsecond=3201), versions["bad"], expected["bad"]),
        "legacy": (datetime(2026, 10, 4, 9), None, expected["legacy"]),
        "old": (datetime(1940, 1, 3, 12), None, expected["old"]),
        "future": (datetime(2201, 4, 6, 10, 3), None, expected["future"]),
    }


def test_backfill_block_larger_than_a_form_field(clickhouse, clickhouse_settings):
    # 5,000 event IDs are ~185 KiB as one query parameter, over ClickHouse's 128 KiB form-field
    # limit; the duplicate check must send them in slices (production failed here).
    storage, game_id, path = _game(clickhouse_settings)
    total = sum(
        storage.ingest(game_id, Batch.model_validate(batch), country=country)["accepted"]
        for country, batch in generate(5200, days=1)
    )
    assert total > events.PARAMETER_SLICE * 4
    assert backfill.copy_game(clickhouse, game_id, path, block_rows=5_000) == total
    assert _counts(clickhouse) == total


def test_verify_ignores_events_received_while_it_runs(clickhouse, clickhouse_settings, monkeypatch):
    # On the server, live dual-written events landed in ClickHouse after the (slow) SQLite side
    # was counted and before ClickHouse was, which reported a false MISMATCH.
    storage, game_id, path = _game(clickhouse_settings)
    batches = list(generate(400, days=2))
    early, late = batches[: len(batches) // 2], batches[len(batches) // 2 :]
    for country, batch in early:
        storage.ingest(game_id, Batch.model_validate(batch), country=country)
    backfill.copy_game(clickhouse, game_id, path)
    real = backfill._clickhouse_totals

    def late_arrivals(*args, **kwargs):
        for country, batch in late:
            storage.ingest(game_id, Batch.model_validate(batch), country=country)
        backfill.copy_game(clickhouse, game_id, path)
        return real(*args, **kwargs)

    monkeypatch.setattr(backfill, "_clickhouse_totals", late_arrivals)
    assert backfill.verify_game(clickhouse, game_id, path)


def test_verify_never_counts_every_event_id_in_one_query(
    clickhouse, clickhouse_settings, monkeypatch
):
    # One query over a whole 6.4M-event game went past the per-query memory cap on the server.
    storage, game_id, path = _game(clickhouse_settings)
    for country, batch in generate(400, days=3):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)
    backfill.copy_game(clickhouse, game_id, path)
    queries = []
    real = clickhouse.read

    def spy(sql, *args, **kwargs):
        queries.append(sql)
        return real(sql, *args, **kwargs)

    monkeypatch.setattr(clickhouse, "read", spy)
    assert backfill.verify_game(clickhouse, game_id, path)
    distinct = [sql for sql in queries if "uniqExact" in sql]
    assert len(distinct) > 3
    assert all("{day:String}" in sql or "% slices = part" in sql for sql in distinct)
