"""Apply one replay-safe DDL statement per numbered migration."""

import re
from importlib.resources import files

from clickhouse_connect.driver.client import Client


def migrate(writer: Client):
    schema = files(__package__).joinpath("schema")
    migrations = {}
    for path in schema.iterdir():
        if not path.name.endswith(".sql"):
            continue
        match = re.fullmatch(r"(\d{3})_.+\.sql", path.name)
        if not match or int(match[1]) in migrations:
            raise ValueError(f"Invalid or duplicate ClickHouse migration: {path.name}")
        migrations[int(match[1])] = path

    # Bootstrap must precede the ledger read. Subsequent DDL is recorded only on success.
    # DDL must be replay-safe in case startup is interrupted or two services start together.
    writer.command(migrations[0].read_text(encoding="utf-8"))
    applied = dict(writer.query("SELECT version, name FROM schema_migrations FINAL").result_rows)
    for version, path in sorted(migrations.items()):
        if version in applied:
            if applied[version] != path.name:
                raise ValueError(f"ClickHouse migration {version:03d} was renamed: {path.name}")
            continue
        if version:
            writer.command(path.read_text(encoding="utf-8"))
        writer.insert(
            "schema_migrations",
            [(version, path.name)],
            column_names=["version", "name"],
            settings={"async_insert": 0},
        )
