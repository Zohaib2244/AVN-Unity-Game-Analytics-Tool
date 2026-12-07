"""Shared test setup: a Storage on ClickHouse, the two shared test games, and the windows and
filters the read tests ask about.

`make_storage(path)` is a Storage without the web app, on the test's own throwaway ClickHouse
database (tests/conftest.py `test_clickhouse`); it is closed when the test ends.

`games_storage` registers the shared games ("parity" and "sdk", tests/conftest.py `ch_games`) at
the times the frozen answers in tests/golden were recorded with and loads their events and
interpretation records from tests/golden/games.jsonl.gz. Its ingest, refusals and registrations
are deterministic (tests/fixed_clock.py), so a test may add a small game of its own to it.
"""

import gzip
import json
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import clickhouse_connect
import fixed_clock
from synthetic import ANCHOR

from avn_analytics import ch
from avn_analytics.ch.events import EventRow, row_for
from avn_analytics.config import Settings
from avn_analytics.models import GameCreate, timestamp

GAMES_DUMP = Path(__file__).resolve().parent / "golden" / "games.jsonl.gz"
PARITY = fixed_clock.game_id("com.avn.parity7")
SDK = fixed_clock.game_id("com.avn.chsdk")
# When the shared games were registered and the SDK game's level mappings were filled in.
PARITY_CREATED = ANCHOR
SDK_CREATED = fixed_clock.RECEIVED + timedelta(microseconds=15)
SDK_MAPPED = fixed_clock.RECEIVED + timedelta(microseconds=1)

COLUMNS = EventRow._fields
_open = ExitStack()


def make_storage(path, **options):
    """A Storage on an empty data directory and its own ClickHouse database, ready to use without
    the web app (closed at the end of the test)."""
    from avn_analytics.auth import Accounts
    from avn_analytics.storage import Storage

    settings = Settings(data_dir=path, admin_token="x" * 40, **options)
    storage = Storage(settings, clickhouse=_open.enter_context(ch.connect(settings)))
    storage.initialize()
    Accounts(storage, settings).initialize()
    return storage


def close():
    """Close what make_storage opened (tests/conftest.py, after each test)."""
    _open.close()


@contextmanager
def module_clickhouse(server, tmp_path):
    """A ClickHouse connection with its own database, for a whole test module or session."""
    from conftest import _APP_PASSWORD, _QUERY_MEMORY, _READ_PASSWORD

    url, port = server
    settings = Settings(
        data_dir=tmp_path,
        admin_token="x" * 40,
        clickhouse_url=url,
        clickhouse_password=_APP_PASSWORD,
        clickhouse_read_password=_READ_PASSWORD,
        clickhouse_database=f"test_{uuid4().hex}",
        query_seconds=60,
        query_memory=_QUERY_MEMORY // 2,
    )
    try:
        with ch.connect(settings) as connection:
            yield connection
    finally:
        with clickhouse_connect.get_client(
            host="127.0.0.1",
            port=port,
            dedicated_pool=True,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
        ) as writer:
            writer.command(f"DROP DATABASE IF EXISTS {settings.clickhouse_database} SYNC")


def games_storage(clickhouse, path):
    """A Storage on `clickhouse` holding the two shared games (see the module notes)."""
    from avn_analytics.auth import Accounts
    from avn_analytics.ch import game_records
    from avn_analytics.storage import Storage

    storage = Storage(clickhouse._settings, clickhouse=clickhouse)
    storage.initialize()
    Accounts(storage, storage.settings).initialize()
    clock = fixed_clock.fix(storage, [game_records])
    clock.now = PARITY_CREATED
    storage.register_game(
        GameCreate(name="Parity", bundle_id="com.avn.parity7", platform="android")
    )
    clock.now = SDK_CREATED
    storage.register_game(GameCreate(name="SDK", bundle_id="com.avn.chsdk", platform="android"))
    load_dump(clickhouse)
    storage.records.write(
        "standard_setup",
        [{"game_id": SDK, "step": "level_mappings", "done_at": timestamp(SDK_MAPPED)}],
    )
    return storage


def load_dump(clickhouse, dump=GAMES_DUMP):
    """Insert the rows of a games dump (one JSON object per line: table and row)."""
    tables = {}
    with gzip.open(dump, "rt", encoding="utf-8") as lines:
        for line in lines:
            item = json.loads(line)
            tables.setdefault(item["table"], []).append(json.dumps(item["row"]))
    for table, rows in tables.items():
        clickhouse.writer.raw_insert(
            table,
            insert_block="\n".join(rows).encode(),
            fmt="JSONEachRow",
            settings={"async_insert": 0, "date_time_input_format": "best_effort"},
        )


def event_row(event, game_id):
    """An envelope as an `events` row: exactly the ingest app's mapping (ch.events.row_for)."""
    return row_for(event, game_id)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def micros(moment):
    return (moment - _EPOCH) // timedelta(microseconds=1)


def stamp(moment):
    return timestamp(moment)


HIDE_TEST = {"exclude_environments": ["editor", "development", "test", "debug"]}
FILTERS = {
    "none": {},
    "hide_test": HIDE_TEST,
    "production": {"environments": ["production"]},
    "version": {"app_versions": ["1.1", "1.7"], **HIDE_TEST},
    "country": {"countries": ["US", "unknown"], "platforms": ["android"]},
    "builds": {"builds": ["101", "107"], "exclude_environments": ["editor"]},
}
PLAYER_RULES = [
    {
        "conditions": [{"event": "level_complete", "does": "did", "min_times": 2}],
        "metrics": [{"event": "level_start", "agg": "count"}],
    },
    {
        "conditions": [{"event": "ad_show", "does": "didnt"}],
        "metrics": [
            {"event": "level_start", "agg": "max", "of": "level"},
            {"event": "session_start", "agg": "first"},
        ],
    },
]


def ranges(days=40):
    """(name, start, end) windows: everything, a month, a week, and an odd window whose edges
    fall inside a busy day."""
    end = ANCHOR
    return [
        ("all", stamp(end - timedelta(days=days + 1)), stamp(end)),
        ("month", stamp(end - timedelta(days=30)), stamp(end)),
        ("week", stamp(end - timedelta(days=14)), stamp(end - timedelta(days=7))),
        (
            "odd",
            stamp(end - timedelta(days=9, hours=5, minutes=17)),
            stamp(end - timedelta(days=2, hours=3, minutes=1)),
        ),
    ]
