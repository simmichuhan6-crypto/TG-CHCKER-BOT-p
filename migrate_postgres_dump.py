"""Create a new Wiz SQLite file from an offline pg_dump COPY-format backup."""

import argparse
from contextlib import closing
from datetime import datetime
import gzip
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from sqlite_schema import initialize_schema

IDENTIFIER = rb'"?([a-z_][a-z_0-9]*)"?'
COPY_HEADER = re.compile(rb'COPY (?:"?public"?\.)?' + IDENTIFIER + rb' \(([^)]+)\) FROM stdin;')
SEQUENCE = re.compile(
    rb"SELECT pg_catalog.setval\('(?:public\.)?([a-z_]+)_id_seq', (\d+), (true|false)\);"
)
ESCAPE = re.compile(rb"\\([0-7]{1,3}|x[0-9A-Fa-f]{1,2}|.)")
ESCAPED_BYTES = {b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"v": b"\v"}


def _unescape(match):
    value = match[1]
    if value[:1].isdigit():
        return bytes([int(value, 8) & 255])
    if value.startswith(b"x") and len(value) > 1:
        return bytes([int(value[1:], 16)])
    return ESCAPED_BYTES.get(value, value)


def _decode(field, column_type):
    if field == rb"\N":
        return None
    value = ESCAPE.sub(_unescape, field).decode("utf-8")
    if column_type == "BOOLEAN":
        return {"t": 1, "f": 0}[value]
    if column_type.endswith("INT") or column_type == "INTEGER":
        return int(value)
    if column_type == "REAL":
        return float(value)
    if column_type == "TIMESTAMP":
        return datetime.fromisoformat(value).isoformat(sep=" ")
    return value


def _insert_sql(table, columns):
    names = ", ".join(f'"{column}"' for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    return f'INSERT INTO "{table}" ({names}) VALUES ({placeholders})'


def _copy_rows(lines, columns, schema):
    for line in lines:
        line = line.rstrip(b"\r\n")
        if line == rb"\.":
            return
        fields = line.split(b"\t")
        if len(fields) != len(columns):
            raise ValueError("Invalid column count in a PostgreSQL COPY row")
        yield tuple(_decode(field, schema[column]) for column, field in zip(columns, fields))
    raise ValueError("Unexpected end of PostgreSQL COPY block")


def _read_dump(connection, dump):
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    )}
    open_dump = gzip.open if dump.suffix.lower() == ".gz" else open
    counts = {}
    sequences = []
    with open_dump(dump, "rb") as stream:
        for line in stream:
            line = line.rstrip(b"\r\n")
            sequence = SEQUENCE.fullmatch(line)
            if sequence:
                sequences.append(sequence.groups())
                continue
            match = COPY_HEADER.fullmatch(line)
            if not match:
                if line.startswith(b"COPY "):
                    if not line.endswith(b" FROM stdin;"):
                        raise ValueError("Expected COPY data from a normal plain-format pg_dump")
                    # A different schema or a quoted custom table can have its own COPY data.
                    _skip_copy(stream)
                continue

            table = match[1].decode("ascii")
            if table not in tables:
                _skip_copy(stream)
                continue
            if table in counts:
                raise ValueError(f"Duplicate COPY block for {table}")

            columns = [column.strip(b' "').decode("ascii") for column in match[2].split(b",")]
            schema = {row[1]: row[2] for row in connection.execute(f'PRAGMA table_info("{table}")')}
            if table == "receipts" and "amount" in columns:
                schema["amount"] = "REAL"
            unknown = set(columns) - schema.keys()
            if unknown:
                raise ValueError(f"{table} has unsupported columns: {', '.join(sorted(unknown))}")
            insert_columns = [column for column in columns if column != "amount"]
            if "amount" in columns and "amount_paid" not in insert_columns:
                insert_columns.append("amount_paid")

            def rows():
                for values in _copy_rows(stream, columns, schema):
                    row = dict(zip(columns, values))
                    if row.get("amount_paid") is None and "amount" in row:
                        row["amount_paid"] = row["amount"]
                    yield tuple(row[column] for column in insert_columns)

            cursor = connection.executemany(_insert_sql(table, insert_columns), rows())
            counts[table] = cursor.rowcount

    if "users" not in counts:
        raise ValueError("No users COPY block found. Use a plain UTF-8 pg_dump with COPY data.")
    for raw_table, value, called in sequences:
        table = raw_table.decode("ascii")
        if table in {"proxies", "global_proxies", "receipts"} and called == b"true":
            cursor = connection.execute(
                "UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name=?", (int(value), table)
            )
            if not cursor.rowcount:
                connection.execute("INSERT INTO sqlite_sequence VALUES (?, ?)", (table, int(value)))
    return counts


def _skip_copy(lines):
    for line in lines:
        if line.rstrip(b"\r\n") == rb"\.":
            return
    raise ValueError("Unexpected end of PostgreSQL COPY block")


def _copy_split_database(connection, path):
    counts = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        for table in ("clean_ops", "split_ops", "shuffle_ops"):
            columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]
            names = ", ".join(f'"{column}"' for column in columns)
            rows = old.execute(f'SELECT {names} FROM "{table}"')
            counts[table] = connection.executemany(_insert_sql(table, columns), rows).rowcount
    return counts


def migrate(dump: Path, destination: Path, split_db: Path | None = None):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if destination.exists():
        raise FileExistsError(f"{destination} already exists. Choose a new output file.")
    with TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary) / "migration.sqlite3"
        staged.touch(mode=0o600)
        with closing(sqlite3.connect(staged)) as connection:
            initialize_schema(connection)
            with connection:
                counts = _read_dump(connection, dump)
                if split_db:
                    counts.update(_copy_split_database(connection, split_db))
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Migrated database failed the SQLite integrity check")
        os.link(staged, destination)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump", type=Path, help="Plain pg_dump file (.sql or .sql.gz)")
    parser.add_argument("output", type=Path, help="New SQLite filename")
    parser.add_argument("--split-db", type=Path, help="Optional old split_bot.db")
    args = parser.parse_args()
    try:
        counts = migrate(args.dump, args.output, args.split_db)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f"Migration failed: {exc}\n")
    for table, count in sorted(counts.items()):
        print(f"{table}: {count}")
    print(f"SQLite database saved to {args.output}")


if __name__ == "__main__":
    main()
