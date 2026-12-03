"""On-disk event archive format. Lightweight until Parquet is actually opened."""

import hashlib
import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path


def schema():
    import pyarrow as pa

    return pa.schema([("fact_id", pa.int64()), ("event_json", pa.string())])


class ArchiveError(RuntimeError):
    pass


class ArchiveMissing(ArchiveError):
    pass


def encode(event):
    return json.dumps(event, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def digest(records):
    sha = hashlib.sha256()
    for fact_id, event_json in records:
        sha.update(f"{fact_id}\t{event_json}\n".encode())
    return sha.hexdigest()


class ArchiveDamaged(ArchiveError):
    pass


class ArchiveTimeout(ArchiveError):
    pass


def part_path(directory, month, checksum):
    return directory / month / f"part-{checksum}.parquet"


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_part(path, count):
    import pyarrow.parquet as pq

    with pq.ParquetFile(path, page_checksum_verification=True) as part:
        if part.metadata.num_rows != count or not part.schema_arrow.equals(schema()):
            raise ArchiveDamaged("Archive part has unexpected rows or columns")
        for batch in part.iter_batches(batch_size=128):
            yield from batch.to_pylist()


def verify(path, count, expected):
    try:
        records = [(row["fact_id"], row["event_json"]) for row in read_part(path, count)]
    except (ValueError, ArchiveDamaged) as error:
        raise ArchiveDamaged("Archive checksum verification failed") from error
    if len(records) != count or digest(records) != expected:
        raise ArchiveDamaged("Archive checksum verification failed")
    return records


def publish(path, records, checksum):
    """Write and verify before publishing. The caller holds the game's archive lock."""
    from .parquet_io import parquet_writer, write_parquet_batch

    if path.exists():
        verify(path, len(records), checksum)
        sync_directory(path.parent)
        sync_directory(path.parent.parent)
        return
    path.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".part-", suffix=".tmp", delete=False
    ) as temp:
        pending = Path(temp.name)
    try:
        fields = schema()
        with parquet_writer(pending, fields) as writer:
            fact_ids, event_json = zip(*records, strict=True)
            write_parquet_batch(writer, fields, {"fact_id": fact_ids, "event_json": event_json})
        with pending.open("rb") as written:
            os.fsync(written.fileno())
            if hasattr(os, "posix_fadvise"):
                with suppress(OSError):
                    os.posix_fadvise(written.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        verify(pending, len(records), checksum)
        os.rename(pending, path)
        sync_directory(path.parent)
        sync_directory(path.parent.parent)
    finally:
        pending.unlink(missing_ok=True)
