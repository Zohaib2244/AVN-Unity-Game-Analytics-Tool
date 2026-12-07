"""Exports from ClickHouse: stream native formats, retain the raw envelopes and ZIP contract.

JSONEachRow wraps the raw envelope in one string column; unwrap that transport column one row
at a time (including unknown envelope fields). Parquet is encoded by ClickHouse itself, using
the same bounded parameter schema as the SQLite export. No event list is held in Python.
"""

import gzip
import json
import tempfile
import zipfile
from pathlib import Path

from clickhouse_connect.driver.binding import quote_identifier
from fastapi import HTTPException

from .. import exports, usage
from .filters import Binder, Scope

CHUNK = 64 * 1024


def _json_rows(response):
    pending = b""
    while chunk := response.read(CHUNK):
        pending += chunk
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line in lines:
            yield json.loads(line)["raw"]
    if pending:
        yield json.loads(pending)["raw"]


def _parquet_sql(b, source, columns):
    fields = []
    for name, _ in exports.FIXED_COLUMNS:
        if name.endswith("_ts"):
            fields.append(f"events.{name.removesuffix('_ts')}_time AS {name}")
        else:
            fields.append(f"JSONExtract(events.raw, {b.text(name)}, 'Nullable(String)') AS {name}")
    for key, kind in columns.items():
        value = f"events.params[{b.text(key)}]"
        expression = (
            value if kind == "s" else f"to{'Float64' if kind == 'f' else 'Int64'}OrNull({value})"
        )
        fields.append(
            f"if(mapContains(events.params, {b.text(key)}), {expression}, NULL)"
            f" AS {quote_identifier('param_' + key)}"
        )
    fields.append("JSONExtractRaw(events.raw, 'params') AS params_json")
    return f"SELECT {', '.join(fields)} {source}"


def _records(storage, game_id):
    if storage.records:
        dictionary = storage.records.rows("dictionary", game_id=game_id)
        definitions = {row["name"]: json.loads(row["definition"]) for row in dictionary}
        drafts = {row["name"]: list(json.loads(row["drafts"])) for row in dictionary}
        fixes = storage.records.rows("environment_fixes", game_id=game_id)
    else:
        definitions = storage.get_dictionary(game_id)
        drafts = storage.get_drafts(game_id)
        with storage.connect(storage.game_path(game_id)) as connection:
            fixes = [dict(row) for row in connection.execute("SELECT * FROM environment_fixes")]
    fixes = [
        {
            key: row[key]
            for key in ("from_environment", "to_environment", "app_version", "build", "note")
        }
        for row in sorted(fixes, key=lambda row: row["id"])
    ]
    return definitions, drafts, fixes


def build_export(clickhouse, storage, game_id, period, selected_date, basis, end_date, filters):
    game = storage.get_game(game_id)
    start, end = exports.period_bounds(period, selected_date, end_date)
    if basis not in ("client_ts", "server_ts"):
        raise ValueError("Invalid timestamp basis")
    b = Binder()
    column = basis.removesuffix("_ts") + "_time"
    scope = Scope(b, game_id, start, end, filters, column=column)
    source = f"FROM {scope.from_sql} WHERE {scope.where} ORDER BY events.{column}, events.event_id"
    definitions, drafts, fixes = _records(storage, game_id)
    usage.mark("raw")
    with tempfile.NamedTemporaryFile(
        dir=storage.root / "exports", suffix=".zip", delete=False
    ) as temp:
        output = Path(temp.name)
    count, raw_bytes, truncated = 0, 0, False
    observed, name_counts, columns = {}, {}, {}
    try:
        with zipfile.ZipFile(
            output, "w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as archive:
            with archive.open("events.jsonl.gz", "w", force_zip64=True) as member:
                with (
                    gzip.GzipFile(fileobj=member, mode="wb", mtime=0) as compressed,
                    clickhouse.stream(
                        f"SELECT events.raw AS raw {source}",
                        b.values,
                        fmt="JSONEachRow",
                        final=True,
                    ) as response,
                ):
                    for raw in _json_rows(response):
                        encoded = (raw + "\n").encode("utf-8")
                        raw_bytes += len(encoded)
                        if raw_bytes > storage.settings.max_export_bytes:
                            raise HTTPException(413, "Export too large; select a shorter period")
                        compressed.write(encoded)
                        event = json.loads(raw)
                        name = event["name"]
                        name_counts[name] = name_counts.get(name, 0) + 1
                        if name not in observed and len(observed) >= 1000:
                            truncated = True
                        else:
                            params = observed.setdefault(name, {})
                            for key, value in event["params"].items():
                                if key not in params and len(params) >= 100:
                                    truncated = True
                                    continue
                                params.setdefault(key, set()).add(
                                    "string" if isinstance(value, str) else "number"
                                )
                        for key, value in event["params"].items():
                            kind = (
                                "s"
                                if isinstance(value, str)
                                else "f"
                                if isinstance(value, float)
                                else "i"
                            )
                            seen = columns.get(key)
                            if seen is None and len(columns) >= exports.MAX_PARAM_COLUMNS:
                                continue
                            columns[key] = (
                                kind
                                if seen in (None, kind)
                                else "s"
                                if "s" in (seen, kind)
                                else "f"
                            )
                        count += 1
            sql = _parquet_sql(b, source, columns)
            with (
                archive.open("events.parquet", "w", force_zip64=True) as member,
                clickhouse.stream(sql, b.values, fmt="Parquet", final=True) as response,
            ):
                while chunk := response.read(CHUNK):
                    member.write(chunk)
            exports.write_documents(
                archive,
                game,
                period,
                basis,
                start,
                end,
                filters,
                fixes,
                count,
                raw_bytes,
                truncated,
                list(columns),
                None,
                definitions,
                drafts,
                observed,
                name_counts,
            )
        return output
    except BaseException:
        output.unlink(missing_ok=True)
        raise
