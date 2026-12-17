# Changelog

All notable changes to this project are documented here. Versions follow
[Semantic Versioning](https://semver.org/); no release has been published.

## [Unreleased]

### Added
- `simpylify.storage`: SQLite storage layer with a versioned, normalized
  schema, per-category transactions, and immutable history (#6). The CLI
  does not use it yet; see `docs/DATABASE.md`.
- Roadmap, status, architecture, and agent guidance documentation.

### Changed
- SQLite rejects category results added or updated under finished sessions.
- SQLite writers treat `:memory:` as a persistent filename.
- SQLite storage reports when a failed category cannot be marked failed.
- SQLite migration history is append-only and validated against the schema version.
- Session handles are rejected when used with a different SQLite database.
- SQLite JSON storage rejects non-finite numbers.
- Writers reject databases that require hot-journal recovery before identity
  can be checked, without modifying the database or journal.
- Writable SQLite opens reject database files with group or other permissions.
- All newly created database parent directories are verified owner-only.
- Contact and SMS storage requires non-null source files and record numbers.
- `.gitignore` now excludes databases, journals, `sim-export/`, partial CSVs
  and provenance files.
- SQLite triggers validate result counts and session outcomes on finalization.

## [0.1.0] - unreleased

Initial development version: read-only contact, SMS, multimedia, inventory and
generic file extraction with transactional CSV export and provenance.
