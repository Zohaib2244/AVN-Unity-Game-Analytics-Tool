"""ClickHouse connections and shared query helpers."""

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import clickhouse_connect
from clickhouse_connect.driver.binding import quote_identifier
from clickhouse_connect.driver.client import Client
from clickhouse_connect.driver.exceptions import DatabaseError

from ..config import Settings
from ..level_tail import PlanCache
from .migrations import migrate

MAX_ROWS_TO_READ = 100_000_000
_STOP_REASONS = {
    158: "row_limit",  # TOO_MANY_ROWS
    159: "timeout",  # TIMEOUT_EXCEEDED
    241: "memory_limit",  # MEMORY_LIMIT_EXCEEDED
    394: "cancelled",  # QUERY_WAS_CANCELLED
}


class QueryStopped(RuntimeError):
    def __init__(self, query_id: UUID, reason: str):
        super().__init__(f"ClickHouse query {query_id} stopped ({reason})")
        self.query_id = query_id
        self.reason = reason


class ClickHouse:
    def __init__(self, settings: Settings, writer: Client, reader: Client):
        self.writer = writer
        self.reader = reader
        self._settings = settings
        self.level_plans = PlanCache(settings.level_plan_seconds)

    def read(
        self,
        sql: str,
        parameters=None,
        *,
        query_id: UUID | None = None,
        final=False,
        spill_sort=False,
    ):
        """Run a bounded read. Pass a unique ID from the caller when it needs to cancel."""
        query_id = query_id or uuid4()
        limits = self._read_limits(query_id, final)
        if spill_sort:
            # Several sorts may be live at once in a query with nested windows.
            limits["max_bytes_before_external_sort"] = max(1, self._settings.query_memory // 16)
        try:
            result = self.reader.query(sql, parameters=parameters, settings=limits)
            # Consume the bounded result while server exceptions can still be classified.
            _ = result.result_rows
            return result
        except DatabaseError as error:
            reason = _STOP_REASONS.get(error.code)
            if reason is None:
                raise
            raise QueryStopped(query_id, reason) from error

    def _read_limits(self, query_id, final):
        limits = {
            "max_execution_time": self._settings.query_seconds,
            "max_memory_usage": self._settings.query_memory,
            "max_rows_to_read": MAX_ROWS_TO_READ,
            # Switch growing hash joins to grace hash before other operators run out of room.
            # Several joins can share the same query memory cap.
            "max_bytes_before_external_join": max(1, self._settings.query_memory // 8),
            "query_id": str(query_id),
            "wait_end_of_query": 1,
        }
        if final:
            limits["final"] = 1
        return limits

    @contextmanager
    def stream(self, sql, parameters=None, *, fmt, query_id=None, final=False):
        """Native export bytes, bounded like reads, with the HTTP response always closed."""
        query_id = query_id or uuid4()
        try:
            with self.reader.raw_stream(
                sql,
                parameters=parameters,
                fmt=fmt,
                settings=self._read_limits(query_id, final),
            ) as response:
                yield response
        except DatabaseError as error:
            reason = _STOP_REASONS.get(error.code)
            if reason is None:
                raise
            raise QueryStopped(query_id, reason) from error

    def cancel(self, query_id: UUID):
        """Request cancellation on a separate connection using the writer's privileges."""
        self.writer.command(
            "KILL QUERY WHERE query_id = {query_id:String} AND user = {user:String} ASYNC",
            parameters={"query_id": str(query_id), "user": self._settings.clickhouse_read_user},
        )

    def write_versioned(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence],
        *,
        version: int,
        is_deleted: bool = False,
    ):
        """Insert a version or tombstone. The caller owns version ordering for each key."""
        self.writer.insert(
            table,
            [(*row, version, int(is_deleted)) for row in rows],
            column_names=[*columns, "version", "is_deleted"],
            settings={"async_insert": 0},
        )


@contextmanager
def connect(settings: Settings, *, apply_migrations: bool = True) -> Iterator[ClickHouse]:
    """Open both pooled clients and apply the schema unless explicitly skipped."""
    if not settings.clickhouse_url:
        raise ValueError("Set AVN_CLICKHOUSE_URL: ClickHouse holds every event and record")

    url = urlsplit(settings.clickhouse_url)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("AVN_CLICKHOUSE_URL must be an HTTP(S) origin")

    connection = {
        "host": url.hostname,
        "port": url.port,
        "secure": url.scheme == "https",
        # HTTP connections are pooled. Sessions serialize requests on the same client.
        "autogenerate_session_id": False,
        "dedicated_pool": True,
        "query_retries": 0,
        "send_receive_timeout": max(30, settings.query_seconds + 10),
    }
    if apply_migrations:
        with clickhouse_connect.get_client(
            **connection,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
        ) as bootstrap:
            bootstrap.command(
                f"CREATE DATABASE IF NOT EXISTS {quote_identifier(settings.clickhouse_database)}"
            )

    with ExitStack() as stack:
        writer = stack.enter_context(
            clickhouse_connect.get_client(
                **connection,
                database=settings.clickhouse_database,
                username=settings.clickhouse_user,
                password=settings.clickhouse_password,
            )
        )
        if apply_migrations:
            migrate(writer)
        reader = stack.enter_context(
            clickhouse_connect.get_client(
                **connection,
                database=settings.clickhouse_database,
                username=settings.clickhouse_read_user,
                password=settings.clickhouse_read_password,
            )
        )
        yield ClickHouse(settings, writer, reader)
