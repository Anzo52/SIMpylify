"""SQLite persistence for category exports and transaction provenance."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

from .provenance import ExportStateError


_FORMAT_VERSION = 1
_META_TABLE = "_simpylify_meta"
_ATTEMPTS_TABLE = "_simpylify_attempts"
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*\Z")


def _quote(name):
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise ExportStateError("Invalid SQLite schema identifier")
    return '"' + name + '"'


def _safe_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ExportStateError("SQLite output must be a regular file, not a symlink or special file")
    return True


def _connect(path, create):
    exists = _safe_file(path)
    if not exists and not create:
        return None
    if not exists:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    try:
        uri = path.resolve().as_uri() + ("?mode=rw" if create else "?mode=ro")
        connection = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
    except sqlite3.Error as exc:
        raise ExportStateError("Unable to open SQLite export database") from exc
    return connection


def _initialize(connection, create):
    names = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not names:
        if not create:
            raise ExportStateError("SQLite file is not a SIMpylify database")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                f"CREATE TABLE {_quote(_META_TABLE)} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute(
                f"CREATE TABLE {_quote(_ATTEMPTS_TABLE)} ("
                "category TEXT NOT NULL, attempt_id TEXT NOT NULL, status TEXT NOT NULL, "
                "mode TEXT NOT NULL, pysim_revision TEXT NOT NULL, partial_table TEXT, "
                "PRIMARY KEY (category, attempt_id))")
            connection.execute(
                f"INSERT INTO {_quote(_META_TABLE)} (key, value) VALUES ('format_version', ?)",
                (str(_FORMAT_VERSION),))
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        names = {_META_TABLE, _ATTEMPTS_TABLE}
    if _META_TABLE not in names or _ATTEMPTS_TABLE not in names:
        raise ExportStateError("SQLite file is not a SIMpylify database")
    row = connection.execute(
        f"SELECT value FROM {_quote(_META_TABLE)} WHERE key='format_version'").fetchone()
    if row is None or row[0] != str(_FORMAT_VERSION):
        raise ExportStateError("Unsupported SQLite export format version")
    expected = ["category", "attempt_id", "status", "mode", "pysim_revision", "partial_table"]
    actual = [row[1] for row in connection.execute(
        f"PRAGMA table_info({_quote(_ATTEMPTS_TABLE)})")]
    if actual != expected:
        raise ExportStateError("Invalid SQLite provenance schema")


def _validate_category(connection, category, columns):
    table = _quote(category)
    existing = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (category,)).fetchone()
    if existing is None:
        return
    expected = ["card_id", *columns]
    actual = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
    if actual != expected:
        raise ExportStateError(f"SQLite table {category} has an incompatible schema")
    completed = connection.execute(
        f"SELECT 1 FROM {_quote(_ATTEMPTS_TABLE)} WHERE category=? AND status='complete' LIMIT 1",
        (category,)).fetchone()
    if completed is None:
        raise ExportStateError(f"SQLite table {category} has no completed provenance")


@contextmanager
def open_store(path, schemas, create):
    """Open and validate a SIMpylify database for selected categories."""
    path = Path(path)
    connection = _connect(path, create)
    if connection is None:
        yield None
        return
    try:
        _initialize(connection, create)
        for category, columns in schemas.items():
            _validate_category(connection, category, columns)
            pending = connection.execute(
                f"SELECT 1 FROM {_quote(_ATTEMPTS_TABLE)} WHERE category=? AND status='pending' LIMIT 1",
                (category,)).fetchone()
            if pending:
                raise ExportStateError(
                    f"{category}: interrupted SQLite transaction; inspect database before retrying")
        if create:
            os.chmod(path, 0o600)
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
        yield SQLiteStore(connection)
    except sqlite3.Error as exc:
        raise ExportStateError("Unable to read or update SQLite export database") from exc
    finally:
        connection.close()


class SQLiteStore:
    """One validated, lock-protected SQLite export connection."""

    def has_card(self, category, card_id):
        exists = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (category,)).fetchone()
        if exists is None:
            return False
        return self.connection.execute(
            f"SELECT 1 FROM {_quote(category)} WHERE card_id=? LIMIT 1",
            (card_id,)).fetchone() is not None

    def __init__(self, connection):
        self.connection = connection

    def begin_attempt(self, category, mode, revision):
        attempt_id = uuid.uuid4().hex
        self.connection.execute(
            f"INSERT INTO {_quote(_ATTEMPTS_TABLE)} "
            "(category, attempt_id, status, mode, pysim_revision) VALUES (?, ?, 'pending', ?, ?)",
            (category, attempt_id, mode, revision))
        return attempt_id

    def fail_attempt(self, category, attempt_id):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                f"UPDATE {_quote(_ATTEMPTS_TABLE)} SET status='failed' "
                "WHERE category=? AND attempt_id=? AND status='pending'",
                (category, attempt_id))
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _value(value):
        if isinstance(value, bool):
            return int(value)
        if value is None or isinstance(value, (str, int, float, bytes)):
            return value
        if isinstance(value, (bytearray, memoryview)):
            return bytes(value)
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=True, sort_keys=True, default=SQLiteStore._json_value)
        raise TypeError(f"Unsupported SQLite value type: {type(value).__name__}")

    @staticmethod
    def _json_value(value):
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value).hex()
        raise TypeError(f"Unsupported JSON value type: {type(value).__name__}")

    def finish_attempt(self, category, columns, rows, card_id, attempt_id, errors, mode):
        table = category if not errors else f"{category}_partial_{attempt_id}"
        _quote(table)
        quoted_columns = [_quote("card_id"), *(_quote(name) for name in columns)]
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            exists = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if exists is None:
                declarations = [f'{quoted_columns[0]} TEXT NOT NULL'] + quoted_columns[1:]
                self.connection.execute(f"CREATE TABLE {_quote(table)} ({', '.join(declarations)})")
            actual = [row[1] for row in self.connection.execute(
                f"PRAGMA table_info({_quote(table)})")]
            if actual != ["card_id", *columns]:
                raise ExportStateError(f"SQLite table {table} has an incompatible schema")
            insert = (f"INSERT INTO {_quote(table)} "
                      f"({', '.join(quoted_columns)}) VALUES "
                      f"({', '.join('?' for _ in quoted_columns)})")
            for row in rows:
                extra = set(row) - set(columns)
                if extra:
                    raise ValueError("Extractor row contains fields outside its declared schema")
                values = [card_id] + [self._value(row.get(column)) for column in columns]
                self.connection.execute(insert, values)
            status = "failed" if errors else "complete"
            self.connection.execute(
                f"UPDATE {_quote(_ATTEMPTS_TABLE)} SET status=?, mode=?, partial_table=? "
                "WHERE category=? AND attempt_id=? AND status='pending'",
                (status, mode, table if errors else None, category, attempt_id))
            if self.connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise ExportStateError("SQLite export attempt is no longer pending")
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
