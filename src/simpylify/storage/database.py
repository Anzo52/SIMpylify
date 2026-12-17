"""Transactional SQLite persistence for extraction sessions.

The database is the authoritative store. Extractors never import this module;
rows they return (hex-encoded raw data, text and integers) are converted to
typed columns here. Card I/O must never happen inside a write transaction:
callers extract first, then store each category in one short transaction.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import stat
from urllib.parse import quote
import uuid

from . import schema

MINIMUM_SQLITE = (3, 37, 0)  # STRICT tables
DEFAULT_TIMEOUT = 5.0


class StorageError(Exception):
    """A database cannot be opened or updated safely.

    Messages never contain stored values or card identifiers.
    """


@dataclass
class Session:
    id: int
    uuid: str
    card_id: int
    results: dict = field(default_factory=dict)
    _database_identity: tuple | None = field(default=None, repr=False, compare=False)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def application_version():
    try:
        return importlib.metadata.version("simpylify")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _describe(exc):
    """Map sqlite3 failures to messages that cannot contain stored values."""
    if isinstance(exc, StorageError):
        return str(exc)
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return "Database is locked by another process; retry later"
    if "disk is full" in text or "database or disk is full" in text:
        return "Database or disk is full; no changes were committed"
    if "readonly" in text or "read-only" in text:
        return "Database is read-only"
    if isinstance(exc, sqlite3.IntegrityError):
        return "Database integrity constraint rejected the change"
    if isinstance(exc, sqlite3.DatabaseError) and ("not a database" in text or "malformed" in text):
        return "File is malformed or not a SQLite database"
    return f"Database operation failed ({type(exc).__name__})"


def _expected_schema():
    """Build the latest schema in memory to compare against an opened database."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA recursive_triggers = ON")
        for _, _, statements in schema.MIGRATIONS:
            for statement in statements:
                connection.execute(statement)
        return _schema_objects(connection)
    finally:
        connection.close()


def _schema_objects(connection):
    # Compare every object; only statistics tables created by ANALYZE are ignored.
    return sorted(connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE NOT (type = 'table' AND name = tbl_name AND ("
        "(name = 'sqlite_stat1' AND sql = 'CREATE TABLE sqlite_stat1(tbl,idx,stat)') OR "
        "(name = 'sqlite_stat2' AND sql = 'CREATE TABLE sqlite_stat2(tbl,idx,sampleno,sample)') OR "
        "(name = 'sqlite_stat3' AND sql = 'CREATE TABLE sqlite_stat3(tbl,idx,neq,nlt,ndlt,sample)') OR "
        "(name = 'sqlite_stat4' AND sql = 'CREATE TABLE sqlite_stat4(tbl,idx,neq,nlt,ndlt,sample)')"
        ")) ORDER BY type, name").fetchall())


def _reject_json_constant(value):
    raise ValueError("Non-finite JSON number")


def _value(kind, value):
    """Convert one extractor value to its column type, mirroring CSV text output."""
    if value is None:
        return None
    if kind == schema.BLOB:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str):
            return bytes.fromhex(value)
        raise TypeError("binary column requires hex text or bytes")
    if kind == schema.INTEGER:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("integer column requires an integer")
        return value
    if kind == schema.JSON:
        if not isinstance(value, str):
            raise TypeError("JSON column requires JSON text")
        json.loads(value, parse_constant=_reject_json_constant)
        return value
    return value if isinstance(value, str) else str(value)


def _check_file(path, fd, *, readonly=False):
    """Reject non-regular files and paths swapped after opening."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise StorageError("Database path is not a regular file")
    if not readonly and info.st_mode & 0o077:
        raise StorageError("Writable database file must have owner-only permissions")
    current = os.stat(path, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
        raise StorageError("Database path changed while opening")


def _identity_version(db):
    application_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if application_id == 0 and version == 0 and not _schema_objects(db):
        return version, True
    if application_id != schema.APPLICATION_ID:
        raise StorageError("File is not a SIMpylify database")
    if version > schema.MIGRATIONS[-1][0]:
        raise StorageError("Database schema is newer than this SIMpylify version")
    return version, False


def _validate_migrations(db, version):
    expected = [number for number, _, _ in schema.MIGRATIONS if number <= version]
    if not expected or expected[-1] != version:
        raise StorageError("Database migration history does not match schema version")
    recorded = [number for (number,) in db.execute(
        "SELECT version FROM schema_migrations ORDER BY version")]
    if recorded != expected:
        raise StorageError("Database migration history does not match schema version")


def _create_parents(path):
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise StorageError("Cannot create owner-only database directory")


def open_database(path, *, readonly=False, timeout=DEFAULT_TIMEOUT):
    """Open (and for writers, create or migrate) a SIMpylify database.

    Read-only opens never create files or migrate schemas. New databases and
    directories are created owner-only; symlinked database paths are refused.
    """
    if sqlite3.sqlite_version_info < MINIMUM_SQLITE:
        raise StorageError("SQLite 3.37 or newer is required")
    path = Path(path)
    flags = os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        if not readonly and not path.parent.exists():
            _create_parents(path.parent)
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        raise StorageError("Database does not exist") from None
    except OSError as exc:
        raise StorageError(f"Cannot open database file ({type(exc).__name__})") from None
    connection = None
    try:
        _check_file(path, fd, readonly=readonly)
        readonly_target = f"file:{quote(str(path.resolve()))}?mode=ro"
        if not readonly:
            preflight = sqlite3.connect(readonly_target, timeout=timeout, isolation_level=None, uri=True)
            try:
                _check_file(path, fd)
                preflight.execute("BEGIN")
                _identity_version(preflight)
                _check_file(path, fd)
            finally:
                preflight.close()
        if readonly:
            target, uri = readonly_target, True
        else:
            target, uri = str(path.absolute()), False
        connection = sqlite3.connect(target, timeout=timeout, isolation_level=None, uri=uri)
        # SQLite opens the path itself; verify it was not replaced meanwhile.
        _check_file(path, fd, readonly=readonly)
        info = os.fstat(fd)
        database_identity = (info.st_dev, info.st_ino)
    except BaseException as exc:
        if connection is not None:
            connection.close()
        if isinstance(exc, sqlite3.Error):
            raise StorageError(_describe(exc)) from None
        if isinstance(exc, OSError):
            raise StorageError(f"Cannot verify database file ({type(exc).__name__})") from None
        raise
    finally:
        os.close(fd)
    database = Database(connection, path, readonly, database_identity)
    try:
        database._prepare()
    except BaseException:
        connection.close()
        raise
    return database


class Database:
    """A SIMpylify database connection. Use open_database() to construct."""

    def __init__(self, connection, path, readonly, database_identity):
        self.connection = connection
        self.path = path
        self.readonly = readonly
        self._database_identity = database_identity

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.connection.close()

    @contextmanager
    def transaction(self, immediate=True):
        """Run one explicit transaction, rolling back on any failure."""
        try:
            self.connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        except sqlite3.Error as exc:
            raise StorageError(_describe(exc)) from None
        try:
            yield self.connection
            self.connection.execute("COMMIT")
        except BaseException as exc:
            if self.connection.in_transaction:
                try:
                    self.connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if isinstance(exc, (sqlite3.Error, ValueError, TypeError)):
                raise StorageError(_describe(exc)) from None
            raise

    def _prepare(self):
        connection = self.connection
        try:
            # trusted_schema=OFF limits what a crafted database schema can execute.
            for pragma in ("PRAGMA foreign_keys = ON", "PRAGMA recursive_triggers = ON",
                           "PRAGMA trusted_schema = OFF", "PRAGMA temp_store = MEMORY"):
                connection.execute(pragma)
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise StorageError("SQLite foreign key enforcement is unavailable")
            if connection.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:
                raise StorageError("SQLite recursive trigger enforcement is unavailable")
        except sqlite3.Error as exc:
            raise StorageError(_describe(exc)) from None
        with self.transaction(immediate=not self.readonly) as db:
            version, empty = _identity_version(db)
            latest = schema.MIGRATIONS[-1][0]
            if empty:
                if self.readonly:
                    raise StorageError("Database is empty; it has not been initialized")
                db.execute("PRAGMA application_id = 0x53494D50")
            else:
                _validate_migrations(db, version)
            if version < latest:
                if self.readonly:
                    raise StorageError("Database schema requires migration by a write command")
                self._migrate(db, version)
            if _schema_objects(db) != _expected_schema():
                raise StorageError("Database schema does not match the expected SIMpylify schema")
            _validate_migrations(db, latest)
        if not self.readonly:
            # Persistent settings change the file, so apply them only once validated.
            try:
                mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()
                if mode is None or mode[0].lower() != "delete":
                    raise StorageError("SQLite DELETE journal mode is unavailable")
                for pragma in ("synchronous = FULL", "secure_delete = ON"):
                    connection.execute("PRAGMA " + pragma)
            except sqlite3.Error as exc:
                raise StorageError(_describe(exc)) from None

    @staticmethod
    def _migrate(db, current):
        for version, description, statements in schema.MIGRATIONS:
            if version <= current:
                continue
            for statement in statements:
                db.execute(statement)
            db.execute("INSERT INTO schema_migrations VALUES (?, ?, ?, ?)",
                       (version, _now(), application_version(), description))
            db.execute(f"PRAGMA user_version = {version:d}")

    def schema_version(self):
        return self.connection.execute("PRAGMA user_version").fetchone()[0]

    def begin_session(self, identity, identity_kind, categories, *, config=None,
                      pysim_revision="unknown"):
        """Record a pending session with one pending result per category."""
        if identity_kind not in schema.IDENTITY_KINDS:
            raise StorageError("Unknown card identity kind")
        if not isinstance(identity, str) or not identity.strip():
            raise StorageError("Card identity must be nonempty text")
        if identity_kind == "iccid" and not (identity.isascii() and identity.isdecimal()
                                             and 18 <= len(identity) <= 20):
            raise StorageError("ICCID must contain 18 to 20 decimal digits")
        categories = list(dict.fromkeys(categories))
        if not categories or any(category not in schema.CATEGORIES for category in categories):
            raise StorageError("Unknown or empty category selection")
        try:
            encoded = json.dumps({} if config is None else config, sort_keys=True,
                                 ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise StorageError("Session configuration is not JSON serializable") from None
        now = _now()
        with self.transaction() as db:
            db.execute("INSERT INTO cards (identity_kind, identity, first_seen_at) VALUES (?, ?, ?) "
                       "ON CONFLICT (identity_kind, identity) DO NOTHING",
                       (identity_kind, identity, now))
            card_id = db.execute("SELECT id FROM cards WHERE identity_kind = ? AND identity = ?",
                                 (identity_kind, identity)).fetchone()[0]
            session = Session(None, uuid.uuid4().hex, card_id,
                              _database_identity=self._database_identity)
            session.id = db.execute(
                "INSERT INTO sessions (uuid, card_id, status, started_at, simpylify_version, "
                "pysim_revision, config) VALUES (?, ?, 'pending', ?, ?, ?, ?)",
                (session.uuid, card_id, now, application_version(), pysim_revision, encoded)).lastrowid
            for category in categories:
                session.results[category] = db.execute(
                    "INSERT INTO category_results (session_id, category, status) VALUES (?, ?, 'pending')",
                    (session.id, category)).lastrowid
        return session

    def _check_session(self, db, session, category=None):
        if (session._database_identity != self._database_identity or
                not db.execute("SELECT 1 FROM sessions WHERE id = ? AND uuid = ? AND card_id = ?",
                               (session.id, session.uuid, session.card_id)).fetchone()):
            raise StorageError("Session does not belong to this database")
        if category is not None and not db.execute(
                "SELECT 1 FROM category_results WHERE id = ? AND session_id = ? AND category = ?",
                (session.results[category], session.id, category)).fetchone():
            raise StorageError("Category result does not belong to this session")

    def store_category(self, session, category, rows, errors=()):
        """Atomically store extractor rows and errors and finalize the result.

        On failure nothing is stored for the category, the result is marked
        failed when possible, and StorageError is raised. If recording the
        failure also fails, the error reports that the result may still be pending.
        """
        table, columns, _ = schema.CATEGORIES[category]
        names = [name for name, _ in columns]
        insert = (f"INSERT INTO {table} (result_id, position, {', '.join(names)}) "
                  f"VALUES (?, ?, {', '.join('?' * len(names))})")
        try:
            errors = list(errors)
            with self.transaction() as db:
                self._check_session(db, session, category)
                result_id = session.results[category]
                count = 0
                for position, row in enumerate(rows):
                    if set(row) - set(names):
                        raise ValueError("row contains an unexpected field")
                    db.execute(insert, (result_id, position,
                                        *(_value(kind, row.get(name)) for name, kind in columns)))
                    count += 1
                for position, message in enumerate(errors):
                    db.execute("INSERT INTO extraction_errors (result_id, position, message) "
                               "VALUES (?, ?, ?)", (result_id, position, str(message)))
                status = ("partial" if count else "failed") if errors else "complete"
                self._finish_result(db, result_id, status, count, len(errors))
        except Exception as exc:
            try:
                self.fail_category(session, category, "storage failed")
            except StorageError:
                original = (str(exc) if isinstance(exc, StorageError) else
                            f"Database operation failed ({type(exc).__name__})")
                raise StorageError(
                    f"{original}; could not record category failure; result may still be pending"
                ) from None
            if isinstance(exc, StorageError):
                raise
            raise StorageError(f"Database operation failed ({type(exc).__name__})") from None
        return status

    def fail_category(self, session, category, failure):
        """Mark a pending category failed with a payload-free reason."""
        with self.transaction() as db:
            self._check_session(db, session, category)
            db.execute("UPDATE category_results SET status = 'failed', completed_at = ?, "
                       "record_count = 0, error_count = 0, failure = ? WHERE id = ? AND status = 'pending'",
                       (_now(), str(failure), session.results[category]))

    @staticmethod
    def _finish_result(db, result_id, status, count, error_count):
        updated = db.execute(
            "UPDATE category_results SET status = ?, completed_at = ?, record_count = ?, "
            "error_count = ? WHERE id = ? AND status = 'pending'",
            (status, _now(), count, error_count, result_id)).rowcount
        if updated != 1:
            raise StorageError("Category result is no longer pending")

    def finish_session(self, session):
        """Fail unfinished categories and record the overall session status."""
        now = _now()
        with self.transaction() as db:
            self._check_session(db, session)
            db.execute("UPDATE category_results SET status = 'failed', completed_at = ?, "
                       "record_count = 0, error_count = 0, failure = 'not completed' "
                       "WHERE session_id = ? AND status = 'pending'", (now, session.id))
            statuses = {status for (status,) in db.execute(
                "SELECT status FROM category_results WHERE session_id = ?", (session.id,))}
            if statuses == {"complete"}:
                status = "complete"
            elif statuses == {"failed"}:
                status = "failed"
            else:
                status = "partial"
            if db.execute("UPDATE sessions SET status = ?, completed_at = ? WHERE id = ? AND "
                          "status = 'pending'", (status, now, session.id)).rowcount != 1:
                raise StorageError("Session is no longer pending")
        return status

    def _query(self, sql, parameters=()):
        try:
            cursor = self.connection.execute(sql, parameters)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor]
        except sqlite3.Error as exc:
            raise StorageError(_describe(exc)) from None

    def cards(self):
        return self._query("SELECT id, identity_kind, identity, first_seen_at FROM cards ORDER BY id")

    def sessions(self, card_id=None):
        sql = ("SELECT id, uuid, card_id, status, started_at, completed_at, simpylify_version, "
               "pysim_revision, config FROM sessions")
        if card_id is None:
            return self._query(sql + " ORDER BY id")
        return self._query(sql + " WHERE card_id = ? ORDER BY id", (card_id,))

    def category_results(self, session_id):
        return self._query("SELECT id, category, status, completed_at, record_count, error_count, "
                           "failure FROM category_results WHERE session_id = ? ORDER BY id",
                           (session_id,))

    def rows(self, result_id):
        """Return stored rows in extraction order keyed by extractor COLUMNS."""
        found = self._query("SELECT category FROM category_results WHERE id = ?", (result_id,))
        if not found:
            raise StorageError("Unknown category result")
        table, columns, _ = schema.CATEGORIES[found[0]["category"]]
        names = ", ".join(name for name, _ in columns)
        return self._query(f"SELECT {names} FROM {table} WHERE result_id = ? ORDER BY position",
                           (result_id,))

    def errors(self, result_id):
        return [row["message"] for row in self._query(
            "SELECT message FROM extraction_errors WHERE result_id = ? ORDER BY position", (result_id,))]
