# SQLite Database

Status: the storage layer (`simpylify.storage`) exists and is tested. The CLI
does not use it yet; the default extraction will switch to SQLite in #7.
CSV export from the database (#10) and legacy CSV import (#11) follow.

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
  file, and never migrates.

## Identification, versions, and validation

A SIMpylify database has `PRAGMA application_id = 0x53494D50` ("SIMP") and
`PRAGMA user_version` equal to its schema version. `schema_migrations`
records each applied migration. On open:

- A new or zero-length file is initialized (writers only).
- A database with a different application ID, including any non-empty SQLite
  file created by another program, is rejected unchanged. Persistent settings
  such as the journal mode are applied only after validation.
- Before a writer opens the database, its identity is checked read-only.
  If SQLite requires hot-journal recovery to inspect it, the open fails without
  modifying the database or journal, including for SIMpylify databases.
- A newer schema version is rejected unchanged.
- An older version is migrated in one transaction; a failed migration rolls
  back completely. Read-only opens report that migration is required.
- Migration records are append-only, and their versions must match the applied
  schema version before and after migration.
- The complete schema (tables, indexes, triggers, exact SQL) must match the
  schema produced by the migrations, so tampered tables cannot silently
  coerce or drop data.
- Malformed files are reported as "malformed or not a SQLite database".

Released migrations are never edited; changes add a new version. Version 1's
record tables are generated from `schema.CATEGORIES`; before changing a
category's columns, freeze version 1's SQL and add a migration.

## Schema (version 4)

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
unique per result by `source_file` + `record_number`; both fields are required
and cannot be `NULL`. Records are never identified by name, number, body, or
payload: identical records are legitimate.

### Types

- `INTEGER`: record numbers and extension record IDs.
- `TEXT`: decoded text, identifiers, status words, tags (hex text, as exported
  today), and ISO 8601 timestamps.
- `BLOB`: raw records, PDUs, objects, and file payloads (`raw_record`,
  `raw_pdu`, `raw_data`). Extractor hex text is converted to bytes. An empty
  BLOB means the extractor reported no bytes (check the status and error
  columns); `NULL` means no value was provided.
- JSON text: `decoded_data`, `decoded_metadata`, `sessions.config`; validated
  before insertion. Non-finite numbers (`NaN` and infinities) are rejected.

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
   type, invalid hex/JSON, constraint, disk full, lock timeout) rolls back
   every row for that category; the result is then marked `failed` when
   possible. If that follow-up write also fails, `StorageError` reports that
   the result may still be pending. Once the database is writable, check the
   result and retry `fail_category` for a pending result, or use
   `finish_session` to fail all unfinished categories.
4. `finish_session` marks still-pending categories `failed` ("not completed")
   and records the session status.

Session handles can be used by another connection to the same database file,
but are rejected by other database files.

Category-level transactions preserve successful categories when a later one
fails, and avoid holding the write lock during slow card reads. Triggers
enforce that rows can only be added to a pending result of the matching
category, that results can only be added to pending sessions, that stored
cards, rows, and errors cannot be updated or deleted,
and that results and sessions cannot be deleted or changed once finished.
Category results can only be inserted or updated under pending sessions.
Finalizing a result requires counts matching its stored rows and errors;
finalizing a session requires all categories to be finished and its status to
match their outcomes. Other session and result fields cannot be changed during
finalization.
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
messages, and other card data. New files are `0600` and every newly created
parent directory is verified owner-only (at most `0700`); SQLite creates
journals with the database file's permissions. Writable opens reject files
with group or other permissions; existing permissions are not changed.
Read-only opens do not enforce this restriction. Symlinked and
non-regular database paths are refused, and the path's inode is re-checked
after SQLite opens it. A narrow race remains because SQLite opens the path by
name; keep databases in directories that untrusted users cannot write.
`secure_delete` and journal deletion do not guarantee secure erasure on
journaling filesystems, SSDs, snapshots, or backups. See `THREAT_MODEL.md`.
