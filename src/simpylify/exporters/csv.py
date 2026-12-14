"""CSV serialization with explicit overwrite protection."""

import csv


def write_csv(path, columns, rows, overwrite=False):
    with path.open("w" if overwrite else "x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)
