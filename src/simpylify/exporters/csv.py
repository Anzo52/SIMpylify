"""CSV serialization with schema-checked append."""

import csv
import os
import stat


class CSVSchemaError(ValueError):
    """An existing CSV cannot safely receive the requested rows."""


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
        with open(path, "r", encoding="utf-8", newline="") as stream:
            _validate_stream(stream, columns)
            for _ in _validated_rows(stream, columns):
                pass
    except FileNotFoundError:
        pass


def contains_card_id(path, columns, card_id):
    """Check all rows for an exact card ID, rejecting malformed CSV records."""
    try:
        with open(path, "r", encoding="utf-8", newline="") as stream:
            _validate_stream(stream, columns)
            found = False
            for row in _validated_rows(stream, columns):
                if row[0] == card_id:
                    found = True
            return found
    except FileNotFoundError:
        return False


def write_csv(path, columns, rows, *, spreadsheet_safe=True):
    """Create or append UTF-8 CSV with an explicit schema and owner-only access.

    An existing file must have the exact header, valid rows and a terminated
    final line. Spreadsheet-safe mode modifies formula-like text and rejects
    card IDs that would need modification.
    I/O or serialization failures can leave a partial appended output.
    """
    flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    try:
        is_regular = stat.S_ISREG(os.fstat(fd).st_mode)
    except Exception:
        os.close(fd)
        raise
    if not is_regular:
        os.close(fd)
        raise CSVSchemaError("Existing CSV is not a regular file")
    with os.fdopen(fd, "r+", encoding="utf-8", newline="") as stream:
        if not created:
            _validate_stream(stream, columns)
            for _ in _validated_rows(stream, columns):
                pass
        os.fchmod(stream.fileno(), 0o600)
        stream.seek(0, os.SEEK_END)
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
        if created:
            writer.writeheader()
        for row in rows:
            if spreadsheet_safe:
                card_id = row.get("card_id")
                if sanitize_spreadsheet_value(card_id) != card_id:
                    raise CSVSchemaError("Card ID is unsafe for spreadsheet export")
                row = {key: sanitize_spreadsheet_value(value) for key, value in row.items()}
            writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())
