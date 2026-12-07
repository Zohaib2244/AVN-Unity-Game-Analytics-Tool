import os
import platform
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4

import clickhouse_connect
import golden
import pytest

from avn_analytics import ch
from avn_analytics.config import Settings

_CONFIG = Path(__file__).resolve().parents[1] / "deploy" / "clickhouse"
_APP_PASSWORD = "temporary-test-writer"
_READ_PASSWORD = "temporary-test-reader"
_QUERY_MEMORY = 256 * 1024**2


@pytest.fixture(autouse=True)
def _golden_node(request):
    golden.start(request.node.nodeid)


def pytest_sessionfinish(session):
    if golden.RECORD:
        golden.save()


@pytest.fixture(scope="session")
def clickhouse_server(tmp_path_factory):
    default_cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    binary = Path(
        os.environ.get("AVN_CLICKHOUSE_BIN")
        or default_cache / "avn-analytics" / "clickhouse-26.9.19.9" / "clickhouse"
    )
    if not binary.is_file():
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            pytest.skip("Set AVN_CLICKHOUSE_BIN to run ClickHouse tests on this platform")
        pytest.fail("ClickHouse test binary is missing. Run scripts/setup.sh.")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root = tmp_path_factory.mktemp("clickhouse")
    config = root / "config.xml"
    config.write_text(
        f"""<clickhouse>
            <logger><level>warning</level><console>true</console></logger>
            <listen_host>127.0.0.1</listen_host>
            <http_port>{port}</http_port>
            <path>{root}/data/</path>
            <tmp_path>{root}/data/tmp/</tmp_path>
            <user_files_path>{root}/data/user_files/</user_files_path>
            <users_config>users.xml</users_config>
            <access_control_improvements>
                <settings_constraints_replace_previous>true</settings_constraints_replace_previous>
            </access_control_improvements>
            <max_thread_pool_size>1000</max_thread_pool_size>
            <background_schedule_pool_size>8</background_schedule_pool_size>
            <background_buffer_flush_schedule_pool_size>2</background_buffer_flush_schedule_pool_size>
            <background_message_broker_schedule_pool_size>2</background_message_broker_schedule_pool_size>
            <background_distributed_schedule_pool_size>2</background_distributed_schedule_pool_size>
        </clickhouse>""",
        encoding="utf-8",
    )
    (root / "users.xml").write_text(
        """<clickhouse>
            <profiles><default><max_threads>2</max_threads></default></profiles>
            <users><default><password/></default></users>
            <quotas><default/></quotas>
        </clickhouse>""",
        encoding="utf-8",
    )
    shutil.copytree(_CONFIG / "users.d", root / "users.d")
    # Tests ingest one small batch at a time: flush asynchronous inserts at once instead of
    # waiting the deployed 1.5 s for more batches to join them.
    (root / "users.d" / "90-test.xml").write_text(
        """<clickhouse><profiles><avn_app>
            <async_insert_busy_timeout_max_ms>10</async_insert_busy_timeout_max_ms>
        </avn_app></profiles></clickhouse>""",
        encoding="utf-8",
    )

    url = f"http://127.0.0.1:{port}"
    log = root / "server.log"
    with log.open("w") as output:
        server = subprocess.Popen(
            [binary.resolve(), "server", "--config-file", config],
            cwd=root,
            stdout=output,
            stderr=subprocess.STDOUT,
            env={
                **os.environ,
                "CLICKHOUSE_WATCHDOG_ENABLE": "0",
                "AVN_CLICKHOUSE_PASSWORD": _APP_PASSWORD,
                "AVN_CLICKHOUSE_READ_PASSWORD": _READ_PASSWORD,
                "AVN_QUERY_SECONDS": "120",
                "AVN_QUERY_MEMORY": str(_QUERY_MEMORY),
            },
        )
        try:
            deadline = time.monotonic() + 30
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    with urlopen(f"{url}/ping", timeout=0.5) as response:
                        if response.read().strip() == b"Ok.":
                            break
                except (URLError, TimeoutError):
                    time.sleep(0.05)
            else:
                pytest.fail(f"ClickHouse did not start:\n{log.read_text()[-8000:]}")
            yield url, port
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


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


@pytest.fixture(scope="session")
def ch_games(tmp_path_factory, clickhouse_server):
    """Two SQLite test games and the same games in one ClickHouse database, for the read-layer
    parity tests (tests/test_ch_*.py): "parity" is tests/parity.py's edge-case game (synthetic
    puzzle play, a mapped dictionary, an environment fix, legacy rows), "sdk" the SDK-shaped
    game with install records, ads, purchases and level attempts (tests/player_data.py).
    Read-only for the tests that use it."""
    from types import SimpleNamespace

    import fixed_clock
    from ch_load import load_game, module_clickhouse
    from parity import build_fixture, make_storage
    from player_data import ingest_game

    from avn_analytics import storage as storage_module
    from avn_analytics.ch import game_records
    from avn_analytics.models import GameCreate

    path = tmp_path_factory.mktemp("ch_games")
    storage = make_storage(path, read_cache_seconds=0)
    clock = fixed_clock.fix(storage, [storage_module, game_records])
    with fixed_clock.frozen(clock):
        parity = build_fixture(storage)
    sdk = storage.register_game(
        GameCreate(name="SDK", bundle_id="com.avn.chsdk", platform="android")
    )["id"]
    ingest_game(storage, sdk, events=2500, seed=5, days=20)
    with module_clickhouse(clickhouse_server, path) as clickhouse:
        for game_id in (parity, sdk):
            load_game(clickhouse, storage, game_id)
        yield SimpleNamespace(storage=storage, clickhouse=clickhouse, parity=parity, sdk=sdk)


@pytest.fixture(params=("sqlite", "clickhouse"))
def record_settings(request):
    return records_settings_for(request, request.param)


def records_settings_for(request, mode):
    from dataclasses import replace

    if mode == "sqlite":
        return lambda settings: settings
    target = request.getfixturevalue("clickhouse_settings")
    return lambda settings: replace(
        settings,
        records_store="clickhouse",
        clickhouse_url=target.clickhouse_url,
        clickhouse_user=target.clickhouse_user,
        clickhouse_password=target.clickhouse_password,
        clickhouse_read_user=target.clickhouse_read_user,
        clickhouse_read_password=target.clickhouse_read_password,
        clickhouse_database=target.clickhouse_database,
        query_seconds=target.query_seconds,
        query_memory=target.query_memory,
    )
