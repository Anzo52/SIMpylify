"""SQLite schema definition and ordered migrations.

All SQL identifiers below are internal constants; values are always bound as
parameters. Column order of each record table matches its extractor COLUMNS.
"""

APPLICATION_ID = 0x53494D50  # "SIMP"

SESSION_STATUSES = ("pending", "complete", "partial", "failed")
RESULT_STATUSES = ("pending", "complete", "partial", "failed")
IDENTITY_KINDS = ("iccid", "label")

TEXT, INTEGER, BLOB, JSON = "text", "integer", "blob", "json"

# category -> (table, ((column, kind), ...), extra unique constraint columns)
CATEGORIES = {
    "contacts": ("contacts", (
        ("source_file", TEXT), ("record_number", INTEGER), ("name", TEXT),
        ("telephone_number", TEXT), ("number_type", TEXT), ("extension_record", INTEGER),
        ("raw_record", BLOB), ("decoding_error", TEXT)), ("source_file", "record_number")),
    "multimedia": ("multimedia_objects", (
        ("source_file", TEXT), ("file_id", TEXT), ("record_number", INTEGER), ("tag", TEXT),
        ("decoded_metadata", JSON), ("raw_data", BLOB), ("decoding_error", TEXT)), ()),
    "sms": ("sms", (
        ("source_file", TEXT), ("record_number", INTEGER), ("status", TEXT), ("number", TEXT),
        ("timestamp", TEXT), ("body", TEXT), ("encoding", TEXT), ("raw_pdu", BLOB),
        ("decoding_error", TEXT)), ("source_file", "record_number")),
    "inventory": ("inventory", (
        ("source_file", TEXT), ("file_id", TEXT), ("file_type", TEXT), ("select_status", TEXT),
        ("read_status", TEXT), ("decoding_error", TEXT)), ()),
    "files": ("file_data", (
        ("source_file", TEXT), ("file_id", TEXT), ("file_type", TEXT), ("record_number", INTEGER),
        ("tag", TEXT), ("select_status", TEXT), ("read_status", TEXT), ("raw_data", BLOB),
        ("decoded_data", JSON), ("decoding_error", TEXT)), ()),
}

_SQL_TYPES = {TEXT: "TEXT", INTEGER: "INTEGER", BLOB: "BLOB", JSON: "TEXT"}


def _quoted(values):
    return ", ".join(f"'{value}'" for value in values)


def _record_table(category, table, columns, unique):
    definitions = ",\n    ".join(
        f"{name} {_SQL_TYPES[kind]}{' NOT NULL' if name in unique else ''}"
        for name, kind in columns)
    constraints = "UNIQUE (result_id, position)"
    if unique:
        constraints += f",\n    UNIQUE (result_id, {', '.join(unique)})"
    # Rows may only be added to a pending result of the matching category, and
    # are immutable afterwards: completed history cannot be altered in place.
    return [
        f"""CREATE TABLE {table} (
    id INTEGER PRIMARY KEY,
    result_id INTEGER NOT NULL REFERENCES category_results(id),
    position INTEGER NOT NULL CHECK (position >= 0),
    {definitions},
    {constraints}
) STRICT""",
        f"""CREATE TRIGGER {table}_insert BEFORE INSERT ON {table}
WHEN NOT EXISTS (SELECT 1 FROM category_results
                 WHERE id = NEW.result_id AND status = 'pending' AND category = '{category}')
BEGIN SELECT RAISE(ABORT, 'result is not a pending {category} result'); END""",
    ] + _immutable(table, "stored records are immutable")


def _immutable(table, message, update=True):
    """Reject deletes (and optionally updates) so stored history is append-only."""
    actions = ("UPDATE", "DELETE") if update else ("DELETE",)
    return [f"""CREATE TRIGGER {table}_{action.lower()} BEFORE {action} ON {table}
BEGIN SELECT RAISE(ABORT, '{message}'); END""" for action in actions]


def _version_1():
    record_counts = " ".join(
        f"WHEN '{category}' THEN (SELECT count(*) FROM {table} WHERE result_id = OLD.id)"
        for category, (table, _, _) in CATEGORIES.items()
    )
    statements = [
        """CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    simpylify_version TEXT NOT NULL,
    description TEXT NOT NULL
) STRICT""",
        f"""CREATE TABLE cards (
    id INTEGER PRIMARY KEY,
    identity_kind TEXT NOT NULL CHECK (identity_kind IN ({_quoted(IDENTITY_KINDS)})),
    identity TEXT NOT NULL CHECK (length(trim(identity)) > 0),
    first_seen_at TEXT NOT NULL,
    UNIQUE (identity_kind, identity)
) STRICT""",
        f"""CREATE TABLE sessions (
    id INTEGER PRIMARY KEY,
    uuid TEXT NOT NULL UNIQUE,
    card_id INTEGER NOT NULL REFERENCES cards(id),
    status TEXT NOT NULL CHECK (status IN ({_quoted(SESSION_STATUSES)})),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    simpylify_version TEXT NOT NULL,
    pysim_revision TEXT NOT NULL,
    config TEXT NOT NULL,
    CHECK ((status = 'pending') = (completed_at IS NULL))
) STRICT""",
        "CREATE INDEX sessions_card ON sessions (card_id, started_at)",
        f"""CREATE TABLE category_results (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    category TEXT NOT NULL CHECK (category IN ({_quoted(CATEGORIES)})),
    status TEXT NOT NULL CHECK (status IN ({_quoted(RESULT_STATUSES)})),
    completed_at TEXT,
    record_count INTEGER CHECK (record_count >= 0),
    error_count INTEGER CHECK (error_count >= 0),
    failure TEXT,
    UNIQUE (session_id, category),
    CHECK ((status = 'pending') = (completed_at IS NULL))
) STRICT""",
        *_immutable("cards", "stored cards are immutable"),
        *_immutable("sessions", "sessions cannot be deleted", update=False),
        *_immutable("category_results", "results cannot be deleted", update=False),
        """CREATE TRIGGER sessions_final BEFORE UPDATE ON sessions
WHEN OLD.status != 'pending'
BEGIN SELECT RAISE(ABORT, 'finished sessions are immutable'); END""",
        """CREATE TRIGGER category_results_final BEFORE UPDATE ON category_results
WHEN OLD.status != 'pending'
BEGIN SELECT RAISE(ABORT, 'finished results are immutable'); END""",
        """CREATE TRIGGER sessions_transition BEFORE UPDATE ON sessions
WHEN OLD.status = 'pending' AND (
    NEW.id IS NOT OLD.id OR NEW.uuid IS NOT OLD.uuid OR NEW.card_id IS NOT OLD.card_id OR
    NEW.started_at IS NOT OLD.started_at OR NEW.simpylify_version IS NOT OLD.simpylify_version OR
    NEW.pysim_revision IS NOT OLD.pysim_revision OR NEW.config IS NOT OLD.config OR
    NOT EXISTS (SELECT 1 FROM category_results WHERE session_id = OLD.id) OR
    EXISTS (SELECT 1 FROM category_results WHERE session_id = OLD.id AND status = 'pending') OR
    NEW.status IS NOT CASE
        WHEN NOT EXISTS (SELECT 1 FROM category_results WHERE session_id = OLD.id AND status != 'complete')
            THEN 'complete'
        WHEN NOT EXISTS (SELECT 1 FROM category_results WHERE session_id = OLD.id AND status != 'failed')
            THEN 'failed'
        ELSE 'partial'
    END)
BEGIN SELECT RAISE(ABORT, 'invalid session transition'); END""",
        f"""CREATE TRIGGER category_results_transition BEFORE UPDATE ON category_results
WHEN OLD.status = 'pending' AND (
    NEW.id IS NOT OLD.id OR NEW.session_id IS NOT OLD.session_id OR NEW.category IS NOT OLD.category OR
    NEW.status = 'pending' OR
    NEW.record_count IS NOT (CASE OLD.category {record_counts} END) OR
    NEW.error_count IS NOT (SELECT count(*) FROM extraction_errors WHERE result_id = OLD.id) OR
    (NEW.status = 'complete' AND NEW.error_count != 0) OR
    (NEW.status = 'partial' AND NEW.error_count = 0) OR
    (NEW.status = 'failed' AND NEW.record_count != 0))
BEGIN SELECT RAISE(ABORT, 'invalid result transition'); END""",
        """CREATE TABLE extraction_errors (
    id INTEGER PRIMARY KEY,
    result_id INTEGER NOT NULL REFERENCES category_results(id),
    position INTEGER NOT NULL CHECK (position >= 0),
    message TEXT NOT NULL,
    UNIQUE (result_id, position)
) STRICT""",
        """CREATE TRIGGER extraction_errors_insert BEFORE INSERT ON extraction_errors
WHEN NOT EXISTS (SELECT 1 FROM category_results WHERE id = NEW.result_id AND status = 'pending')
BEGIN SELECT RAISE(ABORT, 'result is not pending'); END""",
        *_immutable("extraction_errors", "stored errors are immutable"),
    ]
    for category, (table, columns, unique) in CATEGORIES.items():
        statements += _record_table(category, table, columns, unique)
    return statements


# Ordered (version, description, statements). Never edit a released entry;
# append a new version instead. Version 1 is generated from CATEGORIES: before
# changing CATEGORIES, freeze version 1 as literal SQL and add a migration.
MIGRATIONS = (
    (1, "initial schema", _version_1()),
    (2, "protect migration history", _immutable("schema_migrations", "migration history is immutable")),
    (3, "protect finished session history", [
        """CREATE TRIGGER category_results_insert BEFORE INSERT ON category_results
WHEN EXISTS (SELECT 1 FROM sessions WHERE id = NEW.session_id AND status != 'pending')
BEGIN SELECT RAISE(ABORT, 'finished sessions are immutable'); END""",
    ]),
    (4, "require pending parent sessions", [
        "DROP TRIGGER category_results_insert",
        """CREATE TRIGGER category_results_insert BEFORE INSERT ON category_results
WHEN NOT EXISTS (SELECT 1 FROM sessions WHERE id = NEW.session_id AND status = 'pending')
BEGIN SELECT RAISE(ABORT, 'finished sessions are immutable'); END""",
        """CREATE TRIGGER category_results_parent_update BEFORE UPDATE ON category_results
WHEN NOT EXISTS (SELECT 1 FROM sessions WHERE id = OLD.session_id AND status = 'pending')
  OR NOT EXISTS (SELECT 1 FROM sessions WHERE id = NEW.session_id AND status = 'pending')
BEGIN SELECT RAISE(ABORT, 'finished sessions are immutable'); END""",
    ]),
)
