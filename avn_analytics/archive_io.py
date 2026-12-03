"""Subprocess entry point for network archive operations. It never opens SQLite."""

import fcntl
import json
import sys
import tempfile
from itertools import islice
from pathlib import Path

from . import archive_format as archive

MARKER = ".avn-archive"


def require_mount(directory):
    if not directory.is_dir():
        raise archive.ArchiveMissing("Archive directory is missing or inaccessible")
    if not (directory / MARKER).is_file():
        raise archive.ArchiveMissing("Archive marker .avn-archive is missing")


def _signature(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _remove_stale_temporaries(game):
    """A prepare killed at its deadline leaves its unpublished temporary part behind.

    Only prepare writes these, and the caller holds the game's archive lock, so none is in use.
    """
    for stale in game.glob("*/.part-*.tmp"):
        stale.unlink(missing_ok=True)


def prepare(directory, game_id, part, records, limit, proof=None):
    game = directory / game_id
    with tempfile.TemporaryFile(dir=directory):
        pass
    game.mkdir(exist_ok=True)
    path = archive.part_path(game, part["month"], part["checksum"])
    begin = part["deleted"]
    with (game / ".retention.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_mount(directory)
        _remove_stale_temporaries(game)
        if not path.exists():
            if records is None:
                print(json.dumps({"needs_records": True}))
                return
            archive.sync_directory(directory)
            archive.publish(path, records, part["checksum"])
        signature = _signature(path)
        if proof and signature == proof["signature"] and begin + limit < part["row_count"]:
            require_mount(directory)
            print(json.dumps({"unchanged": True}))
            return
        with tempfile.TemporaryFile(dir=path.parent):
            pass
        # A prior process may have been interrupted just after rename.
        archive.sync_directory(path.parent)
        archive.sync_directory(game)
        verified = archive.verify(path, part["row_count"], part["checksum"])
        if signature != _signature(path):
            raise archive.ArchiveDamaged("Archive file changed during verification")
        require_mount(directory)
        print(
            json.dumps(
                {
                    "records": verified[begin : begin + limit],
                    "proof": {
                        "signature": signature,
                        "hashes": [archive.digest([(key, value)]) for key, value in verified],
                    },
                }
            )
        )


def read(directory, game_id, parts, start, end, basis, player):
    for part in parts:
        path = archive.part_path(directory / game_id, part["month"], part["checksum"])
        try:
            _read_rows(path, part, start, end, basis, player)
        except (ValueError, archive.ArchiveDamaged) as error:
            raise archive.ArchiveDamaged(
                f"Archive part {part['checksum'][:12]} is damaged"
            ) from error
    require_mount(directory)


def _read_rows(path, part, start, end, basis, player):
    for row in islice(archive.read_part(path, part["row_count"]), part["deleted"]):
        event = json.loads(row["event_json"])
        moment = event[basis]
        if (start is not None and moment < start) or (end is not None and moment >= end):
            continue
        key = event.get("user_id")
        if key is None:
            key = event.get("device_id")
        if player is None or key == player:
            print(
                json.dumps(
                    [
                        row["fact_id"],
                        event["event_id"],
                        event["name"],
                        event["client_ts"],
                        event["server_ts"],
                        row["event_json"],
                    ]
                )
            )


def replay(directory, game_id, part, limit):
    path = archive.part_path(directory / game_id, part["month"], part["checksum"])
    records = archive.verify(path, part["row_count"], part["checksum"])
    for fact_id, payload in records[part["loaded"] : min(part["loaded"] + limit, part["deleted"])]:
        event = json.loads(payload)
        print(
            json.dumps(
                [
                    fact_id,
                    event["event_id"],
                    event["name"],
                    event["client_ts"],
                    event["server_ts"],
                    payload,
                ]
            )
        )


def main():
    options = json.load(sys.stdin)
    directory = Path(options.pop("directory"))
    action = options.pop("action")
    damaged = False
    try:
        require_mount(directory)
        if action == "prepare":
            prepare(directory, **options)
        elif action == "read":
            read(directory, **options)
        elif action == "replay":
            replay(directory, **options)
        elif action == "probe_write":
            with tempfile.TemporaryFile(dir=directory):
                pass
        return 0
    except archive.ArchiveError as error:
        reason = str(error)
        missing = isinstance(error, archive.ArchiveMissing)
        damaged = isinstance(error, archive.ArchiveDamaged)
    except (OSError, ValueError, KeyError):
        reason = (
            "Archive directory or file is unavailable for writing"
            if action in ("prepare", "probe_write")
            else "Archive directory or file is inaccessible"
        )
        missing = action != "prepare"
    print(
        json.dumps(
            {
                "reason": reason,
                "missing": missing,
                "damaged": damaged,
            }
        ),
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
