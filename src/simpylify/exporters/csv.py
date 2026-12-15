"""CSV serialization with explicit overwrite protection."""

import csv
import os


def write_csv(path, columns, rows, overwrite=False):
    with path.open("w" if overwrite else "x", encoding="utf-8", newline="") as stream:
        os.chmod(path, 0o600)
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)
