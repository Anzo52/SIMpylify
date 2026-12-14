# SIMpylify

SIMpylify is a greenfield Python toolkit for reading selected SIM/USIM files and exporting their contents as CSV. The interfaces and CSV layouts below describe the planned toolkit; it has not been validated against physical SIM hardware.

## Planned architecture and scope

- Requires Python 3.11 or newer. The project will be installed in editable mode, with its test dependencies, using `pip install -e '.[test]'`.
- Uses [`pyscard`](https://pyscard.sourceforge.io/) for PC/SC access. On Linux, install the system PC/SC middleware and the development headers/libraries required to build `pyscard` (for example, the distribution's `pcscd` and `libpcsclite` development packages).
- Integrates with **Osmocom's pySim source checkout**. This is not the unrelated `pySim` package on PyPI. Check out the upstream source, install that checkout's requirements as documented upstream, then expose the checkout on `PYTHONPATH`.
- Card setup and reader access will use pySim's `app.init_card` and `PcscSimLink`.
- Reads are intended to be read-only and do not require a PIN. SIMs and readers can still restrict access to particular files.

The planned legacy SIM paths are `MF/DF.TELECOM/EF.ADN`, `EF.EXT1`, and `EF.SMS`, and `MF/DF.TELECOM/DF.MULTIMEDIA/EF.MML` and `EF.MMDF`. `EF.MML` and `EF.MMDF` are handled as BER-TLV data. USIM phonebook records in PBR are not resolved. SMS support is limited to DELIVER and SUBMIT; raw PDU data is preserved.

## Usage

After installation and pySim setup, select a PC/SC reader by index and choose the export categories:

```sh
python -m simpylify --reader 0 --output DIR --contacts --multimedia --sms
```

The installed `simpylify` command accepts the same options:

```sh
simpylify --reader 0 --output DIR --contacts --multimedia --sms --verbose --overwrite
```

`--verbose` requests more diagnostic output. `--overwrite` permits replacing existing output as applicable. Choose one or more of `--contacts`, `--multimedia`, and `--sms` for the data to export. The output directory is the destination for the category CSV exports.

## Planned CSV schemas

The CSV columns will be:

**Contacts**

```text
source_file,record_number,name,telephone_number,number_type,extension_record,raw_record,decoding_error
```

**Multimedia**

```text
source_file,file_id,record_number,tag,decoded_metadata,raw_data,decoding_error
```

**SMS**

```text
source_file,record_number,status,number,timestamp,body,encoding,raw_pdu,decoding_error
```

`decoding_error` is where a record-level decoding problem will be reported; raw record/data/PDU columns retain the corresponding raw content when available. A file that cannot be read or an output that cannot be written is an operational error, distinct from a record-level decoding error. Use verbose diagnostics when investigating such failures.

## Privacy and limitations

SIM exports may contain names, phone numbers, messages, timestamps, and other personal data. Store the output securely, limit access to it, and remove it when it is no longer needed. Check the target card and applicable policies before reading or exporting its contents.

This project is greenfield and has not been validated with a physical card, reader, or Linux PC/SC setup. Reader availability, permissions, card support, and file access can affect results. No support for USIM PBR phonebook resolution or SMS formats beyond DELIVER and SUBMIT is claimed.

## Tests

Run the test suite with:

```sh
pytest
```
