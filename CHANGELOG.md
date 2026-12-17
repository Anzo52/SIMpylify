# Changelog

All notable changes to this project are documented here. Versions follow
[Semantic Versioning](https://semver.org/); no release has been published.

## [Unreleased]

### Added
- `simpylify.storage`: SQLite storage layer with a versioned, normalized
  schema, per-category transactions, and immutable history (#6).
- SQLite is now the default CLI persistence; explicit `--output` preserves
  the legacy direct-to-CSV workflow (#7).
- Roadmap, status, architecture, and agent guidance documentation.

### Changed
- Writable database opens reject existing files with group or other permissions;
  read-only inspection remains available.
- `.gitignore` now excludes databases, journals, `sim-export/`, partial CSVs
  and provenance files.
- Database validation rejects WAL-mode files before read-only or writable opens
  and checks ownership before journal recovery. Malformed contact raw text with
  a decoding error is preserved as UTF-8 bytes alongside an error.
- All new records require a source file, and contact and SMS records also require a
  record number. Existing records are preserved during migration.
- Category results can no longer be inserted into finished sessions.

## [0.1.0] - unreleased

Initial development version: read-only contact, SMS, multimedia, inventory and
generic file extraction with transactional CSV export and provenance.
