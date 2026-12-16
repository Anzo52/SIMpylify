# Architecture

```
cli.py ──> card.py (only pySim/pyscard interface, read-only)
   │          └─ PySimCard: records(), objects(), files(), file_data(), select_path()
   ├─> extractors/{contacts,sms,multimedia,inventory,files}.py
   │          extract(card[, paths]) -> (rows: list[dict], errors: list[str])
   │          COLUMNS: output schema (excluding card_id)
   └─> exporters/csv.py, exporters/provenance.py
              atomic CSV staging/commit, JSON attempt state, directory lock

storage/ (default CLI persistence; see DATABASE.md)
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

SQLite is the authoritative store (`storage/` package, #6, integrated by #7).
The CLI's explicit `--output` option retains direct-to-CSV compatibility;
database-backed CSV export is tracked by #10. Extractors remain independent of
persistence; a mapping layer converts their rows to typed database columns.
See `docs/ROADMAP.md`.
