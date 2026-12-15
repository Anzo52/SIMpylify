"""CSV serialization with schema-checked append."""

import csv
import os


class CSVSchemaError(ValueError):
    """An existing CSV cannot safely receive the requested rows."""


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


def validate_csv(path, columns):
    """Validate an existing CSV before a run; a missing file is acceptable."""
    try:
        with open(path, "r", encoding="utf-8", newline="") as stream:
            _validate_stream(stream, columns)
    except FileNotFoundError:
        pass


def contains_card_id(path, columns, card_id):
    """Check all rows for an exact card ID, rejecting malformed CSV records."""
    try:
        with open(path, "r", encoding="utf-8", newline="") as stream:
            _validate_stream(stream, columns)
            reader = csv.reader(stream, strict=True)
            found = False
            try:
                for row in reader:
                    if len(row) != len(columns):
                        raise CSVSchemaError("Existing CSV contains a malformed row")
                    if row[0] == card_id:
                        found = True
            except (csv.Error, UnicodeError) as exc:
                raise CSVSchemaError("Existing CSV contains a malformed row") from exc
            return found
    except FileNotFoundError:
        return False


def write_csv(path, columns, rows):
    """Create or append UTF-8 CSV with an explicit schema and owner-only access.

    An existing file must have the exact header and a terminated final line.
    I/O or serialization failures can leave a partial appended output.
    """
    flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    with os.fdopen(fd, "r+", encoding="utf-8", newline="") as stream:
        os.fchmod(stream.fileno(), 0o600)
        if not created:
            _validate_stream(stream, columns)
        stream.seek(0, os.SEEK_END)
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
        if created:
            writer.writeheader()
        writer.writerows(rows)
