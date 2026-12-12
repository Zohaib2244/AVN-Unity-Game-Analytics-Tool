"""Isolated local ClickHouse for tests and synthetic question checks. Never uses real data."""

import os
import platform
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

_CONFIG = Path(__file__).resolve().parents[1] / "deploy" / "clickhouse"
_APP_PASSWORD = "temporary-test-writer"
_READ_PASSWORD = "temporary-test-reader"
_QUERY_MEMORY = 256 * 1024**2


@contextmanager
def local_server(root, *, query_memory=_QUERY_MEMORY):
    default_cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    binary = Path(
        os.environ.get("AVN_CLICKHOUSE_BIN")
        or default_cache / "avn-analytics" / "clickhouse-26.9.19.9" / "clickhouse"
    )
    if not binary.is_file():
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            raise RuntimeError("Set AVN_CLICKHOUSE_BIN to run ClickHouse on this platform")
        raise RuntimeError("ClickHouse binary is missing. Run scripts/setup.sh.")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    root.mkdir(parents=True, exist_ok=True)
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
    shutil.copytree(_CONFIG / "users.d", root / "users.d", dirs_exist_ok=True)
    # Tests ingest one small batch at a time: flush asynchronous inserts at once instead of
    # waiting the deployed 1.5 s for more batches to join them.
    # The pinned Intel macOS binary's JIT can fail to resolve ___bzero.
    compiler_settings = ""
    if (platform.system(), platform.machine()) == ("Darwin", "x86_64"):
        compiler_settings = """
            <compile_expressions>0</compile_expressions>
            <compile_aggregate_expressions>0</compile_aggregate_expressions>
            <compile_sort_description>0</compile_sort_description>
        """
    (root / "users.d" / "90-test.xml").write_text(
        f"""<clickhouse><profiles>
            <default>{compiler_settings}</default>
            <avn_app><async_insert_busy_timeout_max_ms>10</async_insert_busy_timeout_max_ms>
            </avn_app>
            <avn_read>{compiler_settings}</avn_read>
        </profiles></clickhouse>""",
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
                "AVN_QUERY_MEMORY": str(query_memory),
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
                raise RuntimeError(f"ClickHouse did not start:\n{log.read_text()[-8000:]}")
            yield url, port
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
