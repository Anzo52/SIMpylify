# Roadmap

Milestone tracking issue: #21. Items are ordered by technical dependency.
Each item is a focused issue and pull request; no monolithic rewrite.

| # | Issue | Depends on | Notes |
|---|-------|------------|-------|
| 1 | #6 SQLite schema and storage layer | - | Library only; CLI unchanged |
| 2 | #7 SQLite as default extraction persistence (`--database`) | #6 | Defines CSV transition path |
| 3 | #8 Extraction history: skip / retry / snapshot | #7 | Replaces card-ID category skip |
| 4 | #9 Offline inspection (`cards`, `sessions`, `status`) | #7 | Read-only connections |
| 5 | #10 CSV export from stored results | #7, #9 | Reuses `exporters/csv.py` |
| 6 | #11 Legacy CSV import | #6 | Non-destructive, `legacy_import` sessions |
| 7 | #12 Consistent extraction status semantics | #6 | Multimedia missing-file inconsistency |
| 8 | #13 USIM phonebook (EF.PBR) | #12, #6 | |
| 9 | #14 SMS decoding improvements | #12 | Standards/fixture-backed only |
| 10 | #15 Multimedia verification | #12 | |
| 11 | #16 Generic extraction duplicate reads/rows | #7 | |
| 12 | #17 Hardware validation procedure | #7, #10 | Requires maintainer hardware |
| 13 | #18 pySim dependency strategy | - | Can proceed in parallel |
| 14 | #19 Packaging metadata and build validation | #18 | |
| 15 | #20 Release workflow (Trusted Publishing) | #19 | No publication without approval |

## Milestone acceptance criteria

- SQLite is the default persistence mechanism and stores every category.
- Multiple cards and extraction sessions are supported; completed history
  survives later failed extractions.
- Raw binary data is stored as BLOB and round-trips exactly.
- SQLite database and all sidecar files have owner-only (`0600`) permissions.
- Extraction status and provenance are queryable without a card.
- CSV exports can be generated from the database without a reader.
- Existing CSV exports have a documented, non-destructive migration path.
- The complete automated test suite passes, including real upstream pySim
  compatibility tests in CI.
- Documentation matches behavior; hardware validation gaps are explicit.
- Valid sdist and wheel artifacts build; remaining PyPI blockers are listed.

Publication to TestPyPI or PyPI, release tags, and GitHub releases require
separate maintainer approval.

## Known PyPI blockers (see #18)

- Osmocom does not publish pySim on PyPI. The PyPI project named `pySim` is an
  unrelated package and must not be used.
- PyPI rejects direct URL dependencies, so pySim cannot be declared as a
  normal runtime dependency of a published `simpylify` distribution.
- The intended interim procedure is a documented two-step install (pinned
  pySim from Osmocom's repository, then SIMpylify), until upstream provides an
  installable distribution. Vendoring is not planned.
