# SQLite Database

The CLI uses this database by default. Passing `--output DIR` explicitly
selects the legacy direct-to-CSV compatibility workflow. Database-backed CSV
export (#10) and legacy CSV import (#11) are separate follow-up work.

## Requirements and connection settings

- Python's standard-library `sqlite3`; SQLite 3.37 or newer (STRICT tables).
  Older libraries are rejected before any file is created.
- Every connection enables `foreign_keys`, disables `trusted_schema`, and uses
  `temp_store = MEMORY` so sorting/temporary data is not spilled to files.
- Writers use the default rollback journal (`journal_mode = DELETE`),
  `synchronous = FULL`, and `secure_delete = ON`. WAL is not used: it leaves
  persistent `-wal`/`-shm` sidecar files containing card data, needs shared
  memory, and is unsuitable for network filesystems. Extraction writes are
  short and infrequent, so WAL's concurrency benefits are not needed.
- Busy timeout defaults to 5 seconds. A writer that cannot obtain the lock
  fails with "Database is locked by another process" and changes nothing.
- Read-only access (`readonly=True`) uses SQLite `mode=ro`, never creates a
  file, and never migrates. Both read-only and writable opens reject WAL-mode
  files before SQLite opens them, including with uncheckpointed sidecars.

## Identification, versions, and validation

A SIMpylify database has `PRAGMA application_id = 0x53494D50` ("SIMP") and
`PRAGMA user_version` equal to its schema version. `schema_migrations`
records each applied migration. On open:

- A new or zero-length file is initialized (writers only).
- A database with a different application ID, including any non-empty SQLite
  file created by another program, is rejected unchanged before writable
  SQLite access can recover its journal. Valid SIMpylify rollback journals can
  still be recovered. Persistent settings are applied only after validation.
- A newer schema version is rejected unchanged.
- An older version is migrated in one transaction; a failed migration rolls
  back completely. Read-only opens report that migration is required.
- The complete schema (tables, indexes, triggers, exact SQL) must match the
  schema produced by the migrations, so tampered tables cannot silently
  coerce or drop data.
- Malformed files are reported as "malformed or not a SQLite database".

Released migrations are never edited; changes add a new version. Version 1's
record tables are generated from `schema.CATEGORIES`; before changing a
category's columns, freeze version 1's SQL and add a migration.

## Schema (version 6)

| Table | Purpose |
|-------|---------|
| `cards` | One row per card identity: `identity_kind` (`iccid` or `label`) + `identity`, unique together. The same text as an ICCID and as a label are different cards. |
| `sessions` | One examination: random `uuid`, card, `status`, UTC `started_at`/`completed_at`, `simpylify_version`, best-available `pysim_revision` (`unknown` when unavailable), and `config` JSON (for example reader index or explicit file paths). |
| `category_results` | One row per selected category per session: `status`, `record_count`, `error_count`, payload-free `failure` reason. Unique per session and category. |
| `contacts`, `sms`, `multimedia_objects`, `inventory`, `file_data` | Extracted rows. Columns and order equal the extractor `COLUMNS`. |
| `extraction_errors` | Error descriptions returned by extractors (sensitive; may contain decoder details). |
| `schema_migrations` | Applied schema versions. |

Every record table has `result_id` (foreign key to `category_results`) and
`position` (extraction order, unique per result). Contacts and SMS are also
unique per result by `source_file` + `record_number`. All new rows require
`source_file`, and contacts and SMS also require `record_number`. Insert
triggers enforce these requirements while preserving older rows with missing
identity fields. Records are never identified by name, number, body, or
payload: identical records are legitimate.

### Types

- `INTEGER`: record numbers and extension record IDs.
- `TEXT`: decoded text, identifiers, status words, tags (hex text, as exported
  today), and ISO 8601 timestamps.
- `BLOB`: raw records, PDUs, objects, and file payloads (`raw_record`,
  `raw_pdu`, `raw_data`). Extractor hex text is converted to bytes. An empty
  BLOB means the extractor reported no bytes (check the status and error
  columns); `NULL` means no value was provided. For a contact with a decoding
  error and malformed hex, the original text is stored as UTF-8 bytes
  (using `surrogatepass`) and an extraction error identifies the conversion.
- JSON text: `decoded_data`, `decoded_metadata`, `sessions.config`; validated
  before insertion.

Text is stored exactly. Spreadsheet formula mitigation is a CSV export concern
and is never applied to database values.

## Statuses and transactions

Session status: `pending`, `complete` (every category complete), `partial`
(at least one category partial, or a mix of outcomes), `failed` (every
category failed). Category status: `pending`, `complete`, `partial` (rows
stored but the extractor reported errors), `failed` (nothing stored).
`complete` with `record_count = 0` is a successfully extracted empty category.

1. `begin_session` creates the card (if new), a pending session, and one
   pending result per category in one transaction.
2. Card I/O happens outside any transaction.
3. `store_category` inserts all rows and errors and finalizes the result in
   one `BEGIN IMMEDIATE` transaction. Any failure (unexpected field, wrong
   type, unsupported invalid hex/JSON, constraint, disk full, lock timeout) rolls back
   every row for that category; the result is then marked `failed` when
   possible.
4. `finish_session` marks still-pending categories `failed` ("not completed")
   and records the session status.

Category-level transactions preserve successful categories when a later one
fails, and avoid holding the write lock during slow card reads. Triggers
enforce that rows can only be added to a pending result of the matching
category, that results can only be added or reassigned to a pending session, that stored
cards, rows, and errors cannot be updated or deleted, and that results and
sessions cannot be deleted or changed once finished.
Session finalization also requires at least one category, no pending categories,
and a status consistent with the category outcomes.
The database is append-only: removing data means deleting the database file. Each session adds new rows; earlier sessions are
never modified, so a failed extraction cannot overwrite earlier results.

A process interrupted mid-session leaves the session (and unfinished
categories) `pending`. Categories committed before the interruption remain
durable. Pending sessions never block later sessions; query tools report them
as in progress or interrupted.

Concurrent writers are serialized by SQLite's own locking; each extraction
uses its own session, so a separate directory lock is not required for
database integrity.

## Python usage

```python
from simpylify.storage import open_database

with open_database("sim-export/simpylify.db") as db:
    session = db.begin_session(iccid, "iccid", ["contacts"], pysim_revision="unknown")
    rows, errors = contacts.extract(card)
    db.store_category(session, "contacts", rows, errors)
    db.finish_session(session)

with open_database("sim-export/simpylify.db", readonly=True) as db:
    for stored in db.sessions():
        print(stored["uuid"], stored["status"])
```

`StorageError` messages never include stored values or card identifiers.

## Security

The database is **not encrypted**. It contains ICCIDs/labels, contacts,
messages, and other card data. New files are `0600` and newly created parent
directories `0700`; SQLite creates journals with the database file's
permissions. Writable opens reject existing files with group or other
permissions; they do not change file permissions. Read-only inspection does
not enforce this restriction. Symlinked and
non-regular database paths are refused, and the path's inode is re-checked
after SQLite opens it. A race remains because SQLite opens the path by name;
keep databases in directories that untrusted users cannot write.
`secure_delete` and journal deletion do not guarantee secure erasure on
journaling filesystems, SSDs, snapshots, or backups. See `THREAT_MODEL.md`.
