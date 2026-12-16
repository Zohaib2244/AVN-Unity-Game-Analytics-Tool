import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from fastapi.testclient import TestClient

from avn_analytics.api import create_app
from avn_analytics.ch import QueryStopped, connect, migrate, migrations

_SLOW_QUERY = "SELECT sum(sleepEachRow(0.000025)) FROM numbers(1000000)"


def test_migrations_apply_twice(clickhouse):
    sql = "SELECT * FROM schema_migrations ORDER BY version"
    initial = clickhouse.read(sql).result_rows
    migrate(clickhouse.writer)
    assert clickhouse.read(sql).result_rows == initial
    assert (0, "000_schema_migrations.sql") in [row[:2] for row in initial]


def test_migrations_run_in_order_and_retry_after_failure(clickhouse, tmp_path, monkeypatch):
    schema = tmp_path / "schema"
    schema.mkdir()
    bootstrap = Path(migrations.__file__).with_name("schema") / "000_schema_migrations.sql"
    (schema / bootstrap.name).write_bytes(bootstrap.read_bytes())
    (schema / "991_next.sql").write_text(
        "ALTER TABLE migration_test ADD COLUMN IF NOT EXISTS value String", encoding="utf-8"
    )
    (schema / "990_first.sql").write_text(
        "CREATE TABLE IF NOT EXISTS migration_test (id UInt64) ENGINE=MergeTree ORDER BY id",
        encoding="utf-8",
    )
    failed = schema / "992_retry.sql"
    failed.write_text("ALTER TABLE missing_table ADD COLUMN flag UInt8", encoding="utf-8")
    monkeypatch.setattr(migrations, "files", lambda _: tmp_path)

    with pytest.raises(DatabaseError):
        migrate(clickhouse.writer)
    sql = "SELECT version FROM schema_migrations WHERE version >= 990 ORDER BY version"
    assert clickhouse.read(sql).result_rows == [(990,), (991,)]

    failed.write_text(
        "ALTER TABLE migration_test ADD COLUMN IF NOT EXISTS flag UInt8", encoding="utf-8"
    )
    migrate(clickhouse.writer)
    assert clickhouse.read(sql).result_rows == [(990,), (991,), (992,)]
    columns = clickhouse.read(
        """SELECT name FROM system.columns
        WHERE database = currentDatabase() AND table = 'migration_test'
        ORDER BY position"""
    ).result_rows
    assert columns == [("id",), ("value",), ("flag",)]


def test_a_migration_file_may_hold_several_statements(clickhouse, tmp_path, monkeypatch):
    schema = tmp_path / "schema"
    schema.mkdir()
    bootstrap = Path(migrations.__file__).with_name("schema") / "000_schema_migrations.sql"
    (schema / bootstrap.name).write_bytes(bootstrap.read_bytes())
    (schema / "990_pair.sql").write_text(
        "-- two tables; one file\n"
        "CREATE TABLE IF NOT EXISTS pair_a (id UInt64) ENGINE=MergeTree ORDER BY id;\n\n"
        "CREATE TABLE IF NOT EXISTS pair_b (id UInt64)\n    ENGINE=MergeTree ORDER BY id;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrations, "files", lambda _: tmp_path)
    migrate(clickhouse.writer)
    migrate(clickhouse.writer)
    tables = clickhouse.read(
        """SELECT name FROM system.tables
        WHERE database = currentDatabase() AND name LIKE 'pair_%' ORDER BY name"""
    ).result_rows
    assert tables == [("pair_a",), ("pair_b",)]


def test_startup_migrates_empty_database(clickhouse_settings):
    settings = replace(clickhouse_settings, admin_token="x" * 32)
    for admin in (False, True):
        app = create_app(settings, admin=admin)
        with TestClient(app):
            assert app.state.clickhouse.read(
                "SELECT name FROM schema_migrations WHERE version = 0"
            ).first_row == ("000_schema_migrations.sql",)


def test_read_user_and_limits(clickhouse):
    assert clickhouse.read(
        """
        SELECT currentUser(), getSetting('readonly'), getSetting('max_execution_time'),
               getSetting('max_memory_usage'), getSetting('max_rows_to_read'),
               getSetting('max_bytes_before_external_join'),
               getSetting('optimize_and_compare_chain')
        """
    ).first_row == ("avn_read", 1, 10, 128 * 1024**2, 100_000_000, 16 * 1024**2, False)
    first_id = UUID(clickhouse.read("SELECT initialQueryID()").first_row[0])
    second_id = UUID(clickhouse.read("SELECT initialQueryID()").first_row[0])
    assert first_id != second_id
    total = clickhouse.read("SELECT count() FROM schema_migrations").first_row
    with pytest.raises(DatabaseError) as raised:
        clickhouse.read("INSERT INTO schema_migrations (version, name) VALUES (1, 'forbidden')")
    assert raised.value.code in (164, 497)
    assert clickhouse.read("SELECT count() FROM schema_migrations").first_row == total


def test_read_timeout_is_reported(clickhouse_settings):
    query_id = uuid4()
    with connect(replace(clickhouse_settings, query_seconds=1)) as clickhouse:
        with pytest.raises(QueryStopped) as raised:
            clickhouse.read(_SLOW_QUERY, query_id=query_id)
        assert (raised.value.reason, raised.value.query_id) == ("timeout", query_id)


def test_cancel_running_read_by_query_id(clickhouse):
    query_id = uuid4()
    with ThreadPoolExecutor(1) as pool:
        read = pool.submit(clickhouse.read, _SLOW_QUERY, query_id=query_id)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            active = clickhouse.writer.query(
                "SELECT count() FROM system.processes WHERE query_id = {id:String}",
                parameters={"id": str(query_id)},
            ).first_row
            if active == (1,):
                break
            time.sleep(0.02)
        else:
            pytest.fail("The read did not appear in system.processes")
        clickhouse.cancel(query_id)
        with pytest.raises(QueryStopped) as raised:
            read.result(timeout=5)
        assert (raised.value.reason, raised.value.query_id) == ("cancelled", query_id)


def test_final_reads_versioned_writes_and_tombstones(clickhouse):
    clickhouse.writer.command(
        """
        CREATE TABLE test_records (id UInt64, value String, version UInt64, is_deleted UInt8)
        ENGINE = ReplacingMergeTree(version, is_deleted) ORDER BY id
        """
    )
    clickhouse.writer.command("SYSTEM STOP MERGES test_records")
    columns = ["id", "value"]
    sql = "SELECT id, value FROM test_records ORDER BY id"
    clickhouse.write_versioned("test_records", columns, [(1, "first"), (2, "other")], version=1)
    clickhouse.write_versioned("test_records", columns, [(1, "second")], version=2)
    assert clickhouse.read(sql, final=True).result_rows == [(1, "second"), (2, "other")]
    clickhouse.write_versioned("test_records", columns, [(1, "")], version=3, is_deleted=True)
    clickhouse.write_versioned("test_records", columns, [(1, "retry")], version=2)
    assert clickhouse.read(sql).result_rows != [(2, "other")]
    assert clickhouse.read(sql, final=True).result_rows == [(2, "other")]
