"""Export accessible known EFs with raw data and upstream decoded JSON."""

import json

COLUMNS = ("source_file", "file_id", "file_type", "record_number", "tag",
           "select_status", "read_status", "raw_data", "decoded_data", "decoding_error")


def _json_value(value):
    """Represent upstream binary values as hex; reject unsupported JSON types."""
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    raise TypeError(f"Unsupported decoded JSON type: {type(value).__name__}")


def extract(card, paths=()):
    """Return (CSV rows, sanitized errors) for known EFs and decoded payloads.

    Read each EF immediately when the traversal yields it to preserve selection.
    Keep missing-path metadata, raw bytes on decode failure, and one row per
    record/object. BER-TLV decoding is structural, not message interpretation.
    """
    from pySim.filesystem import CardDF, TransparentEF, LinFixedEF

    rows, errors = [], []

    def selected_files():
        """Read explicit paths after the known-profile walk."""
        yield from card.files()
        for path in dict.fromkeys(paths):
            try:
                yield card.select_path(path)
            except Exception as exc:
                error = card._error(exc)
                rows.append(dict(source_file=path, select_status=card._status(exc),
                                 decoding_error=error))
                errors.append(f"{path}: {error}")

    for file, metadata in selected_files():
        if isinstance(file, CardDF):
            continue
        if metadata["select_status"] != "9000":
            rows.append(metadata)
            if metadata["decoding_error"]:
                errors.append(f"{metadata['source_file']}: {metadata['decoding_error']}")
            continue
        try:
            for number, tag, raw, sw, error in card.file_data(file):
                row = dict(metadata, record_number=number, tag=f"{tag:x}" if tag is not None else "",
                           raw_data=raw, read_status=sw, decoding_error=error)
                if not error:
                    try:
                        if isinstance(file, TransparentEF):
                            decoded = file.decode_hex(raw)
                        elif isinstance(file, LinFixedEF):
                            decoded = file.decode_record_hex(raw, number)
                        else:
                            # Use rawtag: the other upstream parser returns a tag dict.
                            from osmocom.tlv import bertlv_parse_one_rawtag
                            actual_tag, length, value, remainder = bertlv_parse_one_rawtag(bytes.fromhex(raw))
                            if actual_tag != tag or remainder or len(value) != length:
                                raise ValueError("unexpected BER-TLV tag or trailing data")
                            decoded = {"tag": actual_tag, "value": value.hex()}
                        row["decoded_data"] = json.dumps(decoded, default=_json_value,
                                                         ensure_ascii=True, sort_keys=True)
                    except Exception as exc:
                        row["decoding_error"] = f"decode failed ({type(exc).__name__})"
                if row["decoding_error"]:
                    errors.append(f"{metadata['source_file']}: {row['decoding_error']}")
                rows.append(row)
        except Exception as exc:
            error = card._error(exc)
            rows.append(dict(metadata, decoding_error=error))
            errors.append(f"{metadata['source_file']}: {error}")
    return rows, errors
