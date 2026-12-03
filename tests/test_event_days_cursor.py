"""A cursor at 0 or far behind the facts is not read (the live tail is slower than the facts)."""

from parity import make_storage
from synthetic_sdk import generate as generate_sdk

from avn_analytics import event_days, insights, summaries
from avn_analytics.models import Batch, GameCreate


def test_a_cursor_far_behind_is_not_used(tmp_path):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game = storage.register_game(GameCreate(name="z", bundle_id="com.avn.z", platform="android"))
    for country, batch in generate_sdk(3000, seed=5, days=20, batch_size=100):
        storage.ingest(game["id"], Batch.model_validate(batch), country=country)
    with storage.connect(storage.game_path(game["id"])) as connection:
        connection.isolation_level = None
        event_days.refresh(connection, max_rows=0)  # installed (or just rebuilt): cursor 0
        assert event_days.current(connection) == 0
        source = insights.read_source(storage, connection)
        table = event_days.scoped(
            storage,
            connection,
            source,
            "2026-01-01T00:00:00.000000+00:00",
            "2027-01-01T00:00:00.000000+00:00",
            {},
            ["APP_ANALYSIS"],
        )
    # Every fact would go through the 32-column GROUP BY: slower than the reader's own path.
    assert table is None


def test_a_cursor_within_reach_is_used_and_one_beyond_it_is_not(tmp_path, monkeypatch):
    storage = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    game = storage.register_game(GameCreate(name="z", bundle_id="com.avn.z", platform="android"))
    for country, batch in generate_sdk(3000, seed=5, days=20, batch_size=100):
        storage.ingest(game["id"], Batch.model_validate(batch), country=country)

    def read(connection):
        source = insights.read_source(storage, connection)
        return event_days.scoped(
            storage,
            connection,
            source,
            "2026-01-01T00:00:00.000000+00:00",
            "2027-01-01T00:00:00.000000+00:00",
            {},
            ["APP_ANALYSIS"],
        )

    with storage.connect(storage.game_path(game["id"])) as connection:
        connection.isolation_level = None
        event_days.refresh(connection, max_rows=1000, chunk_rows=500)
        assert 0 < event_days.current(connection) < 3000
        assert read(connection) is not None  # behind by less than REFRESH_ROWS
        monkeypatch.setattr(summaries, "REFRESH_ROWS", 100)
        assert read(connection) is None  # behind by more: the reader uses the facts
        event_days.refresh(connection)
        assert read(connection) is not None  # caught up
