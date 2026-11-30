"""The Players page read from the kept activity rows (activity.py) gives exactly what reading
every fact gives: the same rows, sessions, lengths and statuses, sorted and paged the same."""

from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from parity import make_storage
from synthetic import ANCHOR
from synthetic_sdk import generate as generate_sdk

from avn_analytics import activity, cleanup, insights, session_state
from avn_analytics.models import Batch, GameCreate, timestamp

SORTS = tuple(insights.PLAYER_TABLE_KEYS) + ("version",)
FILTERS = (
    {},
    {"exclude_environments": insights.TEST_ENVIRONMENTS},
    {"countries": ["IN", "US"], "app_versions": ["1.2.0", "1.3.0", "1.4.0", "1.5.0"]},
    {"exclude_app_versions": ["1.5.0"]},
    {"segments": [{"event": "session_end"}]},  # never exact from the rows: read every fact
)


def _game(storage, name="players"):
    return storage.register_game(
        GameCreate(name=name, bundle_id=f"com.avn.{name}", platform="android")
    )["id"]


def _send(storage, game_id, events, country="US"):
    storage.ingest(game_id, Batch.model_validate({"events": events}), country=country)


def _ingest(storage, game_id, count=1500, seed=5):
    for country, batch in generate_sdk(count, seed=seed, days=20, batch_size=100):
        storage.ingest(game_id, Batch.model_validate(batch), country=country)


def _at(day, hour, minute=0, second=0):
    moment = ANCHOR - timedelta(days=day) + timedelta(hours=hour, minutes=minute, seconds=second)
    return timestamp(moment)


def _event(name, client_ts, session, params=None, **envelope):
    return {
        "event_id": str(uuid5(NAMESPACE_URL, f"{session}-{name}-{client_ts}")),
        "name": name,
        "params": params or {},
        "device_id": envelope.pop("device_id", f"device-{session}"),
        "session_id": session,
        "app_version": envelope.pop("app_version", "1.4.0"),
        "build": envelope.pop("build", "104"),
        "platform": "android",
        "client_ts": client_ts,
        **envelope,
    }


def _odd_sessions(storage, game_id):
    """Sessions the synthetic game lacks: one across midnight whose version changes in the
    middle, one with time away and no end, a quit by a signed-in player, levels as text."""
    _send(
        storage,
        game_id,
        [
            _event("session_start", _at(3, -1, 50), "cross", {"session_timeout_seconds": 600}),
            _event("APP_ANALYSIS", _at(3, -1, 55), "cross", {"STATE": "Background"}),
            _event(
                "APP_ANALYSIS",
                _at(3, 0, 5),
                "cross",
                {"STATE": "Foreground", "AWAY_SECONDS": 300.5, "LEVEL_NUMBER": 7},
                app_version="1.5.0",
            ),
            _event("level", _at(3, 0, 9), "cross", {"LEVEL_NUMBER": 9.5}, app_version="1.5.0"),
            _event("session_start", _at(5, 10), "away", {"seq": 1}),
            _event(
                "APP_ANALYSIS",
                _at(5, 10, 20),
                "away",
                {"STATE": "Foreground", "AWAY_SECONDS": 120, "seq": 2},
            ),
            _event(
                "APP_ANALYSIS",
                _at(5, 10, 40),
                "away",
                {"STATE": "Foreground", "AWAY_SECONDS": 4000, "seq": 3},
            ),
            _event("level", _at(5, 10, 45), "away", {"LEVEL_NUMBER": "12", "seq": 4}),
            _event("session_start", _at(2, 8), "quit", user_id="signed-in", device_id="dev-q"),
            _event(
                "session_end",
                _at(2, 8, 30),
                "quit",
                {"end_reason": "quit", "duration_seconds": 1700.25},
                user_id="signed-in",
                device_id="dev-q",
            ),
            _event("level", _at(2, 9), "quit", {"LEVEL_NUMBER": 3}, device_id="dev-q"),
        ],
        country="IN",
    )


def _refresh(storage, game_id, **limits):
    with storage.connect(storage.game_path(game_id)) as connection:
        connection.isolation_level = None
        return activity.refresh(connection, **limits)


def _pair(tmp_path):
    """Two servers on one data directory: one reads the kept rows, one every fact."""
    rolled = make_storage(tmp_path, analytics_read_mode="facts", read_cache_seconds=0)
    plain = make_storage(
        tmp_path, analytics_read_mode="facts", read_cache_seconds=0, activity_rollup=False
    )
    return rolled, plain


def _windows():
    end = (ANCHOR + timedelta(days=1)).replace(hour=0)
    for days, shift in ((21, 0), (7, 0), (4, 0), (1, 0), (7, 7)):
        moment = end - timedelta(hours=shift)
        yield timestamp(moment - timedelta(days=days)), timestamp(moment)
    # Not whole hours: read every fact, rows or not.
    yield _at(10, 0, 30), timestamp(end)


def _table(storage, game_id, start, end, chosen):
    table = insights.player_table(storage, game_id, start, end, chosen)
    return {**table, "rows": sorted(table["rows"], key=lambda row: row["player"])}


def _answers(storage, game_id):
    answers = {}
    windows = list(_windows())
    for start, end in windows:
        for index, chosen in enumerate(FILTERS):
            key = (start, end, index)
            answers[("table", *key)] = _table(storage, game_id, start, end, chosen)
            answers[("players", *key)] = insights.players(storage, game_id, start, end, chosen)
            answers[("length", *key)] = insights.players(
                storage, game_id, start, end, chosen, sort="session_length", order="asc", offset=4
            )
    start, end = windows[0]
    for sort in SORTS:
        for order in ("desc", "asc"):
            answers[("sort", sort, order)] = insights.players(
                storage, game_id, start, end, {}, sort=sort, order=order, limit=9, offset=2
            )
    # Searches, conditions and metrics always read every fact.
    answers["search"] = insights.players(storage, game_id, start, end, {}, search="dev")
    return answers


def _same(rolled, plain, game_id):
    found = _answers(rolled, game_id)
    assert found == _answers(plain, game_id)
    return found


def _clock(monkeypatch, moment):
    monkeypatch.setattr(session_state, "clock", lambda: moment)


def test_players_read_the_same_from_the_kept_rows_as_from_every_fact(tmp_path, monkeypatch):
    rolled, plain = _pair(tmp_path)
    game_id = _game(rolled)
    _ingest(rolled, game_id)
    _odd_sessions(rolled, game_id)
    # Driven by hand so each state is seen: nothing kept, part kept, all kept.
    monkeypatch.setattr(activity, "refreshed", lambda storage, game_id: None)
    received = datetime.now(UTC)
    for now in (received, received + timedelta(days=2)):  # sessions open, then all closed
        _clock(monkeypatch, now)
        _same(rolled, plain, game_id)
    through = _refresh(rolled, game_id, max_rows=600, chunk_rows=250)
    assert 0 < through < 1500
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id)
    for now in (received, received + timedelta(days=2)):
        _clock(monkeypatch, now)
        found = _same(rolled, plain, game_id)
    lengths = [
        row["avg_session_seconds"] for row in found[("players", *next(_windows()), 0)]["players"]
    ]
    assert any(lengths)
    # New events after the kept rows, one of them late into a session already kept.
    with rolled.connect(rolled.game_path(game_id)) as connection:
        old = connection.execute(
            "SELECT session_id, device_id, app_version, build, min(client_ts) AS first"
            " FROM analytics_facts WHERE name='session_start' AND client_ts < ?"
            " GROUP BY session_id ORDER BY session_id LIMIT 1",
            (_at(4, 0),),
        ).fetchone()
    late = _event(
        "APP_ANALYSIS",
        old["first"],
        old["session_id"],
        {"STATE": "Foreground", "AWAY_SECONDS": 30},
        device_id=old["device_id"],
        app_version=old["app_version"],
        build=old["build"],
    )
    # Two more for the session crossing the 4-day range's start: that read now counts as many of
    # its events as were kept, yet not the same ones.
    more = [
        _event("level", _at(3, 0, 20), "cross", {"LEVEL_NUMBER": 10}, app_version="1.5.0"),
        _event("session_end", _at(3, 0, 30), "cross", {"end_reason": "quit"}, app_version="1.5.0"),
    ]
    _send(rolled, game_id, [late, *more])
    _ingest(rolled, game_id, count=400, seed=6)
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id, chunk_rows=97)
    with rolled.connect(rolled.game_path(game_id)) as connection:
        kept = connection.execute(
            "SELECT events FROM activity_sessions WHERE session_id=?", (old["session_id"],)
        ).fetchone()[0]
        facts = connection.execute(
            "SELECT count(*) FROM analytics_facts WHERE session_id=?", (old["session_id"],)
        ).fetchone()[0]
    assert kept == facts  # the late event redid its session
    for now in (received, received + timedelta(days=2)):
        _clock(monkeypatch, now)
        _same(rolled, plain, game_id)


def test_deleted_facts_start_the_session_rows_again(tmp_path, monkeypatch):
    rolled, plain = _pair(tmp_path)
    game_id = _game(rolled)
    _ingest(rolled, game_id, count=800)
    _odd_sessions(rolled, game_id)
    _refresh(rolled, game_id)
    monkeypatch.setattr(activity, "refreshed", lambda storage, game_id: None)
    _clock(monkeypatch, datetime.now(UTC) + timedelta(days=2))
    cleanup.delete(rolled, game_id, ["1.4.0"])
    with rolled.connect(rolled.game_path(game_id)) as connection:
        assert activity.current(connection) is None
    _same(rolled, plain, game_id)
    _refresh(rolled, game_id)
    with rolled.connect(rolled.game_path(game_id)) as connection:
        assert activity.current(connection) is not None
        assert connection.execute("SELECT count(*) FROM activity_sessions").fetchone()[0]
    _same(rolled, plain, game_id)


def test_a_kept_session_is_used_only_when_the_read_counts_all_its_events(tmp_path, monkeypatch):
    rolled, _plain = _pair(tmp_path)
    game_id = _game(rolled)
    _odd_sessions(rolled, game_id)
    _refresh(rolled, game_id)
    used = []
    real = activity.session_states

    def counted(rows):
        states = real(rows)
        used.extend(session for _player, session in states)
        return states

    monkeypatch.setattr(activity, "session_states", counted)
    end = timestamp((ANCHOR + timedelta(days=1)).replace(hour=0))
    insights.player_table(rolled, game_id, _at(30, 0), end)
    assert used == []  # every session whole and kept
    insights.player_table(rolled, game_id, _at(3, 0), end)
    assert used == ["cross"]  # crosses the start of the range
    used.clear()
    insights.player_table(rolled, game_id, _at(30, 0), end, {"app_versions": ["1.5.0"]})
    assert used == ["cross"]  # the filter keeps part of it
