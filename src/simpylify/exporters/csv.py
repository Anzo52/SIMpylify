"""CSV serialization with schema-checked append."""

import csv
from contextlib import contextmanager
import os
import shutil
import stat
import tempfile

from .provenance import sync_directory


csv.field_size_limit(max(csv.field_size_limit(), 16 * 1024 * 1024))


class CSVSchemaError(ValueError):
    """An existing CSV cannot safely receive the requested rows."""


def _open_csv(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CSVSchemaError("Existing CSV is not a regular file")
        return os.fdopen(fd, "r", encoding="utf-8", newline="")
    except BaseException:
        os.close(fd)
        raise


def sanitize_spreadsheet_value(value):
    """Prefix potentially unsafe spreadsheet text with an apostrophe."""
    if value is not None:
        text = str(value)
        if (text.startswith(("\t", "\r", "\n")) or
                text.lstrip().startswith(("=", "+", "-", "@"))):
            return "'" + text
    return value


def _validate_stream(stream, columns):
    """Reject incompatible or incomplete exports without exposing their contents."""
    try:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            raise CSVSchemaError("Existing CSV is empty")
        stream.buffer.seek(-1, os.SEEK_END)
        if stream.buffer.read(1) not in (b"\n", b"\r"):
            raise CSVSchemaError("Existing CSV has an incomplete final line")
        stream.seek(0)
        if next(csv.reader(stream, strict=True), None) != list(columns):
            raise CSVSchemaError("Existing CSV header does not match the requested schema")
    except (csv.Error, UnicodeError) as exc:
        raise CSVSchemaError("Existing CSV header is invalid") from exc


def _validated_rows(stream, columns):
    """Read all data rows, rejecting malformed records."""
    try:
        for row in csv.reader(stream, strict=True):
            if len(row) != len(columns):
                raise CSVSchemaError("Existing CSV contains a malformed row")
            yield row
    except (csv.Error, UnicodeError) as exc:
        raise CSVSchemaError("Existing CSV contains a malformed row") from exc


def validate_csv(path, columns):
    """Validate an existing CSV before a run; a missing file is acceptable."""
    try:
        with _open_csv(path) as stream:
            _validate_stream(stream, columns)
            for _ in _validated_rows(stream, columns):
                pass
    except FileNotFoundError:
        pass


def contains_card_id(path, columns, card_id):
    """Check all rows for an exact card ID, rejecting malformed CSV records."""
    try:
        with _open_csv(path) as stream:
            _validate_stream(stream, columns)
            found = False
            for row in _validated_rows(stream, columns):
                if row[0] == card_id:
                    found = True
            return found
    except FileNotFoundError:
        return False


@contextmanager
def stage_csv(path, columns, rows, *, spreadsheet_safe=True):
    """Prepare a complete owner-only CSV in the destination directory.

    An existing file must have the exact header, valid rows and a terminated
    final line. Spreadsheet-safe mode modifies formula-like text and rejects
    card IDs that would need modification.
    """
    path = os.fspath(path)
    existing = None
    try:
        existing = _open_csv(path)
    except FileNotFoundError:
        pass
    temp_path = None
    try:
        if existing is not None:
            _validate_stream(existing, columns)
            for _ in _validated_rows(existing, columns):
                pass
        fd, temp_path = tempfile.mkstemp(prefix=".simpylify-csv-", dir=os.path.dirname(path) or ".")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
            if existing is None:
                writer.writeheader()
            else:
                existing.seek(0)
                shutil.copyfileobj(existing, stream)
            for row in rows:
                if spreadsheet_safe:
                    card_id = row.get("card_id")
                    if sanitize_spreadsheet_value(card_id) != card_id:
                        raise CSVSchemaError("Card ID is unsafe for spreadsheet export")
                    row = {key: sanitize_spreadsheet_value(value) for key, value in row.items()}
                writer.writerow(row)
            stream.flush()
            os.fsync(stream.fileno())
        yield temp_path
    finally:
        if existing is not None:
            existing.close()
        if temp_path is not None and os.path.exists(temp_path):
            os.unlink(temp_path)


def commit_csv(temp_path, path):
    """Publish a staged CSV and sync the destination directory."""
    os.replace(temp_path, path)
    sync_directory(os.path.dirname(os.fspath(path)) or ".")


def write_csv(path, columns, rows, *, spreadsheet_safe=True):
    """Atomically create or append a schema-checked owner-only CSV."""
    with stage_csv(path, columns, rows, spreadsheet_safe=spreadsheet_safe) as staged:
        commit_csv(staged, path)
