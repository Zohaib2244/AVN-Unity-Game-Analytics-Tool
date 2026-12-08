"""Levels reads in player ranges (ch/pages/levels.player_ranges).

Every Levels window is per player, so a big game is read one range of players at a time and the
answers merged. The merged answer must be the answer of one read, whatever the number of ranges,
and each range holds about query_memory / ROW_BYTES events, whatever the game's size.

At the test server's caps (256 MiB at most) a read's fixed cost outweighs its per-event cost, so
"one read fails, ranges fit" is shown on millions of events instead: a 5M-event synthetic SDK
game's Levels read stopped at a 2 GiB cap and fits in ranges under 1 GiB (commit messages).
"""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from stores import module_clickhouse
from synthetic import ANCHOR
from test_ch_pages_wave_a import MONTH

from avn_analytics import ch
from avn_analytics.ch.filters import Binder
from avn_analytics.ch.pages import level_progress_sql as sql
from avn_analytics.ch.pages import levels
from avn_analytics.models import timestamp

# A game the CAP connection reads in more than one range, and one read still fits LARGEST.
BIG_EVENTS = 250_000
CAP = 240 * 1024**2
LARGEST = 256 * 1024**2
WINDOW = (timestamp(ANCHOR - timedelta(days=30)), timestamp(ANCHOR))


def _ranges(monkeypatch, clickhouse, events, count):
    """Make player_ranges cut about `count` ranges of `events` history events."""
    monkeypatch.setattr(levels, "ROW_BYTES", clickhouse._settings.query_memory * count // events)


def _answers(clickhouse, storage, game, start, end, level):
    return {
        "table": levels.level_progress(clickhouse, storage, game, start, end),
        "first": levels.level_progress(
            clickhouse, storage, game, start, end, scope="first_session", exclude_returners=True
        ),
        "paged": levels.level_progress(clickhouse, storage, game, start, end, limit=3, sort="drop"),
        "features": levels.level_features(clickhouse, storage, game, start, end),
        "players": levels.level_players(
            clickhouse, storage, game, start, end, None, level, "total_drop", limit=200
        ),
        "returning": levels.level_players(
            clickhouse, storage, game, start, end, None, level + 1, "returning", limit=200
        ),
    }


def _history(clickhouse, game):
    (count,) = clickhouse.read(
        "SELECT count() FROM events WHERE game_id = {g:UUID} AND player != ''", {"g": game}
    ).result_rows[0]
    return count


def test_answers_do_not_depend_on_the_number_of_ranges(ch_games, monkeypatch):
    s, gid, clickhouse = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    one = _answers(clickhouse, s, gid, *MONTH, 2)
    assert levels.player_ranges(clickhouse, gid, MONTH[1]) == [(None, None)]
    assert one["table"]["levels"] and one["players"]["total"]
    events = _history(clickhouse, gid)
    for count in (2, 5):
        _ranges(monkeypatch, clickhouse, events, count)
        ranges = levels.player_ranges(clickhouse, gid, MONTH[1])
        assert len(ranges) >= count
        assert ranges[0][0] is None and ranges[-1][1] is None
        assert all(a[1] == b[0] for a, b in zip(ranges, ranges[1:], strict=False))
        assert _answers(clickhouse, s, gid, *MONTH, 2) == one


@pytest.fixture(scope="module")
def big(tmp_path_factory, clickhouse_server):
    """A synthetic SDK-shaped game of BIG_EVENTS events, and a connection capped at CAP."""
    from synthetic_sdk import generate

    from avn_analytics.auth import Accounts
    from avn_analytics.ch.events import _EVENT_TYPES, EventRow, row_for
    from avn_analytics.models import Batch, GameCreate
    from avn_analytics.storage import Storage, received_event

    path = tmp_path_factory.mktemp("big_levels")
    with module_clickhouse(clickhouse_server, path) as clickhouse:
        storage = Storage(clickhouse._settings, clickhouse=clickhouse)
        storage.initialize()
        Accounts(storage, storage.settings).initialize()
        game = storage.register_game(
            GameCreate(name="Big", bundle_id="com.avn.biglevels", platform="android")
        )["id"]
        received = timestamp(ANCHOR)
        rows = [
            row_for(received_event(event, received, country, None), game)
            for country, batch in generate(BIG_EVENTS, days=60)
            for event in Batch.model_validate(batch).resolved
        ]
        clickhouse.writer.insert(
            "events",
            rows,
            column_names=EventRow._fields,
            column_type_names=_EVENT_TYPES,
            settings={"async_insert": 0, "max_partitions_per_insert_block": 240},
        )
        settings = clickhouse._settings
        with (
            ch.connect(replace(settings, query_memory=CAP), apply_migrations=False) as small,
            ch.connect(replace(settings, query_memory=LARGEST), apply_migrations=False) as large,
        ):
            yield SimpleNamespace(storage=storage, large=large, small=small, game=game)


def test_a_big_game_answers_in_ranges_of_bounded_size(big, monkeypatch):
    storage, game, small = big.storage, big.game, big.small
    ranges = levels.player_ranges(small, game, WINDOW[1])
    assert len(ranges) > 1
    # A range ends with the player who reaches the size: it can exceed it by that player's own
    # events (one player's history is never split).
    (most,) = small.read(
        "SELECT max(c) FROM (SELECT count() AS c FROM events WHERE game_id = {g:UUID}"
        " GROUP BY player)",
        {"g": game},
    ).result_rows[0]
    per = CAP // levels.ROW_BYTES
    for players in ranges:
        b = Binder()
        where = f"events.game_id = {b.game(game)}{sql.players_in(b, players)}"
        (events,) = small.read(f"SELECT count() FROM events WHERE {where}", b.values).result_rows[0]
        assert 0 < events < per + most
    in_ranges = _answers(small, storage, game, *WINDOW, 5)
    assert in_ranges["table"]["levels"] and in_ranges["players"]["total"] > 50

    # One read of the whole game gives the same answer.
    monkeypatch.setattr(levels, "ROW_BYTES", 1)
    assert levels.player_ranges(big.large, game, WINDOW[1]) == [(None, None)]
    assert _answers(big.large, storage, game, *WINDOW, 5) == in_ranges


def test_long_player_lists_are_sent_in_parts(big, monkeypatch):
    """A group's players and event IDs go to ClickHouse in parts: a bound value is a form field
    of at most 128 KiB, which a group of about 1,100 players with their exit event IDs exceeds.
    Smaller parts give the same answer."""
    from clickhouse_connect.driver.exceptions import DatabaseError

    storage, game, clickhouse = big.storage, big.game, big.large

    def started():
        return levels.level_players(
            clickhouse, storage, game, *WINDOW, None, 1, "started", limit=500
        )

    whole = started()
    assert whole["total"] > 1_150
    monkeypatch.setattr(levels, "FIELD_BYTES", 20_000)
    assert started() == whole
    monkeypatch.setattr(levels, "FIELD_BYTES", 10**9)
    with pytest.raises(DatabaseError, match="Field value too long"):
        started()


def test_labels_read_only_the_parameters_a_label_can_show(ch_games):
    """Labels get the dictionary's inputs and the parameters up to the third that is surely
    shown; later one-off values (revenue) no longer make each event its own group, and every
    label is still the one the whole event gives."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from avn_analytics import stories
    from avn_analytics.models import Batch, EventDefinition, GameCreate

    storage, clickhouse = ch_games.storage, ch_games.clickhouse
    game = storage.register_game(
        GameCreate(name="Labels", bundle_id="com.avn.labelcut", platform="android")
    )["id"]
    storage.set_definition(game, "promo", EventDefinition(labels="TYPE => Promo {TYPE}"))
    begin = datetime(2026, 10, 1, tzinfo=UTC)
    shop = {"PLACE": "menu", "LEVEL_NUMBER": 1, "COINS": 5, "REVENUE": 0.37, "NOTE": "x"}
    moments = [
        ("level_start", {"level": 1}),
        ("shop_view", shop),
        ("shop_view", {**shop, "REVENUE": 0.41}),
        ("shop_view", {**shop, "COINS": 6}),
        ("long_text", {"TEXT": "y" * 40, "A": "a", "LEVEL": 1, "B": 2, "C": 3}),
        ("long_text", {"TEXT": "y" * 40, "A": "a", "LEVEL": 1, "B": 2, "C": 4}),
        ("promo", {"A": "a", "B": "b", "LEVEL_NUMBER": 1, "X": "x", "TYPE": "gold"}),
        ("promo", {"A": "a", "B": "b", "LEVEL_NUMBER": 1, "X": "z", "TYPE": "iron"}),
        ("level_complete", {"level": 1}),
    ]
    events = [
        {
            "event_id": str(uuid4()),
            "device_id": "labeller",
            "session_id": "s1",
            "name": name,
            "params": params,
            "client_ts": timestamp(begin + timedelta(seconds=at)),
        }
        for at, (name, params) in enumerate(moments)
    ]
    batch = Batch.model_validate(
        {"context": {"app_version": "1.0", "build": "1", "platform": "android"}, "events": events}
    )
    storage.ingest(game, batch, "US")
    labeler = stories.Labeler(storage.get_dictionary(game))
    expected = {}
    for name, params in moments[1:-1]:
        label = labeler.label(name, params, "1.0")
        expected[label] = expected.get(label, 0) + 1
    assert len(expected) == 5  # the revenue and the fifth value change no label

    answer = levels.level_progress(
        clickhouse, storage, game, timestamp(begin), timestamp(begin + timedelta(days=1))
    )
    (level,) = answer["levels"]
    shown = {row["text"]: row["count"] for row in level["top_other"]}
    assert level["powerups"] == 0 and level["other_events"] == len(moments) - 2
    assert shown == dict(sorted(expected.items(), key=lambda item: -item[1])[:3])

    # The cut itself: two groups of shop views (the coins differ), not three (the revenue).
    from avn_analytics import journeys
    from avn_analytics.ch import levels as event_levels

    definitions = journeys._definitions(storage, game)
    verbs = event_levels.name_verbs(event_levels.event_names(clickhouse, game))
    b = Binder()
    query = sql.labels_sql(
        b,
        game,
        timestamp(begin),
        timestamp(begin + timedelta(days=1)),
        {},
        "all",
        event_levels.moment_sql(b, definitions, verbs),
        [1],
        definitions,
    )
    groups = [row[1] for row in clickhouse.read(query, b.values).result_rows]
    assert groups.count("shop_view") == 2 and groups.count("promo") == 2


def _counted(monkeypatch, module, name):
    """Count the calls to module.name, which still runs."""
    calls = []
    real = getattr(module, name)

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, spy)
    return calls


def _clear(*calls):
    for found in calls:
        found.clear()


def _without_labels(answer):
    rows = [
        {k: v for k, v in row.items() if k not in levels.LABEL_FIELDS} for row in answer["levels"]
    ]
    return {**answer, "levels": rows}


@pytest.mark.parametrize("count", [1, 3])
def test_labels_false_is_the_answer_without_the_label_fields_and_skips_their_read(
    ch_games, monkeypatch, count
):
    s, gid, clickhouse = ch_games.storage, ch_games.sdk, ch_games.clickhouse
    if count > 1:
        _ranges(monkeypatch, clickhouse, _history(clickhouse, gid), count)
    ranges = _counted(monkeypatch, levels, "player_ranges")
    label_reads = _counted(monkeypatch, sql, "labels_sql")
    reads = {
        "table": {},
        "first": {"scope": "first_session", "exclude_returners": True},
        "paged": {"limit": 3, "sort": "drop"},
        "later page": {"limit": 3, "offset": 3},
        "level": {"level": 2},
    }
    for name, options in reads.items():
        _clear(ranges, label_reads)
        full = levels.level_progress(clickhouse, s, gid, *MONTH, **options)
        assert len(ranges) == 1, name  # the counts and the labels share one run
        assert len(label_reads) == len(levels.player_ranges(clickhouse, gid, MONTH[1])) >= count
        _clear(ranges, label_reads)
        plain = levels.level_progress(clickhouse, s, gid, *MONTH, labels=False, **options)
        assert len(ranges) == 1 and not label_reads, name
        assert full["levels"], name
        assert all(not set(levels.LABEL_FIELDS) & set(row) for row in plain["levels"])
        assert plain == _without_labels(full), name
    # The game has labels to leave out.
    full = levels.level_progress(clickhouse, s, gid, *MONTH)
    assert any(row["top_powerups"] or row["top_other"] for row in full["levels"])
    for view in ("summary", "position"):
        _clear(ranges, label_reads)
        levels.level_progress(clickhouse, s, gid, *MONTH, view=view, level=2, labels=False)
        assert len(ranges) == 1 and not label_reads
