import json

import pytest
from parity import make_storage

from avn_analytics import activity, cleanup
from avn_analytics.models import GameCreate, timestamp


@pytest.mark.parametrize("source", ["raw", "facts", "activity"])
def test_numeric_versions_are_listed_as_text_and_delete_their_facts(tmp_path, source):
    storage = make_storage(tmp_path, activity_rollup=source == "activity")
    game = storage.register_game(
        GameCreate(name="Versions", bundle_id="com.avn.versions", platform="android")
    )["id"]
    path = storage.game_path(game)
    now = timestamp()
    with storage.connect(path) as db:
        db.executemany(
            "INSERT INTO events (event_id, name, client_ts, server_ts, payload) "
            "VALUES (?, 'start', ?, ?, ?)",
            [
                (f"event-{index}", now, now, json.dumps({"app_version": version}))
                for index, version in enumerate([7, "1.0", "1.1", "7"])
            ],
        )
        if source == "raw":
            db.execute("UPDATE analytics_meta SET value='0' WHERE key='ready'")
        db.commit()
        if source == "activity":
            assert activity.SUMMARY.refresh(db) > 0
    assert {
        row["app_version"]: row["events"] for row in cleanup.versions(storage, game)["versions"]
    } == {"7": 2, "1.0": 1, "1.1": 1}
    assert cleanup.delete(storage, game, ["7"]) == 2
    with storage.connect(path) as db:
        for table in ("events", "analytics_facts"):
            assert [
                row[0] for row in db.execute(f"SELECT event_id FROM {table} ORDER BY event_id")
            ] == ["event-1", "event-2"]
