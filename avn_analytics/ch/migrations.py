"""Apply numbered migrations: replay-safe DDL statements, separated by `;` at a line end."""

import re
from importlib.resources import files

from clickhouse_connect.driver.client import Client


def statements(sql: str) -> list[str]:
    """The statements of one migration file. A statement ends with `;` at the end of a line;
    lines holding only a `--` comment are dropped (DDL here never puts `;` inside a string)."""
    kept = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    parts = re.split(r";[ \t]*(?:\n|$)", kept)
    return [part.strip() for part in parts if part.strip()]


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
    for statement in statements(migrations[0].read_text(encoding="utf-8")):
        writer.command(statement)
    applied = dict(writer.query("SELECT version, name FROM schema_migrations FINAL").result_rows)
    for version, path in sorted(migrations.items()):
        if version in applied:
            if applied[version] != path.name:
                raise ValueError(f"ClickHouse migration {version:03d} was renamed: {path.name}")
            continue
        if version:
            # Every statement must be replay-safe (IF NOT EXISTS): a failure part-way through
            # leaves the earlier ones applied and the whole file runs again next start.
            for statement in statements(path.read_text(encoding="utf-8")):
                writer.command(statement)
        writer.insert(
            "schema_migrations",
            [(version, path.name)],
            column_names=["version", "name"],
            settings={"async_insert": 0},
        )
