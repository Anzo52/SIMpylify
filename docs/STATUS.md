# Project Status

Last audit: 2026-12-16, at `main` commit `7b2d10a` (version 0.1.0).

## Verified

- Test suite: 106 tests pass on Python 3.12 with pySim at the pinned revision
  `eefd288693c4f64a9804105214192306e2fe64fb`. CI runs Python 3.11 and 3.12.
- `simpylify --check-dependencies` passes with the pinned revision.
- Upstream pySim HEAD (`aa5048d`) is one commit ahead; that commit changes
  SAIP code only, not modules SIMpylify imports. Not yet tested by CI.
- pySim source headers are "GPL version 2 or any later version", compatible
  with SIMpylify's GPLv3 license.
- PyPI distribution name `simpylify` was unregistered at audit time (not
  reserved; registration requires maintainer approval).

## Capabilities

Contacts (EF.ADN + EXT1), SMS (DELIVER/SUBMIT), multimedia BER-TLV objects
(EF.MML/EF.MMDF, undecoded), known-profile inventory, generic file extraction,
explicit file paths, ICCID or label card identity, atomic CSV export
with JSON provenance, directory lock, spreadsheet-safe CSV.

CSV and provenance files are replaced atomically individually, not together.
An interruption between publication and the provenance update leaves a pending
attempt; subsequent runs reject it and require inspection and a new directory.

## Known gaps and issues

- Persistence is CSV only; no multi-session history (#6, #7, #8).
- Category-level skip by card ID prevents refreshes and re-extracts empty
  categories (#8).
- Missing multimedia files are errors, unlike inventory/files modes (#12).
- No USIM EF.PBR phonebook support (#13).
- SMS: alphanumeric addresses, shift tables, compressed text, SMSC address,
  concatenation metadata unsupported (#14).
- Explicit `--file-path` values that are also profile paths are read twice (#16).
- `--card-id` spreadsheet-prefix restriction applies only to spreadsheet-safe
  output, not `--raw-csv` (to be revisited with #7).
- PyPI publication blocked by pySim distribution (#18).
- CI does not test Python 3.13+ or the upstream pySim head (#18, #19).

## Hardware validation

Limited: an Alcor Micro AU9540 PC/SC reader on Linux with the cards described
in the README. No hardware was available in the audit environment; no new
hardware results are claimed. See #17.

## Prior work

PR #5 (closed, unmerged) prototyped per-category SQLite tables. Its review
findings informed #6: pending attempts must not block retries, empty
categories must count as complete, journal files need owner-only permissions,
existing tables must not silently coerce types, and unrelated databases must
be rejected.
