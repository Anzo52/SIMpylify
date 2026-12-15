"""Extract data objects from the standard multimedia BER-TLV files."""

FILES = (("MF/DF.TELECOM/DF.MULTIMEDIA/EF.MML", "4f47"),
         ("MF/DF.TELECOM/DF.MULTIMEDIA/EF.MMDF", "4f48"))
COLUMNS = ("source_file", "file_id", "record_number", "tag", "decoded_metadata",
           "raw_data", "decoding_error")


def extract(card):
    """Return (CSV rows, errors) containing full raw MML/MMDF BER-TLV objects.

    Individual object failures preserve later objects. Selection/tag-list errors
    are file-level errors with no fabricated payload row; metadata is not decoded.
    """
    rows, errors = [], []
    for path, fid in FILES:
        try:
            for tag, raw, error in card.objects(path):
                row = dict(source_file=path, file_id=fid, tag=f"{tag:02x}", raw_data=raw)
                if error:
                    row["decoding_error"] = error
                    errors.append(f"{path} tag {tag:02x}: {error}")
                rows.append(row)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    return rows, errors
