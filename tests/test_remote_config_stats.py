"""The per-process Remote Config delivery buffer stays bounded and best effort."""

from datetime import UTC, datetime

from avn_analytics.remote_config_stats import DeliveryBuffer


class InsertSink:
    def __init__(self, error=None):
        self.error = error
        self.rows = []

    @property
    def writer(self):
        return self

    def insert(self, table, rows, **kwargs):
        if self.error:
            raise self.error
        self.rows.extend(rows)


def test_delivery_counts_requests_and_keeps_only_hashed_unique_players():
    buffer = DeliveryBuffer()
    now = datetime(2026, 12, 14, 12, 55, tzinfo=UTC)
    request = {"app_version": "1.2", "platform": "android"}
    for player in ("player-a", "player-a", "player-b"):
        buffer.record("game", request, "served", 4, {"speed": "default"}, player, now)

    sink = InsertSink()
    assert buffer.flush(sink) == 4
    assert len(sink.rows) == 4
    assert sum(row[-2] for row in sink.rows) == 6
    assert {row[-1] for row in sink.rows} == {
        DeliveryBuffer.player_hash("player-a"),
        DeliveryBuffer.player_hash("player-b"),
    }
    assert all("player-" not in row[-1] for row in sink.rows)


def test_delivery_buffer_caps_dimensions_and_unique_player_pairs():
    buffer = DeliveryBuffer(max_buckets=2, max_player_buckets=2)
    now = datetime(2026, 12, 14, tzinfo=UTC)
    buffer.record("game", {"platform": "android"}, "served", 1, {"speed": "default"}, "a", now)
    buffer.record("game", {"platform": "android"}, "served", 1, {"speed": "default"}, "b", now)
    # Request and variable buckets each reject the second distinct player at the pair cap.
    assert buffer.dropped == 2
    buffer.record("game", {"platform": "ios"}, "served", 1, {"speed": "default"}, "c", now)
    assert buffer.dropped == 4
    rows, dropped = buffer.drain()
    assert len(rows) == 2 and dropped == 4
    assert sum(row[-2] for row in rows) == 4


def test_delivery_flush_failure_is_isolated():
    buffer = DeliveryBuffer()
    buffer.record("game", {}, "error", player="a")
    assert buffer.flush(InsertSink(RuntimeError("offline"))) == 0
