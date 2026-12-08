"""Map stored envelopes to ClickHouse and insert only new event IDs."""

import json
from collections.abc import Iterator, Sequence
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from threading import Lock
from typing import NamedTuple

from . import ClickHouse

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LAST_DATE = _EPOCH.date() + timedelta(days=65535)  # ClickHouse Date is a UInt16 day number
_FALLBACK_LOCK = Lock()
PARTITION_MONTH = (
    "toYYYYMM(least(greatest(event_date, toDate('2020-01-01')), toDate('2039-12-01')))"
)
ASYNC_INSERT = {"async_insert": 1, "wait_for_async_insert": 1}

# Native inserts can skip DESCRIBE TABLE when both names and types are given. Each call
# still uses its own insert context, whose serialization state is mutable.
_EVENT_TYPES = (
    "UUID",
    "String",
    "LowCardinality(String)",
    "DateTime64(6, 'UTC')",
    "DateTime64(6, 'UTC')",
    "Nullable(String)",
    "Nullable(String)",
    "String",
    "LowCardinality(String)",
    "LowCardinality(String)",
    "LowCardinality(String)",
    "LowCardinality(Nullable(String))",
    "LowCardinality(Nullable(String))",
    "LowCardinality(Nullable(String))",
    "LowCardinality(Nullable(String))",
    "Nullable(UInt32)",
    "Map(LowCardinality(String), String)",
    "String",
    "Nullable(String)",
)


class EventRow(NamedTuple):
    game_id: str
    event_id: str
    name: str
    client_time: int
    server_time: int
    user_id: str | None
    device_id: str | None
    session_id: str
    app_version: str
    build: str
    platform: str
    environment: str | None
    country: str | None
    delivery: str | None
    standard: str | None
    standard_version: int | None
    params: dict[str, str]
    raw: str
    client_ts_raw: str | None


def _iso_time(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def _micros(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _text(value):
    """Envelope text as sent. Rows stored before the API checked types may hold a number where
    text is expected now (`"app_version": 7`); it is kept as its JSON text."""
    if value is None or isinstance(value, str):
        return value
    return _json(value)


def client_stamp(event: dict, parsed: datetime | None) -> tuple[int, str | None]:
    if parsed is not None and 1900 <= parsed.year <= 2299:
        return _micros(parsed), None
    return _micros(datetime.fromisoformat(event["server_ts"])), event["client_ts"]


def row_for(event: dict, game_id: str, client_time: datetime | None = None) -> EventRow:
    """Map the complete stored envelope, including legacy fields retained only in raw."""
    client_time = client_time or _iso_time(event["client_ts"])
    client_us, original = client_stamp(event, client_time)
    return EventRow(
        game_id=game_id,
        event_id=event["event_id"],
        name=event["name"],
        client_time=client_us,
        server_time=_micros(datetime.fromisoformat(event["server_ts"])),
        user_id=_text(event.get("user_id")),
        device_id=_text(event.get("device_id")),
        session_id=_text(event.get("session_id")) or "",
        app_version=_text(event.get("app_version")) or "",
        build=_text(event.get("build")) or "",
        platform=_text(event.get("platform")) or "",
        environment=_text(event.get("environment")),
        country=_text(event.get("country")),
        delivery=_text(event.get("delivery")),
        standard=_text(event.get("standard")),
        standard_version=event.get("standard_version"),
        params={
            key: value if isinstance(value, str) else _json(value)
            for key, value in (event.get("params") or {}).items()
        },
        raw=_json(event),
        client_ts_raw=original,
    )


def client_times(clickhouse: ClickHouse, events: Sequence[dict]) -> dict[str, datetime | None]:
    times = {event["client_ts"]: _iso_time(event["client_ts"]) for event in events}
    irregular = [value for value, moment in times.items() if moment is None]
    for part in _slices(irregular):
        # Normal ingest is already normalized to ISO. For legacy text use ClickHouse's parser.
        parsed = clickhouse.read(
            """SELECT value,
                      toUnixTimestamp64Micro(parseDateTime64BestEffortOrNull(value, 6, 'UTC'))
               FROM (SELECT arrayJoin({times:Array(String)}) AS value)""",
            {"times": list(part)},
        ).result_rows
        times.update(
            (value, _EPOCH + timedelta(microseconds=micros) if micros is not None else None)
            for value, micros in parsed
        )
    return times


def client_datetime(client_time: int) -> datetime:
    return _EPOCH + timedelta(microseconds=client_time)


def client_day(client_time: int) -> date:
    return client_datetime(client_time).date()


# Query parameters travel as HTTP form fields, which ClickHouse caps (http_max_field_value_size,
# 128 KiB by default). Lists of IDs or times are sent in slices that stay well below it.
PARAMETER_SLICE = 1_000


def _slices(values: Sequence) -> Iterator[Sequence]:
    for start in range(0, len(values), PARAMETER_SLICE):
        yield values[start : start + PARAMETER_SLICE]


def _new_rows(clickhouse: ClickHouse, game_id: str, rows: Sequence[EventRow]) -> list[EventRow]:
    regular, exceptional, days = [], [], set()
    for row in rows:
        day = client_day(row.client_time)
        if row.client_ts_raw is None and _EPOCH.date() <= day <= _LAST_DATE:
            regular.append(row.event_id)
            days.add(day)
        else:
            # The Date column cannot represent every DateTime64 day. A fallback to receipt time
            # can also put a retry on another day. Look up these rare IDs across the game.
            exceptional.append(row.event_id)

    sql = """SELECT DISTINCT event_id FROM events
             WHERE game_id = {game:UUID} AND event_id IN {ids:Array(String)}"""
    known = set()
    # Match the partition expression explicitly, then use event_date in the sorting key and
    # event_id in the bloom filter. Fallback and unrepresentable dates still search all months.
    months = sorted({min(max(day.year * 100 + day.month, 202001), 203912) for day in days})
    for ids in _slices(regular):
        known.update(
            event_id
            for (event_id,) in clickhouse.read(
                sql + f" AND {PARTITION_MONTH} IN {{months:Array(UInt32)}}"
                " AND event_date IN {days:Array(Date)}",
                {"game": game_id, "ids": list(ids), "days": sorted(days), "months": months},
            ).result_rows
        )
    for ids in _slices(exceptional):
        known.update(
            event_id
            for (event_id,) in clickhouse.read(sql, {"game": game_id, "ids": list(ids)}).result_rows
        )
    return [row for row in rows if row.event_id not in known]


def insert_events(
    clickhouse: ClickHouse, game_id: str, events: Sequence[dict], *, asynchronous: bool
) -> set[str]:
    """Return the IDs recorded as new by this insert. Exact readers use FINAL."""
    unique = {}
    for event in events:
        unique.setdefault(event["event_id"], event)
    if not unique:
        return set()

    times = client_times(clickhouse, list(unique.values()))
    rows = [row_for(event, game_id, times[event["client_ts"]]) for event in unique.values()]
    # A receipt-time fallback changes the sorting key between retries. The ingest process
    # serializes that exceptional case, while normal batches can share async insert flushes.
    guard = _FALLBACK_LOCK if any(row.client_ts_raw is not None for row in rows) else nullcontext()
    with guard:
        new = _new_rows(clickhouse, game_id, rows)
        if new:
            clickhouse.writer.insert(
                "events",
                new,
                column_names=EventRow._fields,
                column_type_names=_EVENT_TYPES,
                settings={
                    **(ASYNC_INSERT if asynchronous else {"async_insert": 0}),
                    # A flush can touch up to 240 clamped months across all games.
                    "max_partitions_per_insert_block": 240,
                },
            )
    return {row.event_id for row in new}
