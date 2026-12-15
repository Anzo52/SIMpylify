"""Extract legacy ADN contacts using pySim's record decoder."""

PATH = "MF/DF.TELECOM/EF.ADN"
EXT = "MF/DF.TELECOM/EF.EXT1"
COLUMNS = ("source_file", "record_number", "name", "telephone_number", "number_type",
           "extension_record", "raw_record", "decoding_error")


def extract(card):
    """Return (CSV rows, errors), retaining partial contacts and raw ADN data.

    Decode ADN before selecting EXT1, then resolve extension chains with cycle
    detection. Shared EXT1 records are read once per extraction; the cache never
    persists across sessions. Errors may contain sensitive decoder details.
    """
    rows, errors = [], []
    try:
        for number, raw, file, error in card.records(PATH):
            row = dict(source_file=PATH, record_number=number, raw_record=raw)
            if error:
                row["decoding_error"] = error
                errors.append(f"{PATH} record {number}: {error}")
                rows.append(row)
                continue
            try:
                if raw and set(bytes.fromhex(raw)) == {255}:
                    continue
                data = file.decode_record_hex(raw, number)
                length = data.get("len_of_bcd")
                digits = data.get("dialing_nr")
                if length is not None:
                    if length == 255:
                        digits = ""
                    elif not 1 <= length <= 11:
                        raise ValueError("invalid ADN BCD length")
                    else:
                        digits = (digits or "")[:2 * (length - 1)]
                row.update(name=data.get("alpha_id"), telephone_number=digits,
                           number_type=(data.get("ton_npi") or {}).get("type_of_number"))
                ext = data.get("ext1_record_id")
                if ext not in (None, 0, 255):
                    row["extension_record"] = ext
            except Exception as exc:
                row["decoding_error"] = str(exc)
                errors.append(f"{PATH} record {number}: {exc}")
            rows.append(row)
    except Exception as exc:
        errors.append(f"{PATH}: {exc}")

    # Resolve extensions after all ADN reads; selecting EXT1 changes the current EF.
    extensions = {}
    for row in rows:
        if not row.get("extension_record"):
            continue
        try:
            seen = set()
            ext = row["extension_record"]
            while ext not in (0, 255):
                if ext in seen:
                    raise ValueError("cyclic extension chain")
                seen.add(ext)
                if ext not in extensions:
                    extensions[ext] = card.record(EXT, ext)
                raw, data = extensions[ext]
                payload = bytes.fromhex(raw)
                if len(payload) != 13 or (data["record_type"] & 3) != 2 or payload[1] > 10:
                    raise ValueError("unsupported or malformed extension record")
                digits = "".join(f"{b & 15:x}{b >> 4:x}" for b in payload[2:2 + payload[1]])
                if "f" in digits[:-1] or any(c in "cde" for c in digits):
                    raise ValueError("invalid extension digits")
                digits = digits.removesuffix("f").replace("a", "*").replace("b", "#")
                row["telephone_number"] = (row.get("telephone_number") or "") + digits
                ext = payload[12]
        except Exception as exc:
            row["decoding_error"] = f"extension: {exc}"
            errors.append(f"{EXT} for ADN record {row['record_number']}: {exc}")
    return rows, errors
