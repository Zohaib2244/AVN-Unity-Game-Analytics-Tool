from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from avn_analytics.ch import repartition
from avn_analytics.ch.events import PARTITION_MONTH, EventRow, _new_rows, row_for


def _insert(writer, game, day, *, event_id=None):
    stamp = datetime.combine(day, datetime.min.time(), UTC).isoformat()
    envelope = {
        "event_id": event_id or str(uuid4()),
        "name": "arrived",
        "client_ts": stamp,
        "server_ts": stamp,
        "device_id": "player",
        "environment": "production",
        "params": {"number": 2, "name": "雪"},
    }
    row = row_for(envelope, game)
    writer.insert(
        "events",
        [row],
        column_names=EventRow._fields,
        settings={"async_insert": 0},
    )
    return row


def _rows(writer, table="events"):
    return writer.query(
        f"SELECT *, event_date, player FROM {table} FINAL ORDER BY game_id, event_id"
    ).result_rows


def test_fresh_events_partition_by_month(clickhouse):
    writer = clickhouse.writer
    for game in (str(uuid4()), str(uuid4())):
        inserted = []
        for day in (date(1999, 12, 10), date(2020, 1, 20), date(2026, 3, 10), date(2040, 1, 1)):
            inserted.append(_insert(writer, game, day))
        assert _new_rows(clickhouse, game, inserted) == []
    assert writer.query(
        "SELECT _partition_id, count() FROM events GROUP BY _partition_id ORDER BY _partition_id"
    ).result_rows == [("202001", 4), ("202603", 2), ("203912", 2)]


def test_repartition_checks_counts_and_retains_old_table(clickhouse, monkeypatch):
    writer = clickhouse.writer
    # Re-create the release layout with exactly the same columns and engine as a fresh install.
    ddl = writer.query("SHOW CREATE TABLE events").first_row[0]
    writer.command("DROP TABLE events SYNC")
    writer.command(
        ddl.replace(f"PARTITION BY {PARTITION_MONTH}", f"PARTITION BY (game_id, {PARTITION_MONTH})")
    )
    writer.command("SYSTEM STOP MERGES events")

    game_a, game_b = uuid4(), uuid4()
    january, february = date(2026, 1, 9), date(2026, 2, 3)
    repeated = str(uuid4())
    _insert(writer, game_a, january, event_id=repeated)
    _insert(writer, game_a, january, event_id=repeated)
    _insert(writer, game_b, january)
    _insert(writer, game_b, february)
    expected = _rows(writer)
    assert len(expected) == 3
    assert writer.query("SELECT uniqExact(_partition_id) FROM events").first_row == (3,)

    read_counts = repartition._counts
    with monkeypatch.context() as patch:
        patch.setattr(
            repartition,
            "_counts",
            lambda w, table: read_counts(w, table) if table == "events" else {},
        )
        with pytest.raises(repartition.RepartitionError, match="Per-game row counts differ"):
            repartition.repartition(writer)
    assert _rows(writer) == expected
    assert writer.query("SELECT uniqExact(_partition_id) FROM events").first_row == (3,)

    messages = []
    repartition.repartition(writer, progress=messages.append)
    assert _rows(writer) == _rows(writer, "events_before_month_partition") == expected
    assert writer.query("SELECT uniqExact(_partition_id) FROM events").first_row == (2,)
    assert "Verified 3 events across 2 games." in messages

    # A rerun following already resumed collection must leave both UUIDs and all events alone.
    _insert(writer, game_a, february)
    repartition.repartition(writer, progress=messages.append)
    assert "events already uses monthly partitions." in messages
    assert len(_rows(writer)) == 4
    assert _rows(writer, "events_before_month_partition") == expected
