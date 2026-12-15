"""Decode EF.SMS with pySim's status and TPDU parsers."""

import codecs
from datetime import datetime, timedelta, timezone

PATH = "MF/DF.TELECOM/EF.SMS"
COLUMNS = ("source_file", "record_number", "status", "number", "timestamp",
           "body", "encoding", "raw_pdu", "decoding_error")


def _timestamp(value):
    """Decode seven swapped-BCD SCTS octets to an offset-aware ISO timestamp."""
    if len(value) != 7:
        raise ValueError("truncated timestamp")
    def decimal(byte):
        """Decode one swapped-BCD decimal, rejecting non-decimal nibbles."""
        a, b = byte & 15, byte >> 4
        if a > 9 or b > 9:
            raise ValueError("invalid timestamp")
        return a * 10 + b
    year, month, day, hour, minute, second = map(decimal, value[:6])
    zone = decimal(value[6] & 0xf7)
    offset = timedelta(minutes=15 * zone) * (-1 if value[6] & 8 else 1)
    return datetime(2000 + year if year < 90 else 1900 + year, month, day,
                    hour, minute, second, tzinfo=timezone(offset)).isoformat()


def _body(tpdu):
    """Return (encoding, body) using DCS and UDL, excluding any UDH.

    GSM text uses septet lengths and header fill bits; UCS-2/8-bit use octets.
    Binary bodies are hex. Unsupported coding schemes and malformed lengths
    raise rather than silently producing incomplete or incorrectly decoded text.
    """
    dcs = tpdu.tp_dcs
    if dcs & 0xc0 == 0:
        if dcs & 0x20:
            raise ValueError("compressed SMS is unsupported")
        alphabet = (dcs >> 2) & 3
    elif dcs & 0xf0 in (0xc0, 0xd0):
        alphabet = 0
    elif dcs & 0xf0 == 0xe0:
        alphabet = 2
    elif dcs & 0xf0 == 0xf0:
        alphabet = 1 if dcs & 4 else 0
    else:
        raise ValueError(f"unsupported data coding scheme 0x{dcs:02x}")
    if alphabet == 3:
        raise ValueError(f"reserved data coding scheme 0x{dcs:02x}")
    length = tpdu.tp_udl
    size = (length * 7 + 7) // 8 if alphabet == 0 else length
    if len(tpdu.tp_ud) < size:
        raise ValueError("truncated user data")
    data = tpdu.tp_ud[:size]
    header_len = 0
    if tpdu.tp_udhi:
        if not data or data[0] + 1 > len(data):
            raise ValueError("truncated user data header")
        header_len = data[0] + 1
        # Language shift tables require more than the default GSM alphabet.
        index = 1
        while index < header_len:
            if index + 2 > header_len or index + 2 + data[index + 1] > header_len:
                raise ValueError("malformed user data header")
            if data[index] in (0x24, 0x25):
                raise ValueError("national language shift tables are unsupported")
            index += 2 + data[index + 1]
    if alphabet == 1:
        return "8-bit", data[header_len:].hex()
    if alphabet == 2:
        return "UCS-2", data[header_len:].decode("utf-16-be")
    import gsm0338  # noqa: F401 - registers the codec used by pyosmocom
    skip = (header_len * 8 + 6) // 7
    if skip > length:
        raise ValueError("user data header exceeds message length")
    bits = int.from_bytes(data, "little")
    septets = bytes((bits >> (7 * i)) & 0x7f for i in range(skip, length))
    return "GSM 7-bit", codecs.decode(septets, "gsm03.38")


def extract(card):
    """Return (CSV rows, errors) for occupied DELIVER/SUBMIT SMS records.

    Skip free slots even if stale bytes remain. Retain raw PDUs on decode
    failures; detailed errors are sensitive and must not be logged by callers.
    """
    rows, errors = [], []
    try:
        for number, raw, file, error in card.records(PATH):
            row = dict(source_file=PATH, record_number=number, raw_pdu=raw[2:])
            if error:
                row["decoding_error"] = error
                errors.append(f"{PATH} record {number}: {error}")
                rows.append(row)
                continue
            try:
                data = file.decode_record_hex(raw, number)
                row["status"] = data["status"]
                if data["status"] == "free_space":
                    continue
                pdu = bytes.fromhex(data["remainder"])
                if data["direction"] not in ("mt", "mo"):
                    raise ValueError("unsupported or free SMS status")
                if not pdu or pdu[0] + 1 >= len(pdu):
                    raise ValueError("truncated service centre address")
                tpdu_data = pdu[1 + pdu[0]:]
                from pySim.sms import SMS_DELIVER, SMS_SUBMIT
                if data["direction"] == "mt" and tpdu_data[0] & 3 == 0:
                    tpdu = SMS_DELIVER.from_bytes(tpdu_data)
                    address = tpdu.tp_oa
                    row["timestamp"] = _timestamp(tpdu.tp_scts)
                elif data["direction"] == "mo" and tpdu_data[0] & 3 == 1:
                    tpdu = SMS_SUBMIT.from_bytes(tpdu_data)
                    address = tpdu.tp_da
                else:
                    raise ValueError("unsupported SMS TPDU type")
                if address.ton == "alphanumeric":
                    raise ValueError("alphanumeric SMS address unsupported by pySim")
                row["number"] = ("+" if address.ton == "international" else "") + address.digits
                row["encoding"], row["body"] = _body(tpdu)
            except Exception as exc:
                row["decoding_error"] = str(exc)
                errors.append(f"{PATH} record {number}: {exc}")
            rows.append(row)
    except Exception as exc:
        errors.append(f"{PATH}: {exc}")
    return rows, errors
