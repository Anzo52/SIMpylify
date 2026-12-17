# Architecture

```
cli.py ──> card.py (pySim runtime and pyscard reader interface, read-only)
   │          └─ PySimCard: records(), objects(), files(), file_data(), select_path()
   ├─> extractors/{contacts,sms,multimedia,inventory,files}.py
   │          extract(card) -> (rows: list[dict], errors: list[str])
   │          files.extract(card, paths=()) -> (rows: list[dict], errors: list[str])
   │          COLUMNS: output schema (excluding card_id)
   │          files.py ──> pySim.filesystem
   │          sms.py ──> pySim.sms
   └─> exporters/csv.py, exporters/provenance.py
              atomic CSV staging/commit, JSON attempt state, directory lock

storage/ (not yet used by the CLI; see DATABASE.md)
   schema.py    versioned migrations, category table definitions
   database.py  open/validate/migrate, sessions, per-category transactions
```

## Principles

- Card access is read-only; no PIN entry, authentication, or write commands.
- `card.py` owns pySim's stateful selection. Consume each iterator before
  selecting another file.
- Extractors are independently importable and do not depend on persistence.
  Rows carry raw data as lowercase hex strings and decoded fields as text.
- Logs contain counts and exception types, never payloads or identifiers.
- Partial results are preserved; failures are reported, never hidden.

## Planned changes

SQLite becomes the authoritative store (`storage/` package added in #6; CLI
integration in #7) and CSV
becomes an export generated from the database (#10). Extractors remain
unchanged by the persistence migration; a mapping layer converts row values to
typed database columns. See `docs/ROADMAP.md`.
The database and all SQLite sidecar files must have owner-only (`0600`)
permissions.
