import hashlib
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import clickhouse_connect
import golden
import pytest
import stores
from ch_server import local_server
from stores import module_clickhouse

from avn_analytics import ch
from avn_analytics.config import Settings

_CONFIG = Path(__file__).resolve().parents[1] / "deploy" / "clickhouse"
_APP_PASSWORD = "temporary-test-writer"
_READ_PASSWORD = "temporary-test-reader"
_QUERY_MEMORY = 256 * 1024**2
_REAL_CONNECT = ch.connect


@pytest.fixture(autouse=True)
def _golden_node(request):
    golden.start(request.node.nodeid)


def pytest_sessionfinish(session):
    if golden.RECORD:
        golden.save()


@pytest.fixture(scope="session")
def clickhouse_server(tmp_path_factory):
    with local_server(tmp_path_factory.mktemp("clickhouse")) as server:
        yield server


@pytest.fixture
def clickhouse_settings(tmp_path, clickhouse_server):
    url, port = clickhouse_server
    settings = Settings(
        data_dir=tmp_path,
        clickhouse_url=url,
        clickhouse_password=_APP_PASSWORD,
        clickhouse_read_password=_READ_PASSWORD,
        clickhouse_database=f"test_{uuid4().hex}",
        query_seconds=10,
        query_memory=_QUERY_MEMORY // 2,
    )
    try:
        yield settings
    finally:
        with clickhouse_connect.get_client(
            host="127.0.0.1",
            port=port,
            dedicated_pool=True,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
        ) as writer:
            writer.command(f"DROP DATABASE IF EXISTS {settings.clickhouse_database} SYNC")


@pytest.fixture
def clickhouse(clickhouse_settings):
    with ch.connect(clickhouse_settings) as connection:
        yield connection


@pytest.fixture(autouse=True)
def test_clickhouse(clickhouse_server):
    """ClickHouse holds every event and record, so every app needs one. A test that builds its
    own Settings without AVN_CLICKHOUSE_URL gets a throwaway database on the test server, named
    after its data directory: an ingest app and an admin app on the same data directory share it,
    as they would share one server. The databases are dropped after the test."""
    url, port = clickhouse_server
    made = set()

    def target(settings):
        if settings.clickhouse_url:
            return settings
        name = hashlib.sha256(str(Path(settings.data_dir).resolve()).encode()).hexdigest()
        made.add(f"test_{name[:32]}")
        return replace(
            settings,
            clickhouse_url=url,
            clickhouse_password=_APP_PASSWORD,
            clickhouse_read_password=_READ_PASSWORD,
            clickhouse_database=f"test_{name[:32]}",
            query_seconds=60,
            query_memory=_QUERY_MEMORY // 2,
        )

    @contextmanager
    def connect(settings, *args, **kwargs):
        with _REAL_CONNECT(target(settings), *args, **kwargs) as connection:
            yield connection

    ch.connect = connect
    try:
        yield target
    finally:
        ch.connect = _REAL_CONNECT
        stores.close()
        if made:
            with clickhouse_connect.get_client(
                host="127.0.0.1",
                port=port,
                dedicated_pool=True,
                username="avn_app",
                password=_APP_PASSWORD,
            ) as writer:
                for name in made:
                    writer.command(f"DROP DATABASE IF EXISTS {name} SYNC")


@pytest.fixture(scope="module")
def ch_games(tmp_path_factory, clickhouse_server):
    """The two shared test games, isolated per module so app startup and added games cannot
    change another module's workspace/key state. Read-only for tests that use their events:
    "parity" (synthetic puzzle play with a mapped dictionary, an environment fix and legacy rows)
    and "sdk"
    (SDK-shaped play with install records, ads, purchases and level attempts). Their events and
    interpretation records are tests/golden/games.jsonl.gz, the data the answers in tests/golden
    were recorded on; the games are registered at the times they were then."""
    from types import SimpleNamespace

    path = tmp_path_factory.mktemp("ch_games")
    with module_clickhouse(clickhouse_server, path) as clickhouse:
        storage = stores.games_storage(clickhouse, path)
        yield SimpleNamespace(
            storage=storage, clickhouse=clickhouse, parity=stores.PARITY, sdk=stores.SDK
        )


@pytest.fixture
def record_settings(test_clickhouse):
    """App settings on the test's temporary ClickHouse database."""
    return test_clickhouse
