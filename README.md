# SIMpylify

SIMpylify is a Python 3.11+ command-line tool that reads accessible legacy SIM files through PC/SC and exports records to CSV. It uses `pyscard` for PC/SC reader access and Osmocom's pySim APIs for card setup and SIM file operations. It is read-only and does not provide a PIN entry option.

**Hardware validation:** Local Linux validation used an Alcor Micro AU9540 PC/SC reader. An earlier card/session completed contact and SMS extraction; multimedia selection returned `9404`. Later validation found 303 known paths and 164 successfully decoded generic data rows, while 71 files returned `6982` (security status not satisfied) and the multimedia directory returned `6a82` (file not found). Access depends on the card and session: earlier success does not guarantee a later read. All checks were read-only, and temporary payload exports were removed.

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

Run all extraction modes using reader `0` and the `./sim-export` directory:

```sh
simpylify
```

This writes `contacts.csv`, `multimedia.csv`, `sms.csv`, `inventory.csv`, and
`files.csv`. The directory is created if needed; each selected CSV gets a header
even if it has no data rows. Existing compatible CSVs are appended, not replaced.
Every row has a `card_id` column containing the ICCID read from the card. Before
extracting each selected category, SIMpylify checks that category's CSV: if any
row already has the same card ID, it skips the entire category. Other categories
without that ID still run, and a different card is appended normally. The check
does not modify or remove duplicates already present. These exports contain
sensitive identifiers and may contain personal data.

An existing row counts even if a previous extraction was partial or reported an
error. To retry, refresh data, or include additional `--file-path` values for an
already exported card, use a new `--output` directory; changing the contents of
the card does not automatically refresh prior rows. A header-only CSV contains
no card ID, so a category that produced no rows will be attempted again.

If the ICCID cannot be read, extraction stops without writing CSV rows. When
you know which card is inserted, you can instead supply a stable, nonempty
label with `simpylify --card-id my-card`. Use a different label for each card;
SIMpylify cannot verify a manually supplied label. Command-line arguments may be
visible in shell history and process listings, so avoid using sensitive values
as manual labels.

CSVs from versions without `card_id`, files with a different header, empty
existing files, and files with malformed rows or an incomplete final line are not modified.
Archive those files or choose a new `--output` directory before exporting; the
tool cannot reliably assign old rows to a card. Do not run simultaneous exports
to the same directory.

Select a different reader or output directory, or filter to specific modes:

```sh
simpylify --reader 0 --output ./card-export --contacts --sms
```

Supplying `--contacts`, `--multimedia`, `--sms`, `--inventory`, or `--files`
selects only the specified modes. `--all` selects all five even when combined
with category flags; use `--all --file-path PATH` to include an additional
explicit path. `python -m simpylify` is equivalent to the installed command.

`--verbose` enables diagnostic logging. pySim logging is suppressed to avoid logging card data, including raw APDU responses. A normal run prints a record/error count and output path for each selected category.

### Known-path inventory and generic decoding

These modes can also be selected individually:

```sh
simpylify --inventory --output ./card-inventory
simpylify --files --output ./card-files
simpylify --inventory --files --output ./card-audit
simpylify --file-path MF/DF.TELECOM/6f99 --output ./card-files
```

`--inventory` writes `inventory.csv` with one row per path in pySim's detected
profile, including known USIM/ISIM filesystem applications. It selects each
available path and probes one byte of transparent files, the first record of
record files, or the tag list of BER-TLV files. It exports no payload data.
Descendants of unavailable directories are marked `ancestor_unavailable`;
applications without a filesystem are marked `no_filesystem`.

```text
card_id,source_file,file_id,file_type,select_status,read_status,decoding_error
```

`--files` writes `files.csv`, reading full accessible transparent files, records,
and BER-TLV objects. Raw hex is preserved alongside pySim-decoded JSON; binary
values inside the JSON are represented as hex strings. BER-TLV objects are
decoded structurally into tag/value JSON, not interpreted as multimedia messages.
If decoding fails, raw data is retained and the row reports the exception type,
without logging potentially sensitive exception text.

```text
card_id,source_file,file_id,file_type,record_number,tag,select_status,read_status,raw_data,decoded_data,decoding_error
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
files have owner-only `0600` permissions and are appended on subsequent runs.

Use repeatable `--file-path` to include additional known numeric FID paths in
`files.csv`; it implies `--files`, so the standard profile is also exported.
Paths are selected by pySim in the current card session, not loaded from a
previous CSV. For example, `MF/DF.TELECOM/6f99` addresses FID `6f99` under
DF.TELECOM; use real paths for the card being examined. pySim may infer a generic
file model for an unknown FID, in which case raw data is retained but semantic
decoding may be unavailable. Unsupported or mismatched file structures, missing
explicit paths, and read failures are reported as errors. Explicit paths that
are also in the profile may produce duplicate rows.

The card does not provide a universal listing of every possible FID or
application; these options do not perform an exhaustive scan and cannot promise
to extract every possible file. Unknown application identifiers, files blocked by
security conditions, unsupported structures, and profile-dependent paths may
remain inaccessible.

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

Contacts are read from `MF/DF.TELECOM/EF.ADN`; extension digits are resolved through `MF/DF.TELECOM/EF.EXT1` when possible. All-`ff` filler ADN records are skipped. Shared extension records are cached only for the current extraction, reducing repeated card reads without carrying data between sessions. Extension cycles and invalid digits are reported.

```text
card_id,source_file,record_number,name,telephone_number,number_type,extension_record,raw_record,decoding_error
```

Multimedia objects are read from `MF/DF.TELECOM/DF.MULTIMEDIA/EF.MML` and `EF.MMDF` using pySim's tag/data retrieval, with file IDs `4f47` and `4f48`. `raw_data` contains the complete hex-encoded BER-TLV object, including tag and length; metadata is not decoded. These are objects, not records, so `record_number` is empty.

```text
card_id,source_file,file_id,record_number,tag,decoded_metadata,raw_data,decoding_error
```

SMS records are read from `MF/DF.TELECOM/EF.SMS`. DELIVER and SUBMIT TPDUs are decoded for status, number, timestamp where present, and body. Free slots are skipped even when they contain stale data.

```text
card_id,source_file,record_number,status,number,timestamp,body,encoding,raw_pdu,decoding_error
```

SMS bodies using GSM 7-bit or UCS-2 are decoded to text. For an 8-bit body, `encoding` is `8-bit` and `body` contains the user-data bytes as lowercase hexadecimal, not decoded text. `raw_pdu` preserves the raw PDU data for exported records.

## Errors and limitations

Record-level extraction problems are reported in `decoding_error` when a row is available; file-level errors are counted even when no row can be produced. CLI diagnostics report counts rather than exception details, which may contain extracted personal data. Python callers receive the detailed error list and should treat it as sensitive. A record with a decoding error may still be included in the CSV, with its raw data where available. If any extraction or output operation fails, the command exits with status **1**; it exits **0** when the selected extraction completes without reported errors. Invalid command-line arguments are handled by `argparse`.

Contact and SMS record reads now stop after the first `6982` (security status not
satisfied) or `6983` (authentication blocked) for a file. This reports one denied
read instead of retrying every slot; it does not unlock the card or conceal the
failure. Other record errors continue when the record count is known. Missing
multimedia files still count as errors in the legacy multimedia extractor, unlike
the explicit unavailable-path results in inventory/generic export.

The current implementation uses pySim's record and object APIs for the listed legacy files. If a record count is unavailable it reads sequentially until a record-not-found status, up to 255 records. It does not resolve USIM phonebooks through PBR. Multimedia data is not semantically decoded. SMS support is limited to DELIVER and SUBMIT; compressed SMS, national-language shift tables, reserved/unsupported data coding schemes, and alphanumeric SMS addresses are not supported. Files requiring access the card does not provide may not be readable. No broader card or file coverage is implied.

SIM exports can contain names, phone numbers, and messages. CSV files are created with owner-only permissions (`0600`) and should still be handled as sensitive data, restricted to trusted users, and removed when no longer needed.

## Tests

Install the pinned pySim checkout and optional test dependency as above, then run:

```sh
pytest
```

## Implementation and maintenance

- The card adapter owns pySim's stateful file selection and read-only transport.
  Consume each iterator before selecting another file; interleaving traversal or
  record reads can invalidate the current EF selection.
- Each extractor returns `(rows, errors)` and defines its CSV `COLUMNS`.
  Partial results and raw data are retained where possible; generic decoding
  errors expose exception types rather than payload-bearing exception messages.
- CSV output accepts row iterables, validates extra fields and existing headers,
  and appends rows labeled with the ICCID or supplied card label. Extractor
  `COLUMNS` remain independent of the CLI-added `card_id` column. Write
  failures may leave partial files; check the exit status before using an export.
- Performance improvements target redundant card operations: denied-file reads
  terminate early, unavailable subtrees are not selected, and shared EXT1 reads
  are reused within an extraction. Free SMS slots are skipped before converting
  stale payload hex. No persistent card-data cache or authentication is added.

Regression tests use installed Osmocom decoders with synthetic transport I/O.
They assert read-call counts, cache lifetime, extension-cycle detection, partial
failure behavior, output schemas, and sensitive-log suppression. Run the complete
suite from the repository root:

```sh
.venv/bin/python -m pytest
```

## Contributing

See [CONTRIBUTING.md](docs/CONTRIBUTING.md) for development setup and testing,
[ISSUE_POLICY.md](docs/ISSUE_POLICY.md) for issue handling, and
[PR_POLICY.md](docs/PR_POLICY.md) for pull request requirements.
