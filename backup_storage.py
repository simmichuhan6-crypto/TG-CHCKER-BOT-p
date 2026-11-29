"""Consistent SQLite snapshots and transactional restore."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from time import monotonic

from database import DB_PATH, clear_database_caches, get_db_connection
from sqlite_schema import APPLICATION_ID, SCHEMA_VERSION

BACKUP_DIR = DB_PATH.parent / "backups"
SQLITE_HEADER = b"SQLite format 3\0"


def write_snapshot(kind: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    destination = BACKUP_DIR / f"wiz_{kind}_{stamp}.sqlite3"
    with NamedTemporaryFile(dir=BACKUP_DIR, suffix=".tmp", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        deadline = monotonic() + 60

        def check_deadline(*_):
            if monotonic() >= deadline:
                raise TimeoutError("SQLite snapshot timed out")

        with get_db_connection() as source, closing(sqlite3.connect(staged)) as target:
            source.backup(target, pages=256, sleep=0.1, progress=check_deadline)
            target.execute("PRAGMA journal_mode = DELETE").fetchone()
        staged.replace(destination)
        return destination
    finally:
        staged.unlink(missing_ok=True)


def _schema(connection):
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*' ORDER BY type, name"
    ).fetchall()


def _validate_snapshot(path: Path, live):
    with path.open("rb") as file:
        if file.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
            raise ValueError("The upload is not a SQLite file")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as snapshot:
        snapshot.execute("PRAGMA trusted_schema = OFF")
        app_id = snapshot.execute("PRAGMA application_id").fetchone()[0]
        version = snapshot.execute("PRAGMA user_version").fetchone()[0]
        if (app_id, version) != (APPLICATION_ID, SCHEMA_VERSION) or _schema(snapshot) != _schema(live):
            raise ValueError("This file does not match the current Wiz SQLite schema")
        deadline = monotonic() + 30
        snapshot.set_progress_handler(lambda: monotonic() >= deadline, 10000)
        if snapshot.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
            raise ValueError("The SQLite file failed its integrity check")
    return uri


def restore_snapshot(path: Path) -> Path:
    """Replace the bot's data as one transaction, saving the current DB first."""
    if path.resolve() == DB_PATH:
        raise ValueError("Select a backup file")
    with get_db_connection() as live:
        uri = _validate_snapshot(path, live)
        tables = [name for kind, name, _, _ in _schema(live) if kind == "table"]
        live.execute("PRAGMA trusted_schema = OFF")
        live.execute("ATTACH DATABASE ? AS snapshot", (uri,))
        live.execute("BEGIN IMMEDIATE")
        previous = write_snapshot("before_restore")
        for table in (*tables, "sqlite_sequence"):
            quoted = '"' + table.replace('"', '""') + '"'
            live.execute(f"DELETE FROM main.{quoted}")
            live.execute(f"INSERT INTO main.{quoted} SELECT * FROM snapshot.{quoted}")
        live.commit()
    clear_database_caches()
    return previous


if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser(description="Restore a Wiz SQLite backup from the server")
    parser.add_argument("backup_file", type=Path)
    args = parser.parse_args()
    try:
        previous = restore_snapshot(args.backup_file)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Restore failed: {exc}\n")
    print(f"SQLite restored. Rollback file: {previous}")
