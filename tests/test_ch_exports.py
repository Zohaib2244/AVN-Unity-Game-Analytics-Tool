"""The export ZIP contract, generated natively by ClickHouse, on synthetic games."""

import gzip
import hashlib
import io
import json
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime

import pyarrow.parquet as pq
import pytest
from ch_pages import AUTH, both_apps
from fastapi import HTTPException
from golden import golden

from avn_analytics import exports


def unpack(path):
    with zipfile.ZipFile(path) as archive:
        rows = [
            json.loads(line)
            for line in gzip.decompress(archive.read("events.jsonl.gz")).splitlines()
        ]
        manifest = json.loads(archive.read("manifest.json"))
        table = pq.read_table(io.BytesIO(archive.read("events.parquet")))
        documents = {name: archive.read(name) for name in ("events.md", "ANALYSIS.md")}
    return rows, manifest, table, documents


def _plain(value):
    """A value as == compares it: times in UTC, whole floats as integers."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _digest(value):
    text = json.dumps(_plain(value), sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def fingerprint(unpacked):
    """What an export ZIP holds, compactly: the JSONL rows, the manifest (without the export time
    and byte count), the documents, and the Parquet columns, types and values. Native Parquet
    writes JSON without whitespace, so its parameter objects are compared decoded."""
    rows, manifest, table, documents = unpacked
    manifest = {k: v for k, v in manifest.items() if k not in ("exported_at", "uncompressed_bytes")}
    values = [{**row, "params_json": json.loads(row["params_json"])} for row in table.to_pylist()]
    return {
        "rows": len(rows),
        "rows_sha256": _digest(rows),
        "manifest": manifest,
        "documents": {name: hashlib.sha256(text).hexdigest() for name, text in documents.items()},
        "columns": table.column_names,
        "types": [str(field.type) for field in table.schema],
        "values_sha256": _digest(values),
    }


def compare(expected, actual):
    """`expected` is a recorded fingerprint (tests/golden), `actual` an unpacked ZIP. The game's
    workspace ID is made anew for every test run, so it is left out."""
    assert _settled(fingerprint(actual)) == _settled(expected)


def _settled(found):
    game = {key: value for key, value in found["manifest"]["game"].items() if key != "workspace_id"}
    return {**found, "manifest": {**found["manifest"], "game": game}}


def _old(path):
    try:
        return fingerprint(unpack(path))
    finally:
        path.unlink()


@pytest.mark.parametrize("basis", ["client_ts", "server_ts"])
@pytest.mark.parametrize(
    "filters", [{}, {"exclude_environments": ["editor", "development"]}, {"countries": ["US"]}]
)
def test_export_matches(ch_games, monkeypatch, basis, filters):
    storage = ch_games.storage
    game = ch_games.sdk
    args = (game, "custom", date(2026, 1, 1), basis, date(2027, 1, 1), filters)
    old = golden(lambda: _old(exports.build_export(storage, *args)))
    monkeypatch.setattr(storage, "settings", replace(storage.settings, reads="clickhouse"))
    monkeypatch.setattr(storage, "clickhouse", ch_games.clickhouse)
    new = exports.build_export(storage, *args)
    try:
        compare(old, unpack(new))
    finally:
        new.unlink()


@pytest.mark.parametrize("basis", ["client_ts", "server_ts"])
@pytest.mark.parametrize(
    "chosen",
    [
        {"app_versions": ["1.1", "1.7"]},
        {
            "app_versions": ["1.1"],
            "exclude_environments": ["editor", "development", "test", "debug"],
        },
        {"app_versions": ["1.1"], "segments": [{"event": "level_complete", "does": "did"}]},
    ],
)
def test_mapped_game_export_matches(ch_games, monkeypatch, basis, chosen):
    storage = ch_games.storage
    args = (ch_games.parity, "custom", date(2026, 1, 1), basis, date(2027, 1, 1), chosen)
    old = golden(lambda: _old(exports.build_export(storage, *args)))
    monkeypatch.setattr(storage, "settings", replace(storage.settings, reads="clickhouse"))
    monkeypatch.setattr(storage, "clickhouse", ch_games.clickhouse)
    new = exports.build_export(storage, *args)
    try:
        compare(old, unpack(new))
    finally:
        new.unlink()


def test_empty_export(ch_games, monkeypatch):
    storage = ch_games.storage
    args = (ch_games.sdk, "day", date(2020, 1, 1), "client_ts")
    old = golden(lambda: _old(exports.build_export(storage, *args)))
    monkeypatch.setattr(storage, "settings", replace(storage.settings, reads="clickhouse"))
    monkeypatch.setattr(storage, "clickhouse", ch_games.clickhouse)
    new = exports.build_export(storage, *args)
    try:
        compare(old, unpack(new))
    finally:
        new.unlink()


def test_size_limit_cleans_zip(ch_games, monkeypatch):
    storage = ch_games.storage
    monkeypatch.setattr(
        storage, "settings", replace(storage.settings, reads="clickhouse", max_export_bytes=1)
    )
    monkeypatch.setattr(storage, "clickhouse", ch_games.clickhouse)
    before = set((storage.root / "exports").iterdir())
    with pytest.raises(HTTPException) as failure:
        exports.build_export(
            storage, ch_games.sdk, "custom", date(2026, 1, 1), "client_ts", date(2027, 1, 1)
        )
    assert failure.value.status_code == 413
    assert set((storage.root / "exports").iterdir()) == before


def test_route_selects_clickhouse(ch_games):
    with both_apps(ch_games) as clients:
        answers = [
            client.get(
                f"/v1/games/{ch_games.sdk}/export",
                params={"date": "2026-09-25", "basis": "client_ts"},
                headers=AUTH,
            )
            for client in clients
        ]
        assert all(answer.status_code == 200 for answer in answers)
        expected = golden(lambda: fingerprint(unpack(io.BytesIO(answers[0].content))))
        assert expected["manifest"]["event_count"] > 0
        compare(expected, unpack(io.BytesIO(answers[1].content)))


def test_clickhouse_records_need_no_sqlite(clickhouse, clickhouse_settings, tmp_path, monkeypatch):
    from ch_load import load_game
    from parity import make_storage
    from test_backend import event

    from avn_analytics.ch.copy_records import copy_records
    from avn_analytics.models import Batch, GameCreate
    from avn_analytics.storage import Storage

    storage = make_storage(tmp_path)
    game = storage.register_game(
        GameCreate(name="Export", bundle_id="com.avn.export", platform="android")
    )["id"]
    storage.ingest(
        game,
        Batch(
            events=[
                event(params={"level": 1, "mixed": 3, "score": 1.5, "quoted`key": "café"}),
                event(params={"level": 2, "mixed": "three"}),
            ]
        ),
    )
    load_game(clickhouse, storage, game)
    args = (game, "day", date(2026, 10, 1), "client_ts")
    old = _old(exports.build_export(storage, *args))
    copy_records(tmp_path, clickhouse)
    settings = replace(
        clickhouse_settings,
        data_dir=tmp_path,
        reads="clickhouse",
        records_store="clickhouse",
        events_store="clickhouse",
    )
    moved = Storage(settings, clickhouse=clickhouse)

    def no_sqlite(*args, **kwargs):
        pytest.fail("ClickHouse export opened SQLite")

    monkeypatch.setattr(moved, "connect", no_sqlite)
    new = exports.build_export(moved, *args)
    try:
        compare(old, unpack(new))
    finally:
        new.unlink()


def test_raw_envelope_dedup_and_unrepresentable_time(clickhouse, clickhouse_settings, monkeypatch):
    from datetime import UTC, datetime

    from test_backend import event

    from avn_analytics.ch.events import EventRow, row_for
    from avn_analytics.models import GameCreate
    from avn_analytics.storage import Storage

    settings = replace(
        clickhouse_settings,
        reads="clickhouse",
        records_store="clickhouse",
        events_store="clickhouse",
    )
    storage = Storage(settings, clickhouse=clickhouse)
    storage.initialize()
    game = storage.register_game(
        GameCreate(name="Raw", bundle_id="com.avn.raw", platform="android")
    )["id"]
    raw = {
        **event(),
        "client_ts": "not-a-time",
        "server_ts": "2026-10-01T00:00:00.000000+00:00",
        "legacy_extra": {"text": "café\nkeep me"},
    }
    row = row_for(raw, game)
    clickhouse.writer.insert("events", [row, row], column_names=EventRow._fields)
    monkeypatch.setattr(storage, "connect", lambda *a, **k: pytest.fail("SQLite read"))
    path = exports.build_export(storage, game, "day", date(2026, 10, 1), "server_ts")
    try:
        rows, manifest, table, _ = unpack(path)
        assert rows == [raw]
        assert manifest["event_count"] == table.num_rows == 1
        assert table.column("client_ts").to_pylist() == [datetime(2026, 10, 1, tzinfo=UTC)]
        with zipfile.ZipFile(path) as archive:
            assert manifest["uncompressed_bytes"] == len(
                gzip.decompress(archive.read("events.jsonl.gz"))
            )
    finally:
        path.unlink()


def test_parquet_failure_cleans_zip(ch_games, monkeypatch):
    from contextlib import contextmanager
    from uuid import uuid4

    from avn_analytics.ch import QueryStopped

    storage = ch_games.storage
    monkeypatch.setattr(storage, "settings", replace(storage.settings, reads="clickhouse"))
    monkeypatch.setattr(storage, "clickhouse", ch_games.clickhouse)
    stream = ch_games.clickhouse.stream
    closed = []

    @contextmanager
    def fail_parquet(*args, fmt, **kwargs):
        if fmt == "Parquet":
            raise QueryStopped(uuid4(), "memory_limit")
        try:
            with stream(*args, fmt=fmt, **kwargs) as response:
                yield response
        finally:
            closed.append(fmt)

    monkeypatch.setattr(ch_games.clickhouse, "stream", fail_parquet)
    before = set((storage.root / "exports").iterdir())
    with pytest.raises(QueryStopped, match="memory_limit"):
        exports.build_export(storage, ch_games.sdk, "day", date(2026, 10, 1), "client_ts")
    assert closed == ["JSONEachRow"]
    assert set((storage.root / "exports").iterdir()) == before
