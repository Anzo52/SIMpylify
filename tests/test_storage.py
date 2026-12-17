"""Hardware-free tests for the SQLite storage layer."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from simpylify.extractors import contacts, files, inventory, multimedia, sms
from simpylify.storage import StorageError, open_database
from simpylify.storage import database as storage_db
from simpylify.storage import schema

ICCID = "8900000000000000001"
OTHER_ICCID = "8900000000000000002"
SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "export" / "simpylify.db"


def contact(number, **values):
    return dict(source_file="MF/DF.TELECOM/EF.ADN", record_number=number, raw_record="00ff", **values)


def test_category_columns_match_extractor_schemas():
    modules = {"contacts": contacts, "multimedia": multimedia, "sms": sms,
               "inventory": inventory, "files": files}
    assert set(schema.CATEGORIES) == set(modules)
    for name, module in modules.items():
        assert tuple(column for column, _ in schema.CATEGORIES[name][1]) == module.COLUMNS


def test_new_database_is_initialized_owner_only(path):
    old = os.umask(0o022)
    try:
        with open_database(path) as db:
            assert db.schema_version() == schema.MIGRATIONS[-1][0]
            assert db.connection.execute("PRAGMA application_id").fetchone()[0] == schema.APPLICATION_ID
            assert db.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert db.connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert db.connection.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert db.connection.execute("PRAGMA secure_delete").fetchone()[0] == 1
            migrations = db.connection.execute("SELECT version, description FROM schema_migrations").fetchall()
            assert migrations == [(version, description) for version, description, _ in schema.MIGRATIONS]
            # The rollback journal exists only during a write and must not be more permissive.
            db.connection.execute("BEGIN IMMEDIATE")
            db.connection.execute("INSERT INTO cards (identity_kind, identity, first_seen_at) "
                                  "VALUES ('label', 'x', 'now')")
            journal = Path(str(path) + "-journal")
            assert journal.exists()
            assert journal.stat().st_mode & 0o777 == 0o600
            db.connection.execute("ROLLBACK")
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not Path(str(path) + "-journal").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o601, 0o644, 0o666])
def test_insecure_existing_database_rejected_for_writes_but_readable(path, mode):
    with open_database(path) as db:
        db.finish_session(db.begin_session(ICCID, "iccid", ["sms"]))
    path.chmod(mode)
    original = path.read_bytes()

    with pytest.raises(StorageError, match="permissions"):
        open_database(path)
    assert path.read_bytes() == original
    assert path.stat().st_mode & 0o777 == mode
    assert not Path(str(path) + "-journal").exists()
    with open_database(path, readonly=True) as db:
        assert db.sessions()[0]["status"] == "failed"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("contents", [b"", b"foreign database"])
def test_insecure_uninitialized_or_foreign_file_is_unchanged(tmp_path, contents):
    path = tmp_path / "existing.db"
    path.write_bytes(contents)
    path.chmod(0o644)
    with pytest.raises(StorageError, match="permissions"):
        open_database(path)
    assert path.read_bytes() == contents
    assert path.stat().st_mode & 0o777 == 0o644
    assert not Path(str(path) + "-journal").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_permissions_rechecked_after_sqlite_opens(path, monkeypatch):
    open_database(path).close()
    original = path.read_bytes()
    real_connect = sqlite3.connect

    def permissive_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        path.chmod(0o644)
        return connection

    monkeypatch.setattr(storage_db.sqlite3, "connect", permissive_connect)
    with pytest.raises(StorageError, match="permissions"):
        open_database(path)
    assert path.read_bytes() == original
    assert not Path(str(path) + "-journal").exists()


def test_foreign_keys_and_strict_types_are_enforced(path):
    with open_database(path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute("INSERT INTO sessions (uuid, card_id, status, started_at, "
                                  "simpylify_version, pysim_revision, config) "
                                  "VALUES ('u', 999, 'pending', 'now', 'v', 'r', '{}')")
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute("INSERT INTO contacts (result_id, position, record_number) VALUES (?, 0, 'one')",
                                  (session.results["contacts"],))


@pytest.mark.parametrize("readonly", [False, True])
def test_connection_pragmas(path, readonly):
    with open_database(path):
        pass
    with open_database(path, readonly=readonly) as db:
        assert db.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
        assert db.connection.execute("PRAGMA trusted_schema").fetchone()[0] == 0
        assert db.connection.execute("PRAGMA temp_store").fetchone()[0] == 2


def test_card_identity_multiple_cards_and_sessions(path):
    with open_database(path) as db:
        first = db.begin_session(ICCID, "iccid", ["contacts"])
        again = db.begin_session(ICCID, "iccid", ["contacts"])
        label = db.begin_session(ICCID, "label", ["contacts"])
        other = db.begin_session(OTHER_ICCID, "iccid", ["sms"])
        assert first.card_id == again.card_id
        assert len({first.card_id, label.card_id, other.card_id}) == 3
        assert first.uuid != again.uuid
        assert [s["id"] for s in db.sessions(first.card_id)] == [first.id, again.id]
        assert [(c["identity_kind"], c["identity"]) for c in db.cards()] == [
            ("iccid", ICCID), ("label", ICCID), ("iccid", OTHER_ICCID)]


@pytest.mark.parametrize("identity, kind", [
    ("", "label"), ("   ", "label"), ("12345", "iccid"), ("89000000000000000x1", "iccid"),
    (ICCID, "imsi")])
def test_invalid_identity_is_rejected(path, identity, kind):
    with open_database(path) as db:
        with pytest.raises(StorageError):
            db.begin_session(identity, kind, ["contacts"])
        assert db.cards() == []


def test_invalid_category_selection_is_rejected(path):
    with open_database(path) as db:
        for categories in ([], ["contacts", "unknown"]):
            with pytest.raises(StorageError):
                db.begin_session(ICCID, "iccid", categories)
        assert db.sessions() == []


def test_session_statuses_and_empty_category(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms", "multimedia"],
                                   config={"file_paths": []}, pysim_revision="a" * 40)
        assert db.store_category(session, "contacts", [contact(1, name="synthetic")]) == "complete"
        assert db.store_category(session, "sms", []) == "complete"
        db.fail_category(session, "multimedia", "CardError")
        assert db.finish_session(session) == "partial"
        results = {r["category"]: r for r in db.category_results(session.id)}
        assert results["contacts"]["record_count"] == 1
        assert (results["sms"]["status"], results["sms"]["record_count"]) == ("complete", 0)
        assert (results["multimedia"]["status"], results["multimedia"]["failure"]) == ("failed", "CardError")
        stored = db.sessions()[0]
        assert stored["pysim_revision"] == "a" * 40
        assert json.loads(stored["config"]) == {"file_paths": []}
        assert stored["completed_at"] is not None

        complete = db.begin_session(ICCID, "iccid", ["sms"])
        db.store_category(complete, "sms", [])
        assert db.finish_session(complete) == "complete"
        failed = db.begin_session(ICCID, "iccid", ["sms"])
        assert db.finish_session(failed) == "failed"
        assert db.category_results(failed.id)[0]["failure"] == "not completed"


@pytest.mark.parametrize("outcomes, expected", [
    (("pending",), None),
    (("complete", "pending"), None),
    (("failed", "pending"), None),
    (("partial", "pending"), None),
    (("complete",), "complete"),
    (("complete", "complete"), "complete"),
    (("failed",), "failed"),
    (("failed", "failed"), "failed"),
    (("partial",), "partial"),
    (("partial", "partial"), "partial"),
    (("complete", "failed"), "partial"),
    (("complete", "partial"), "partial"),
    (("failed", "partial"), "partial"),
])
def test_direct_session_finalization_matches_results(path, outcomes, expected):
    with open_database(path) as db:
        categories = ("contacts", "sms")[:len(outcomes)]
        session = db.begin_session(ICCID, "iccid", categories)
        for category, outcome in zip(categories, outcomes):
            if outcome == "failed":
                db.fail_category(session, category, "failed")
            elif outcome != "pending":
                db.store_category(session, category, [], ["error"] if outcome == "partial" else [])
        for status in {"complete", "partial", "failed"} - {expected}:
            with pytest.raises(sqlite3.IntegrityError, match="session status"):
                db.connection.execute("UPDATE sessions SET status = ?, completed_at = 'now' WHERE id = ?",
                                      (status, session.id))
        if expected is not None:
            db.connection.execute("UPDATE sessions SET status = ?, completed_at = 'now' WHERE id = ?",
                                  (expected, session.id))
        assert db.sessions()[0]["status"] == (expected or "pending")


def test_direct_session_finalization_requires_category(path):
    with open_database(path) as db:
        db.begin_session(ICCID, "iccid", ["sms"])
        db.connection.execute(
            "INSERT INTO sessions (uuid, card_id, status, started_at, simpylify_version, "
            "pysim_revision, config) VALUES ('empty', 1, 'pending', 'now', 'v', 'r', '{}')")
        with pytest.raises(sqlite3.IntegrityError, match="session status"):
            db.connection.execute("UPDATE sessions SET status = 'partial', completed_at = 'now' "
                                  "WHERE uuid = 'empty'")


def test_session_finalization_migration(path, monkeypatch):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:3])
    with open_database(path) as db:
        finished = db.begin_session(ICCID, "iccid", ["sms"])
        db.store_category(finished, "sms", [])
        db.finish_session(finished)
        pending = db.begin_session(ICCID, "iccid", ["contacts"])
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        assert [session["status"] for session in db.sessions()] == ["complete", "pending"]
        with pytest.raises(sqlite3.IntegrityError, match="session status"):
            db.connection.execute("UPDATE sessions SET status = 'complete', completed_at = 'now' WHERE id = ?",
                                  (pending.id,))
        assert db.finish_session(pending) == "failed"


def test_partial_results_keep_rows_and_errors(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        assert db.store_category(session, "contacts", [contact(1, decoding_error="bad")],
                                 ["record 1: bad"]) == "partial"
        result = session.results["contacts"]
        assert db.rows(result)[0]["decoding_error"] == "bad"
        assert db.errors(result) == ["record 1: bad"]


@pytest.mark.parametrize("bad_row", [
    {"unexpected": "field"},
    dict(source_file="x", record_number="1"),
    dict(source_file="x", record_number=True),
    dict(source_file="x", record_number=1, raw_record="zz"),
])
def test_failed_store_rolls_back_and_preserves_history(path, bad_row):
    with open_database(path) as db:
        first = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(first, "contacts", [contact(1, name="kept")])
        db.finish_session(first)
        second = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(StorageError) as caught:
            db.store_category(second, "contacts", [contact(1, name="private value"), bad_row])
        assert "private" not in str(caught.value)
        assert db.connection.execute("SELECT count(*) FROM contacts").fetchone()[0] == 1
        assert db.category_results(second.id)[0]["status"] == "failed"
        assert db.finish_session(second) == "failed"
        assert db.rows(first.results["contacts"])[0]["name"] == "kept"


@pytest.mark.parametrize("failing_input", ["rows", "errors"])
@pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
def test_failing_iterables_roll_back_and_mark_category_failed(path, failing_input, error_type):
    def failing_iterable(first):
        yield first
        raise error_type("private iterator details")

    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        rows = [contact(1)]
        errors = ["synthetic error"]
        if failing_input == "rows":
            rows = failing_iterable(rows[0])
        else:
            errors = failing_iterable(errors[0])
        with pytest.raises(StorageError) as caught:
            db.store_category(session, "contacts", rows, errors)
        assert "private" not in str(caught.value)
        result = db.category_results(session.id)[0]
        assert (result["status"], result["failure"], result["record_count"], result["error_count"]) == (
            "failed", "storage failed", 0, 0)
        assert db.rows(session.results["contacts"]) == []
        assert db.errors(session.results["contacts"]) == []
        assert not db.connection.in_transaction
        assert db.store_category(session, "sms", []) == "complete"


def test_duplicates_and_changes_to_finished_results_are_rejected(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        with pytest.raises(StorageError):
            db.store_category(session, "contacts", [contact(1), contact(1)])
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        db.store_category(session, "contacts", [contact(1, name="same"), contact(2, name="same")])
        with pytest.raises(StorageError):
            db.store_category(session, "contacts", [contact(3)])
        result = session.results["contacts"]
        conn = db.connection
        with pytest.raises(sqlite3.IntegrityError, match="pending"):
            conn.execute("INSERT INTO contacts (result_id, position, source_file, record_number) "
                         "VALUES (?, 9, 'x', 9)", (result,))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE contacts SET name = 'changed'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE category_results SET status = 'pending' WHERE id = ?", (result,))
        with pytest.raises(sqlite3.IntegrityError, match="pending sms"):
            conn.execute("INSERT INTO sms (result_id, position, source_file, record_number) "
                         "VALUES (?, 0, 'x', 1)", (result,))
        db.finish_session(session)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE sessions SET status = 'complete' WHERE id = ?", (session.id,))
        assert [r["name"] for r in db.rows(result)] == ["same", "same"]


@pytest.mark.parametrize("status", ["complete", "partial", "failed"])
@pytest.mark.parametrize("migrate", [False, True])
def test_category_results_require_pending_session(path, monkeypatch, status, migrate):
    migrations = schema.MIGRATIONS
    if migrate:
        monkeypatch.setattr(schema, "MIGRATIONS", migrations[:-1])
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        if status == "failed":
            db.fail_category(session, "contacts", "synthetic failure")
        else:
            db.store_category(session, "contacts", [], ["synthetic error"] if status == "partial" else [])
        db.finish_session(session)
        original_results = db.category_results(session.id)

    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        assert db.sessions()[0]["status"] == status
        assert db.category_results(session.id) == original_results
        for result_status in ("pending", "complete"):
            with pytest.raises(sqlite3.IntegrityError, match="session is not pending"):
                db.connection.execute(
                    "INSERT INTO category_results (session_id, category, status, completed_at) "
                    "VALUES (?, 'sms', ?, ?)",
                    (session.id, result_status, None if result_status == "pending" else "now"))
        assert db.category_results(session.id) == original_results
        pending = db.begin_session(ICCID, "iccid", ["contacts"])
        db.connection.execute(
            "INSERT INTO category_results (session_id, category, status) VALUES (?, 'sms', 'pending')",
            (pending.id,))


@pytest.mark.parametrize("migrate", [False, True])
def test_pending_result_cannot_be_moved_to_finished_session(path, monkeypatch, migrate):
    migrations = schema.MIGRATIONS
    if migrate:
        monkeypatch.setattr(schema, "MIGRATIONS", migrations[:-1])
    with open_database(path) as db:
        finished = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(finished, "contacts", [])
        db.finish_session(finished)
        pending = db.begin_session(ICCID, "iccid", ["sms"])
        before = db.category_results(finished.id)

    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="session is not pending"):
            db.connection.execute("UPDATE category_results SET session_id = ? WHERE id = ?",
                                  (finished.id, pending.results["sms"]))
        assert db.category_results(finished.id) == before
        assert db.store_category(pending, "sms", []) == "complete"
        assert db.finish_session(pending) == "complete"


def test_replacing_cards_cannot_change_finished_session_identity(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(session, "contacts", [])
        db.finish_session(session)

    with open_database(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.connection.execute(
                "INSERT OR REPLACE INTO cards (id, identity_kind, identity, first_seen_at) "
                "VALUES (?, 'iccid', ?, 'now')", (session.card_id, OTHER_ICCID))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.connection.execute(
                "INSERT OR REPLACE INTO cards (identity_kind, identity, first_seen_at) "
                "VALUES ('iccid', ?, 'now')", (ICCID,))
        assert db.cards()[0]["identity"] == ICCID
        assert db.sessions()[0]["card_id"] == session.card_id


def test_values_round_trip_exactly(path):
    raw = bytes(range(256)) * 256
    text = "=SUM(A1)'); DROP TABLE cards; -- \u00e9\u4e2d\U0001f600\x00"
    decoded = json.dumps({"text": "\u1234" * 65535}, ensure_ascii=True)
    with open_database(path) as db:
        session = db.begin_session("label'; DROP TABLE cards; --", "label", ["files", "sms"])
        db.store_category(session, "files", [
            dict(source_file="MF/EF.X", record_number=None, tag="", raw_data=raw.hex(), decoded_data=decoded),
            dict(source_file="MF/EF.Y", raw_data=b"\x00\x01", read_status="9000"),
            dict(source_file="MF/EF.Z", raw_data=""),
        ])
        db.store_category(session, "sms", [dict(source_file="s", record_number=1, body=text, number="+1")])
        stored = db.rows(session.results["files"])
        assert stored[0]["raw_data"] == raw and stored[0]["decoded_data"] == decoded
        assert stored[0]["record_number"] is None and stored[0]["tag"] == ""
        assert stored[1]["raw_data"] == b"\x00\x01"
        assert stored[2]["raw_data"] == b""
        assert db.rows(session.results["sms"])[0]["body"] == text
        assert db.connection.execute("SELECT typeof(raw_data) FROM file_data LIMIT 1").fetchone()[0] == "blob"
        assert db.cards()[0]["identity"] == "label'; DROP TABLE cards; --"


def test_invalid_json_is_rejected(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["files"])
        with pytest.raises(StorageError):
            db.store_category(session, "files", [dict(source_file="x", decoded_data="{not json")])


def test_pending_session_does_not_block_new_sessions(path):
    script = ("import os\nfrom simpylify.storage import open_database\n"
              f"db = open_database({str(path)!r})\n"
              f"s = db.begin_session({ICCID!r}, 'iccid', ['contacts', 'sms'])\n"
              "db.store_category(s, 'contacts', [dict(source_file='a', record_number=1)])\n"
              "os._exit(3)\n")
    result = subprocess.run([sys.executable, "-c", script], env=dict(os.environ, PYTHONPATH=SRC))
    assert result.returncode == 3
    with open_database(path) as db:
        interrupted = db.sessions()[0]
        assert interrupted["status"] == "pending"
        statuses = {r["category"]: r["status"] for r in db.category_results(interrupted["id"])}
        assert statuses == {"contacts": "complete", "sms": "pending"}
        session = db.begin_session(ICCID, "iccid", ["sms"])
        db.store_category(session, "sms", [])
        assert db.finish_session(session) == "complete"


def test_concurrent_writer_waits_then_reports_lock(path):
    with open_database(path) as first, open_database(path, timeout=0.1) as second:
        first.connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError, match="locked"):
            second.begin_session(ICCID, "iccid", ["sms"])
        first.connection.execute("COMMIT")
        session = second.begin_session(ICCID, "iccid", ["sms"])
    # Another process holds the write lock briefly; a writer with a timeout waits.
    script = ("import sqlite3, sys, time\n"
              f"c = sqlite3.connect({str(path)!r}, isolation_level=None)\n"
              "c.execute('BEGIN IMMEDIATE'); print('locked', flush=True)\n"
              "time.sleep(0.5); c.execute('COMMIT')\n")
    holder = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with open_database(path, timeout=10) as third:
            assert third.begin_session(ICCID, "iccid", ["sms"]).id > session.id
    finally:
        holder.wait(timeout=10)
    assert holder.returncode == 0


def test_disk_full_rolls_back_category(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["files"])
        pages = db.connection.execute("PRAGMA page_count").fetchone()[0]
        db.connection.execute(f"PRAGMA max_page_count = {pages + 1}")
        with pytest.raises(StorageError, match="full"):
            db.store_category(session, "files", [dict(source_file="x", raw_data="ab" * 65535)])
        assert db.connection.execute("SELECT count(*) FROM file_data").fetchone()[0] == 0


def test_readonly_open_never_creates_or_writes(path, tmp_path):
    with pytest.raises(StorageError, match="does not exist"):
        open_database(path, readonly=True)
    assert not path.parent.exists()
    empty = tmp_path / "empty.db"
    empty.touch()
    with pytest.raises(StorageError, match="not been initialized"):
        open_database(empty, readonly=True)
    assert empty.stat().st_size == 0
    with open_database(path) as db:
        db.finish_session(db.begin_session(ICCID, "iccid", ["sms"]))
    with open_database(path, readonly=True) as db:
        assert db.sessions()[0]["status"] == "failed"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.connection.execute("INSERT INTO cards (identity_kind, identity, first_seen_at) "
                                  "VALUES ('label', 'x', 'now')")
        with pytest.raises(StorageError, match="read-only"):
            db.begin_session(OTHER_ICCID, "iccid", ["sms"])


def unchanged(path, readonly=False):
    original = path.read_bytes()
    with pytest.raises(StorageError) as caught:
        open_database(path, readonly=readonly)
    assert path.read_bytes() == original
    return str(caught.value)


@pytest.mark.parametrize("readonly", [False, True])
def test_unrelated_databases_are_rejected_unchanged(tmp_path, readonly):
    for name, statement in (("table", "CREATE TABLE contacts (name TEXT)"),
                            ("view", "CREATE VIEW v AS SELECT 1")):
        path = tmp_path / (name + ".db")
        connection = sqlite3.connect(path)
        connection.execute(statement)
        connection.close()
        path.chmod(0o600)
        assert "not a SIMpylify database" in unchanged(path, readonly)
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database" * 100)
    garbage.chmod(0o600)
    assert "not a SQLite database" in unchanged(garbage, readonly)


def test_newer_or_tampered_schema_is_rejected(path):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    assert "newer" in unchanged(path)
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA user_version = {schema.MIGRATIONS[-1][0]}")
    connection.execute("DROP TRIGGER contacts_update")
    connection.close()
    assert "does not match" in unchanged(path)
    assert "does not match" in unchanged(path, readonly=True)


def test_symlink_and_non_regular_paths_are_rejected(path, tmp_path):
    target = tmp_path / "target.db"
    target.write_bytes(b"")
    link = tmp_path / "link.db"
    link.symlink_to(target)
    for readonly in (False, True):
        with pytest.raises(StorageError):
            open_database(link, readonly=readonly)
    assert target.read_bytes() == b""
    with pytest.raises(StorageError):
        open_database(tmp_path)
    fifo = tmp_path / "fifo.db"
    os.mkfifo(fifo)
    with pytest.raises(StorageError, match="regular file"):
        open_database(fifo)


def test_migrations_apply_in_order_and_readonly_requires_migration(path, monkeypatch):
    open_database(path).close()
    version = schema.MIGRATIONS[-1][0] + 1
    extra = (version, "synthetic test migration", ["CREATE INDEX synthetic_index ON cards (first_seen_at)"])
    monkeypatch.setattr(schema, "MIGRATIONS", schema.MIGRATIONS + (extra,))
    with pytest.raises(StorageError, match="requires migration"):
        open_database(path, readonly=True)
    with open_database(path) as db:
        assert db.schema_version() == version
        assert [v for (v,) in db.connection.execute("SELECT version FROM schema_migrations ORDER BY version")] == list(range(1, version + 1))
    with open_database(path, readonly=True) as db:
        assert db.schema_version() == version


def test_failed_migration_leaves_database_unchanged(path, monkeypatch):
    open_database(path).close()
    original = path.read_bytes()
    broken = (schema.MIGRATIONS[-1][0] + 1, "broken",
              ["CREATE INDEX ok_index ON cards (first_seen_at)", "CREATE TABLE cards (x)"])
    monkeypatch.setattr(schema, "MIGRATIONS", schema.MIGRATIONS + (broken,))
    with pytest.raises(StorageError):
        open_database(path)
    assert path.read_bytes() == original


def test_old_sqlite_is_rejected(path, monkeypatch):
    monkeypatch.setattr(storage_db.sqlite3, "sqlite_version_info", (3, 31, 1))
    with pytest.raises(StorageError, match="3.37"):
        open_database(path)
    assert not path.exists()


def test_storage_does_not_log_values(path, caplog):
    with caplog.at_level("DEBUG"), open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(session, "contacts", [contact(1, name="private name")], ["private error"])
        db.finish_session(session)
    assert "private" not in caplog.text and ICCID not in caplog.text


def test_extractor_rows_are_stored_without_extractor_changes(path):
    class Decoder:
        def decode_record_hex(self, raw, number):
            return {"alpha_id": "Synthetic", "len_of_bcd": 2, "dialing_nr": "1",
                    "ton_npi": {"type_of_number": "unknown"}, "ext1_record_id": 255}

    class Card:
        def records(self, path):
            yield 1, "53" + "ff" * 13, Decoder(), None
            yield 2, "", Decoder(), "security status not satisfied"

    rows, errors = contacts.extract(Card())
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        assert db.store_category(session, "contacts", rows, errors) == "partial"
        stored = db.rows(session.results["contacts"])
    assert stored[0]["raw_record"] == bytes.fromhex("53" + "ff" * 13)
    assert (stored[0]["name"], stored[0]["telephone_number"]) == ("Synthetic", "1")
    assert stored[1]["raw_record"] == b"" and stored[1]["decoding_error"]


@pytest.mark.parametrize("raw", ["invalid", "5", "\u00ff"])
def test_malformed_contact_raw_value_and_later_records_are_preserved(path, raw):
    class Decoder:
        def decode_record_hex(self, raw, number):
            return {"alpha_id": "Synthetic"}

    class Card:
        def records(self, path):
            yield 1, raw, Decoder(), None
            yield 2, "0000", Decoder(), None

    rows, errors = contacts.extract(Card())
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        assert db.store_category(session, "contacts", rows, errors) == "partial"
        result = session.results["contacts"]
        stored = db.rows(result)
        assert stored[0]["raw_record"] == raw.encode("utf-8")
        assert stored[0]["decoding_error"]
        assert stored[1]["raw_record"] == b"\x00\x00"
        assert stored[1]["name"] == "Synthetic"
        assert len(db.errors(result)) == 2
        assert db.category_results(session.id)[0]["record_count"] == 2
    assert rows[0]["raw_record"] == raw


def test_history_rows_cannot_be_deleted_or_edited(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["sms", "contacts"])
        db.store_category(session, "sms", [dict(source_file="s", record_number=1)], ["e1"])
        db.finish_session(session)
        conn = db.connection
        for statement in ("DELETE FROM sms", "DELETE FROM extraction_errors",
                          "UPDATE extraction_errors SET message = 'tampered'",
                          "DELETE FROM category_results", "DELETE FROM sessions",
                          "DELETE FROM cards", "UPDATE cards SET identity = 'other'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
        assert len(db.rows(session.results["sms"])) == 1
        assert db.errors(session.results["sms"]) == ["e1"]


def test_schema_check_includes_sqlite_like_names(path):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("CREATE TRIGGER sqliteevil AFTER INSERT ON contacts "
                       "BEGIN DELETE FROM contacts WHERE id = NEW.id; END")
    connection.close()
    assert "does not match" in unchanged(path)


def test_foreign_wal_database_keeps_journal_mode(tmp_path):
    path = tmp_path / "wal.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE other (x)")
    connection.close()
    path.chmod(0o600)
    with pytest.raises(StorageError, match="not a SIMpylify database"):
        open_database(path)
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    connection.close()


def test_interrupted_foreign_wal_is_rejected_without_changes(tmp_path):
    path = tmp_path / "foreign.db"
    script = ("import os, sqlite3, sys\n"
              "c = sqlite3.connect(sys.argv[1])\n"
              "c.execute('PRAGMA journal_mode = WAL')\n"
              "c.execute('CREATE TABLE other (x)')\n"
              "c.execute('INSERT INTO other VALUES (1)')\n"
              "c.commit()\n"
              "os._exit(0)\n")
    subprocess.run([sys.executable, "-c", script, str(path)], check=True)
    path.chmod(0o600)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert path.name + "-wal" in before and path.name + "-shm" in before
    with pytest.raises(StorageError):
        open_database(path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_owned_wal_is_rejected_before_writable_open(path):
    open_database(path).close()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    before = path.read_bytes()
    with pytest.raises(StorageError, match="WAL"):
        open_database(path)
    assert path.read_bytes() == before
    assert not Path(str(path) + "-wal").exists()
    assert not Path(str(path) + "-shm").exists()


@pytest.mark.parametrize("owned", [False, True])
def test_hot_journal_only_recovers_owned_database(tmp_path, owned):
    path = tmp_path / "journal.db"
    if owned:
        open_database(path).close()
    else:
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE other (value TEXT)")
        path.chmod(0o600)
    script = ("import os, sqlite3, sys\n"
              "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
              "c.execute('PRAGMA cache_size = 5')\n"
              "c.execute('BEGIN IMMEDIATE')\n"
              "sql = sys.argv[2]\n"
              "for i in range(500): c.execute(sql, (str(i) + 'x' * 1000,))\n"
              "os._exit(0)\n")
    sql = ("INSERT INTO cards (identity_kind, identity, first_seen_at) VALUES ('label', ?, 'now')"
           if owned else "INSERT INTO other VALUES (?)")
    subprocess.run([sys.executable, "-c", script, str(path), sql], check=True)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    journal = before[path.name + "-journal"]
    assert journal[:8] == bytes.fromhex("d9d505f920a163d7")
    if owned:
        with open_database(path) as db:
            assert db.cards() == []
        assert not Path(str(path) + "-journal").exists()
    else:
        with pytest.raises(StorageError, match="not a SIMpylify database"):
            open_database(path)
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_creation_does_not_require_hard_links(path, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError("hard links are unavailable")

    monkeypatch.setattr(os, "link", unsupported)
    with open_database(path) as db:
        assert db.schema_version() == schema.MIGRATIONS[-1][0]
    assert path.stat().st_mode & 0o777 == 0o600


def test_path_replaced_while_sqlite_opens_is_rejected(path, tmp_path, monkeypatch):
    target = tmp_path / "target.db"
    target.write_bytes(b"")
    real_connect = sqlite3.connect

    def swapping_connect(*args, **kwargs):
        path.unlink()
        path.symlink_to(target)
        return real_connect(*args, **kwargs)

    path.parent.mkdir()
    monkeypatch.setattr(storage_db.sqlite3, "connect", swapping_connect)
    with pytest.raises(StorageError, match="changed"):
        open_database(path)
    assert target.read_bytes() == b""


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-wide record locks")
def test_opening_another_connection_preserves_existing_write_lock(path):
    with open_database(path) as first:
        first.connection.execute("BEGIN IMMEDIATE")
        with open_database(path, readonly=True):
            pass
        with pytest.raises(StorageError, match="locked"):
            open_database(path, timeout=0)
        script = ("import sqlite3, sys\n"
                  "c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
                  "try: c.execute('BEGIN IMMEDIATE')\n"
                  "except sqlite3.OperationalError: sys.exit(1)\n")
        assert subprocess.run([sys.executable, "-c", script, str(path)]).returncode == 1
        first.connection.execute("ROLLBACK")
        assert subprocess.run([sys.executable, "-c", script, str(path)]).returncode == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-wide record locks")
def test_first_creation_serializes_opens_before_descriptor_close(path, monkeypatch):
    closing = threading.Event()
    allow_close = threading.Event()
    second_attempt = threading.Event()
    second_locked = threading.Event()
    release_transaction = threading.Event()
    os_open = os.open
    close = os.close
    check_path = storage_db._check_database_path
    created_fd = None

    def visible_open(*args, **kwargs):
        nonlocal created_fd
        created_fd = os_open(*args, **kwargs)
        return created_fd

    def paused_close(fd):
        if fd == created_fd and not closing.is_set():
            closing.set()
            if not allow_close.wait(10):
                raise TimeoutError("Timed out waiting to close creation descriptor")
        close(fd)

    def observed_check(path, readonly):
        if threading.current_thread().name.startswith("second"):
            second_attempt.set()
        return check_path(path, readonly)

    def hold_transaction():
        with open_database(path, timeout=10) as db:
            db.connection.execute("BEGIN IMMEDIATE")
            second_locked.set()
            if not release_transaction.wait(10):
                raise TimeoutError("Timed out waiting to release transaction")
            db.connection.execute("ROLLBACK")

    monkeypatch.setattr(storage_db.os, "open", visible_open)
    monkeypatch.setattr(storage_db.os, "close", paused_close)
    monkeypatch.setattr(storage_db, "_check_database_path", observed_check)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="first") as first_pool, \
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="second") as second_pool:
        first = first_pool.submit(lambda: open_database(path, timeout=10).close())
        try:
            assert closing.wait(10)
            second = second_pool.submit(hold_transaction)
            assert second_attempt.wait(10)
            assert not second_locked.wait(0.2)
            allow_close.set()
            assert second_locked.wait(10)
            script = ("import sqlite3, sys\n"
                      "c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
                      "try: c.execute('BEGIN IMMEDIATE')\n"
                      "except sqlite3.OperationalError: sys.exit(1)\n")
            assert subprocess.run([sys.executable, "-c", script, str(path)]).returncode == 1
        finally:
            allow_close.set()
            release_transaction.set()
        first.result(timeout=10)
        second.result(timeout=10)


def test_nested_directories_are_private_and_concurrent_creation_is_tolerated(tmp_path, monkeypatch):
    path = tmp_path / "a" / "b" / "database.db"
    mkdir = Path.mkdir

    def concurrent_mkdir(directory, *args, **kwargs):
        if not directory.exists():
            mkdir(directory, mode=0o700)
        return mkdir(directory, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", concurrent_mkdir)
    old = os.umask(0)
    try:
        open_database(path).close()
    finally:
        os.umask(old)
    assert (tmp_path / "a").stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("with_wal", [False, True])
def test_readonly_wal_validation_has_no_side_effects(tmp_path, with_wal):
    path = tmp_path / "wal.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("CREATE TABLE foreign_table (x)")
    connection.commit()
    if not with_wal:
        connection.close()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    try:
        with pytest.raises(StorageError, match="WAL"):
            open_database(path, readonly=True)
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    finally:
        if with_wal:
            connection.close()


@pytest.mark.parametrize("category", ["contacts", "sms"])
@pytest.mark.parametrize("row", [{}, {"source_file": "x"}, {"record_number": 1}])
def test_record_identity_required(path, category, row):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        with pytest.raises(StorageError):
            db.store_category(session, category, [row])
        assert db.category_results(session.id)[0]["status"] == "failed"
        assert db.rows(session.results[category]) == []


def test_integer_overflow_marks_category_failed(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(StorageError, match="OverflowError"):
            db.store_category(session, "contacts", [contact(1 << 64)])
        assert db.category_results(session.id)[0]["status"] == "failed"


@pytest.mark.parametrize("readonly", [False, True])
def test_nonempty_schemaless_database_is_rejected_in_both_modes(tmp_path, readonly):
    path = tmp_path / "empty-schema.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE example (x)")
        db.execute("DROP TABLE example")
    path.chmod(0o600)
    assert "not a SIMpylify database" in unchanged(path, readonly)


def test_memory_name_is_a_persistent_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with open_database(":memory:") as db:
        db.finish_session(db.begin_session(ICCID, "iccid", ["sms"]))
    with open_database(":memory:", readonly=True) as db:
        assert db.sessions()[0]["status"] == "failed"


def test_nonempty_schemaless_database_is_rejected(tmp_path):
    path = tmp_path / "foreign.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE other (x)")
        conn.execute("DROP TABLE other")
    path.chmod(0o600)
    assert path.stat().st_size > 0
    assert "not a SIMpylify database" in unchanged(path)


def test_integer_overflow_rolls_back_and_marks_category_failed(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(StorageError, match="OverflowError"):
            db.store_category(session, "contacts", [contact(1), contact(2**63)])
        assert db.rows(session.results["contacts"]) == []
        assert db.category_results(session.id)[0]["status"] == "failed"


@pytest.mark.parametrize("category", ["contacts", "sms"])
@pytest.mark.parametrize("row", [{}, {"source_file": "x"}, {"record_number": 1},
                                {"source_file": None, "record_number": 1},
                                {"source_file": "x", "record_number": None}])
def test_missing_record_identity_is_rejected(path, category, row):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        with pytest.raises(StorageError):
            db.store_category(session, category, [row])
        assert db.rows(session.results[category]) == []
        assert db.category_results(session.id)[0]["status"] == "failed"


def test_identity_migration_preserves_existing_rows(path, monkeypatch):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:1])
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.connection.execute("INSERT INTO contacts (result_id, position, source_file) VALUES (?, 0, 'x')",
                              (session.results["contacts"],))
        db.finish_session(session)
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        assert db.rows(session.results["contacts"])[0]["record_number"] is None
        next_session = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(sqlite3.IntegrityError, match="identity"):
            db.connection.execute("INSERT INTO contacts (result_id, position, source_file) VALUES (?, 0, 'x')",
                                  (next_session.results["contacts"],))
def test_nested_directories_are_private(tmp_path):
    path = tmp_path / "one" / "two" / "db"
    old = os.umask(0)
    try:
        open_database(path).close()
    finally:
        os.umask(old)
    assert (tmp_path / "one").stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_concurrent_directory_creation_is_tolerated(path, monkeypatch):
    original = Path.mkdir

    def concurrent_mkdir(directory, *args, **kwargs):
        original(directory, mode=0o700)
        return original(directory, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", concurrent_mkdir)
    open_database(path).close()
    assert path.is_file()


def test_identity_migration_preserves_missing_source(path):
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    for statement in schema.MIGRATIONS[0][2]:
        conn.execute(statement)
    conn.execute(f"PRAGMA application_id = {schema.APPLICATION_ID}")
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO schema_migrations VALUES (1, 'now', 'v', 'initial schema')")
    conn.execute("INSERT INTO cards VALUES (1, 'label', 'synthetic', 'now')")
    conn.execute("INSERT INTO sessions VALUES (1, 'uuid', 1, 'pending', 'now', NULL, 'v', 'r', '{}')")
    conn.execute("INSERT INTO category_results (id, session_id, category, status) "
                 "VALUES (1, 1, 'contacts', 'pending')")
    conn.execute("INSERT INTO contacts (result_id, position) VALUES (1, 0)")
    conn.commit()
    conn.close()
    path.chmod(0o600)
    with open_database(path) as db:
        assert db.schema_version() == schema.MIGRATIONS[-1][0]
        assert db.rows(1)[0]["source_file"] is None
        with pytest.raises(sqlite3.IntegrityError, match="identity"):
            db.connection.execute("INSERT INTO contacts (result_id, position) VALUES (1, 1)")


@pytest.mark.parametrize("category", schema.CATEGORIES)
@pytest.mark.parametrize("missing", [{}, {"source_file": None}])
def test_source_file_required_for_all_categories(path, category, missing):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        valid = {"source_file": "synthetic"}
        if category in ("contacts", "sms"):
            valid["record_number"] = 1
        with pytest.raises(StorageError):
            db.store_category(session, category, [valid, missing])
        assert db.rows(session.results[category]) == []
        assert db.category_results(session.id)[0]["status"] == "failed"


@pytest.mark.parametrize("category", schema.CATEGORIES)
def test_source_migration_preserves_history_and_rejects_new_nulls(path, monkeypatch, category):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:2])
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        table = schema.CATEGORIES[category][0]
        if category not in ("contacts", "sms"):
            db.connection.execute(f"INSERT INTO {table} (result_id, position) VALUES (?, 0)",
                                  (session.results[category],))
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        if category not in ("contacts", "sms"):
            assert db.rows(session.results[category])[0]["source_file"] is None
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute(f"INSERT INTO {table} (result_id, position) VALUES (?, 1)",
                                  (session.results[category],))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process locks")
def test_opening_second_connection_preserves_first_connection_lock(path):
    with open_database(path) as first:
        first.connection.execute("BEGIN IMMEDIATE")
        with open_database(path, readonly=True):
            script = ("import sqlite3, sys\n"
                      "c = sqlite3.connect(sys.argv[1], timeout=0.1, isolation_level=None)\n"
                      "try:\n c.execute('BEGIN IMMEDIATE')\n"
                      "except sqlite3.OperationalError:\n sys.exit(0)\n"
                      "sys.exit(1)\n")
            result = subprocess.run([sys.executable, "-c", script, str(path)])
            assert result.returncode == 0
        first.connection.execute("ROLLBACK")
