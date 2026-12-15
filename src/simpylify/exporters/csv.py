"""CSV serialization with explicit overwrite protection."""

import csv
import os


def write_csv(path, columns, rows, overwrite=False):
    """Write UTF-8 CSV with an explicit schema, header, and owner-only access.

    Accept any row iterable; missing fields are empty and extra fields raise.
    Exclusive creation protects existing exports unless overwrite is requested.
    I/O or serialization errors propagate and may leave a partial output file.
    """
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
        os.fchmod(stream.fileno(), 0o600)
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)
