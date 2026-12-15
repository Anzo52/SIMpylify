"""Known-path accessibility inventory without exporting card payloads."""

COLUMNS = ("source_file", "file_id", "file_type", "select_status", "read_status",
           "decoding_error")


def extract(card):
    """Return (metadata rows, errors) without retaining any card payload.

    Missing paths are inventory results, not errors. Read denials and unexpected
    selection failures contribute errors so callers can return a nonzero status.
    """
    rows, errors = [], []
    for _, row in card.files(probe=True):
        rows.append(row)
        if row["decoding_error"]:
            errors.append(f"{row['source_file']}: {row['decoding_error']}")
    return rows, errors
