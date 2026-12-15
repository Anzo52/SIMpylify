# SIMpylify

SIMpylify is a Python 3.11+ command-line tool that reads accessible legacy SIM files through PC/SC and exports records to CSV. It uses `pyscard` for PC/SC reader access and Osmocom's pySim APIs for card setup and SIM file operations. It is read-only and does not provide a PIN entry option.

**Hardware validation:** Local Linux validation was performed on 2026-12-14 with an Alcor Micro AU9540 PC/SC reader and a present card. Contact and SMS extraction completed. EF.MML and EF.MMDF selection both returned pySim status `9404`, so those multimedia files were absent or not selectable in this card/profile and the extractor produced no multimedia rows. The audit used only read commands and removed temporary exported CSV files afterward. Card profiles, reader availability, permissions, and file access can still affect results.

## Linux installation

The following system commands are for Debian/Ubuntu. The `pcscd` service and development headers are needed for PC/SC access and building `pyscard`:

```sh
sudo apt-get update
sudo apt-get install -y pcscd libpcsclite-dev pcsc-tools swig build-essential python3-dev
sudo systemctl enable --now pcscd
```

To check whether PC/SC detects a reader, run `pcsc_scan` and stop it with Ctrl+C.

From the SIMpylify repository root, clone **Osmocom's pySim source repository** beside this checkout. Do not install the unrelated `pySim` package from PyPI. The tested upstream revision is `eefd288693c4f64a9804105214192306e2fe64fb` (2026-12-08). Create and activate a virtual environment, then install that checkout and SIMpylify:

```sh
git clone https://github.com/osmocom/pysim.git ../pysim
git -C ../pysim checkout --detach eefd288693c4f64a9804105214192306e2fe64fb
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ../pysim -e '.[test]'
```

If the checkout or virtual environment already exists, reuse it rather than overwriting it; check for local changes before switching the pySim revision. `requirements.txt` installs this project from `pyproject.toml`, the single source of its runtime dependencies. pySim must still be installed separately from the pinned checkout. Transitive dependencies are not locked.

The card adapter uses `pySim.app.init_card` and `pySim.transport.pcsc.PcscSimLink`. These are upstream APIs; other pySim revisions may differ.

## Usage

Select a reader by its PC/SC index (default `0`) and an output directory (default `.`):

```sh
python -m simpylify --reader 0 --output ./sim-export
```

The installed `simpylify` command is equivalent:

```sh
simpylify --reader 0 --output ./sim-export --contacts --sms --verbose --overwrite
```

With no category flags, SIMpylify extracts **all three** categories: contacts, multimedia, and SMS. Supplying one or more of `--contacts`, `--multimedia`, or `--sms` filters the run to only those categories. The output directory is created if needed. The tool writes `contacts.csv`, `multimedia.csv`, and/or `sms.csv` as selected, with a header row even if a CSV has no data rows. Existing selected CSV files are not replaced unless `--overwrite` is given.

`--verbose` enables diagnostic logging. pySim logging is suppressed to avoid logging card data, including raw APDU responses. A normal run prints a record/error count and output path for each selected category.

### Known-path inventory and generic decoding

These additional modes are opt-in and are not included in a default run:

```sh
simpylify --inventory --output ./card-inventory
simpylify --files --output ./card-files
simpylify --inventory --files --output ./card-audit
```

`--inventory` writes `inventory.csv` with one row per path in pySim's detected
profile, including known USIM/ISIM filesystem applications. It selects each
available path and probes one byte of transparent files, the first record of
record files, or the tag list of BER-TLV files. It exports no payload data.
Descendants of unavailable directories are marked `ancestor_unavailable`;
applications without a filesystem are marked `no_filesystem`.

```text
source_file,file_id,file_type,select_status,read_status,decoding_error
```

`--files` writes `files.csv`, reading full accessible transparent files, records,
and BER-TLV objects. Raw hex is preserved alongside pySim-decoded JSON; binary
values inside the JSON are represented as hex strings. BER-TLV objects are
decoded structurally into tag/value JSON, not interpreted as multimedia messages.
If decoding fails, raw data is retained and the row reports the exception type,
without logging potentially sensitive exception text.

```text
source_file,file_id,file_type,record_number,tag,select_status,read_status,raw_data,decoded_data,decoding_error
```

Missing files (`6a82`/`9404`) are recorded as unavailable, not extraction failures
in these two modes. Access denials and other read/decoding failures produce a
nonzero exit status. Record reads stop after a security denial rather than
repeating the same failure for every record. Transparent files are limited to
65535 bytes and record files to 255 records; unknown-size transparent files and
unknown-count record files reaching the limit are explicitly reported.

This is a known-profile inventory, **not exhaustive discovery** of undocumented
file IDs. A successful inventory probe does not prove every byte or record is
readable. Neither mode verifies PINs, authenticates, or bypasses access controls.
Generic exports can contain identifiers and other sensitive data. Both output
files have owner-only `0600` permissions and obey `--overwrite` protection.

### Python module usage

The extractor returns contact rows and any record/file errors:

```python
from simpylify.card import open_card
from simpylify.extractors import contacts

with open_card(0) as card:
    rows, errors = contacts.extract(card)

print(f"Extracted {len(rows)} contact rows")
for error in errors:
    print(error)
```

## Extracted files and CSV columns

Contacts are read from `MF/DF.TELECOM/EF.ADN`; extension digits are resolved through `MF/DF.TELECOM/EF.EXT1` when possible. All-`ff` filler ADN records are skipped.

```text
source_file,record_number,name,telephone_number,number_type,extension_record,raw_record,decoding_error
```

Multimedia objects are read from `MF/DF.TELECOM/DF.MULTIMEDIA/EF.MML` and `EF.MMDF` using pySim's tag/data retrieval, with file IDs `4f47` and `4f48`. `raw_data` contains the complete hex-encoded BER-TLV object, including tag and length; metadata is not decoded. These are objects, not records, so `record_number` is empty.

```text
source_file,file_id,record_number,tag,decoded_metadata,raw_data,decoding_error
```

SMS records are read from `MF/DF.TELECOM/EF.SMS`. DELIVER and SUBMIT TPDUs are decoded for status, number, timestamp where present, and body. Free slots are skipped even when they contain stale data.

```text
source_file,record_number,status,number,timestamp,body,encoding,raw_pdu,decoding_error
```

SMS bodies using GSM 7-bit or UCS-2 are decoded to text. For an 8-bit body, `encoding` is `8-bit` and `body` contains the user-data bytes as lowercase hexadecimal, not decoded text. `raw_pdu` preserves the raw PDU data for exported records.

## Errors and limitations

Record-level extraction problems are reported in `decoding_error` when a row is available; file-level errors are counted even when no row can be produced. CLI diagnostics report counts rather than exception details, which may contain extracted personal data. Python callers receive the detailed error list and should treat it as sensitive. A record with a decoding error may still be included in the CSV, with its raw data where available. If any extraction or output operation fails, the command exits with status **1**; it exits **0** when the selected extraction completes without reported errors. Invalid command-line arguments are handled by `argparse`.

The current implementation uses pySim's record and object APIs for the listed legacy files. If a record count is unavailable it reads sequentially until a record-not-found status, up to 255 records. It does not resolve USIM phonebooks through PBR. Multimedia data is not semantically decoded. SMS support is limited to DELIVER and SUBMIT; compressed SMS, national-language shift tables, reserved/unsupported data coding schemes, and alphanumeric SMS addresses are not supported. Files requiring access the card does not provide may not be readable. No broader card or file coverage is implied.

SIM exports can contain names, phone numbers, and messages. CSV files are created with owner-only permissions (`0600`) and should still be handled as sensitive data, restricted to trusted users, and removed when no longer needed.

## Tests

Install the pinned pySim checkout and optional test dependency as above, then run:

```sh
pytest
```
