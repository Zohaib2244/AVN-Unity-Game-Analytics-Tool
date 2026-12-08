"""Rebuild the v0.2.0 events table with monthly partitions while app services are stopped."""

import argparse
import sys
from dataclasses import replace
from importlib.resources import files

from clickhouse_connect.driver.exceptions import Error as ClickHouseError

from ..config import Settings
from . import connect
from .events import PARTITION_MONTH, EventRow
from .migrations import statements

_BACKUP = "events_before_month_partition"
_STAGING_COMMENT = "AVN v0.2.1 repartition staging"
_LIMITS = {
    "async_insert": 0,
    "max_threads": 2,
    "max_insert_threads": 1,
    "max_memory_usage": 1024**3,
    "max_block_size": 8192,
    "min_insert_block_size_rows": 65_536,
    "min_insert_block_size_bytes": 16 * 1024**2,
    "wait_end_of_query": 1,
}


class RepartitionError(RuntimeError):
    pass


def _key(text):
    return "".join(text.split())


def _tables(writer):
    return {
        name: (engine, _key(partition_key), comment)
        for name, engine, partition_key, comment in writer.query(
            """SELECT name, engine, partition_key, comment FROM system.tables
               WHERE database = currentDatabase() AND name IN ('events', {backup:String})""",
            parameters={"backup": _BACKUP},
        ).result_rows
    }


def _counts(writer, table):
    return dict(
        writer.query(
            f"SELECT game_id, count() FROM {table} FINAL GROUP BY game_id",
            settings=_LIMITS,
        ).result_rows
    )


def repartition(writer, *, progress=print):
    """Copy one old game-month at a time. Keep the old table under its backup name."""
    engine = writer.query(
        "SELECT engine FROM system.databases WHERE name = currentDatabase()"
    ).first_row[0]
    if engine != "Atomic":
        raise RepartitionError("The ClickHouse database must use Atomic for EXCHANGE TABLES.")
    tables = _tables(writer)
    source = tables.get("events")
    backup = tables.get(_BACKUP)
    monthly = _key(PARTITION_MONTH)
    legacy_keys = {f"game_id,{monthly}", f"tuple(game_id,{monthly})", f"(game_id,{monthly})"}
    if source and source[:2] == ("ReplacingMergeTree", monthly):
        progress("events already uses monthly partitions.")
        if backup and backup[0] == "ReplacingMergeTree" and backup[1] in legacy_keys:
            _report_backup(progress)
        return
    if not source or source[0] != "ReplacingMergeTree" or source[1] not in legacy_keys:
        raise RepartitionError("events does not have the expected v0.2.0 layout.")
    if backup:
        if backup != ("ReplacingMergeTree", monthly, _STAGING_COMMENT):
            raise RepartitionError(f"Unexpected table {_BACKUP}. Leave it in place and inspect it.")
        # A failed INSERT SELECT may have committed only part of its input. Start over from
        # the intact source so reruns cannot accumulate copies of any game or month.
        writer.command(f"TRUNCATE TABLE {_BACKUP} SYNC")
    else:
        schema = files(__package__).joinpath("schema/010_events.sql").read_text(encoding="utf-8")
        (ddl,) = statements(schema)
        ddl = ddl.replace("CREATE TABLE IF NOT EXISTS events", f"CREATE TABLE {_BACKUP}", 1)
        writer.command(f"{ddl}\nCOMMENT '{_STAGING_COMMENT}'")

    partitions = writer.query(
        """SELECT DISTINCT partition_id FROM system.parts
           WHERE database = currentDatabase() AND table = 'events' AND active
           ORDER BY partition_id"""
    ).result_rows
    columns = ", ".join(EventRow._fields)
    for index, (partition,) in enumerate(partitions, start=1):
        writer.command(
            f"""INSERT INTO {_BACKUP} ({columns}) SELECT {columns} FROM events FINAL
                WHERE _partition_id = {{partition:String}}""",
            parameters={"partition": partition},
            settings=_LIMITS,
        )
        progress(f"Copied old partition {index}/{len(partitions)}.")

    source_counts = _counts(writer, "events")
    copied_counts = _counts(writer, _BACKUP)
    if copied_counts != source_counts:
        raise RepartitionError("Per-game row counts differ. The original events table is intact.")
    progress(f"Verified {sum(source_counts.values()):,} events across {len(source_counts)} games.")
    writer.command(f"EXCHANGE TABLES events AND {_BACKUP}")
    _report_backup(progress)


def _report_backup(progress):
    progress(f"The original table is retained as {_BACKUP}.")
    progress(f"After checking the upgraded app and any detached parts, DROP TABLE {_BACKUP}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--writers-stopped",
        action="store_true",
        required=True,
        help="confirm ingest, admin, worker and any other database writers are stopped",
    )
    parser.parse_args(argv)
    settings = Settings.from_env()
    if not settings.clickhouse_url:
        parser.error("Set AVN_CLICKHOUSE_URL")
    # A partition copy can run longer than a dashboard query on a small host. The app's
    # query limit still applies to the reader account, which this command does not use.
    settings = replace(settings, query_seconds=max(settings.query_seconds, 1800))
    try:
        with connect(settings, apply_migrations=False) as clickhouse:
            repartition(clickhouse.writer)
    except RepartitionError as error:
        print(error, file=sys.stderr)
        return 1
    except ClickHouseError as error:
        print(
            f"ClickHouse repartition failed (code {error.code}). See the server log.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
