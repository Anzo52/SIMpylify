# SIMpylify

SIMpylify is a Python 3.11+ command-line tool that reads accessible legacy SIM files through PC/SC and exports records to CSV. It uses `pyscard` for PC/SC reader access and Osmocom's pySim APIs for card setup and SIM file operations. It is read-only and does not provide a PIN entry option.

**Hardware validation:** SIMpylify has not been validated against physical cards or readers. Card profiles, reader availability, permissions, and file access can affect results.

## Linux installation

The following system commands are for Debian/Ubuntu. The `pcscd` service and development headers are needed for PC/SC access and building `pyscard`:

```sh
sudo apt-get update
sudo apt-get install -y pcscd libpcsclite-dev pcsc-tools swig build-essential python3-dev
sudo systemctl enable --now pcscd
```

To check whether PC/SC detects a reader, run `pcsc_scan` and stop it with Ctrl+C.

From the SIMpylify repository root, clone **Osmocom's pySim source repository** beside this checkout. Do not install the unrelated `pySim` package from PyPI. Create and activate a virtual environment, install the upstream checkout's requirements, expose its source root on `PYTHONPATH`, then install SIMpylify:

```sh
git clone https://github.com/osmocom/pysim.git ../pysim
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r ../pysim/requirements.txt
export PYTHONPATH="$(realpath ../pysim)${PYTHONPATH:+:$PYTHONPATH}"
python -m pip install -e '.[test]'
```

`requirements.txt` lists SIMpylify's runtime dependencies for environments that need to install them without installing the project. The editable install above reads the same dependencies from `pyproject.toml` and also installs the optional test dependency.

Keep the `PYTHONPATH` setting in effect when running SIMpylify. Its card adapter uses `pySim.app.init_card` and `pySim.transport.pcsc.PcscSimLink`. These are upstream APIs; changes to pySim can affect compatibility.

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

`--verbose` enables diagnostic logging. A normal run prints a record/error count and output path for each selected category.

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

Multimedia objects are read from `MF/DF.TELECOM/DF.MULTIMEDIA/EF.MML` and `EF.MMDF` using pySim's tag/data retrieval, with file IDs `4f47` and `4f48`. The payload is exported as raw data; metadata is not decoded.

```text
source_file,file_id,record_number,tag,decoded_metadata,raw_data,decoding_error
```

SMS records are read from `MF/DF.TELECOM/EF.SMS`. DELIVER and SUBMIT TPDUs are decoded for status, number, timestamp where present, and body. Free slots with empty or all-`ff` data are skipped.

```text
source_file,record_number,status,number,timestamp,body,encoding,raw_pdu,decoding_error
```

SMS bodies using GSM 7-bit or UCS-2 are decoded to text. For an 8-bit body, `encoding` is `8-bit` and `body` contains the user-data bytes as lowercase hexadecimal, not decoded text. `raw_pdu` preserves the raw PDU data for exported records.

## Errors and limitations

Record-level and file-level extraction problems are reported in `decoding_error` when a row is available, and as diagnostics otherwise. A record with a decoding error may still be included in the CSV, with its raw data where available. If any extraction or output operation fails, the command exits with status **1**; it exits **0** when the selected extraction completes without reported errors. Invalid command-line arguments are handled by `argparse`.

The current implementation uses pySim's record and object APIs for the listed legacy files. It does not resolve USIM phonebooks through PBR. Multimedia data is not semantically decoded. SMS support is limited to DELIVER and SUBMIT; compressed SMS, national-language shift tables, reserved/unsupported data coding schemes, and alphanumeric SMS addresses are not supported. Files requiring access the card does not provide may not be readable. No broader card or file coverage is implied.

SIM exports can contain names, phone numbers, and messages. Handle the output as sensitive data, restrict access, and remove it when no longer needed.

## Tests

Install the optional test dependency with `pip install -e '.[test]'`, then run:

```sh
pytest
```
