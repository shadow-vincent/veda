"""Create and verify consistent, read-only Veda snapshots."""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from veda_vault import DATABASE_NAME, backup_database

STAMP = re.compile(r"veda-(\d{8}T\d{12}Z)\.sqlite3")
FORMAT = "%Y%m%dT%H%M%S%fZ"


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_backup(path):
    checksum = path.with_suffix(path.suffix + ".sha256")
    expected = checksum.read_text().split()[0]
    if fingerprint(path) != expected:
        raise ValueError("备份 SHA-256 校验失败")
    with tempfile.TemporaryDirectory(prefix="veda-restore-") as folder:
        backup_database(path, Path(folder) / DATABASE_NAME)
    return expected


def create_backup(source, folder, *, keep_days=14, verify=False):
    if keep_days < 1:
        raise ValueError("keep-days 必须大于 0")
    source, folder = source.resolve(), folder.resolve()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    destination = folder / f"veda-{now.strftime(FORMAT)}.sqlite3"
    checksum = destination.with_suffix(".sqlite3.sha256")
    backup_database(source, destination)
    try:
        digest = fingerprint(destination)
        fd = os.open(checksum, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(f"{digest}  {destination.name}\n")
        destination.chmod(0o400)
        checksum.chmod(0o400)
        if verify:
            verify_backup(destination)
    except BaseException:
        checksum.unlink(missing_ok=True)
        destination.unlink()
        raise
    cutoff = now - timedelta(days=keep_days)
    for candidate in folder.iterdir():
        match = STAMP.fullmatch(candidate.name)
        if match and candidate.is_file() and not candidate.is_symlink():
            try:
                timestamp = datetime.strptime(match[1], FORMAT).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if timestamp < cutoff:
                candidate.unlink()
                candidate.with_suffix(".sqlite3.sha256").unlink(missing_ok=True)
    return {"backup": str(destination), "sha256": digest, "restore_verified": verify}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Source database file")
    parser.add_argument("directory", type=Path, help="Snapshot directory")
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    print(json.dumps(create_backup(args.source, args.directory,
                                   keep_days=args.keep_days, verify=args.verify)))


if __name__ == "__main__":
    main()
