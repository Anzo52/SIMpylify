"""Hardware-free tests for the SQLite storage layer."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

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
            assert db.connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
            assert db.connection.execute("PRAGMA trusted_schema").fetchone()[0] == 0
            assert db.connection.execute("PRAGMA temp_store").fetchone()[0] == 2
            assert db.connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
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


@pytest.mark.parametrize("name", [":memory:", "./:memory:"])
def test_memory_named_file_persists(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    with open_database(name) as db:
        db.finish_session(db.begin_session("synthetic", "label", ["sms"]))
    with open_database(name, readonly=True) as db:
        assert db.sessions()[0]["status"] == "failed"
    with open_database(name) as db:
        assert db.sessions()[0]["status"] == "failed"


@pytest.mark.parametrize("mode", [0o604, 0o620, 0o640, 0o601, 0o666])
def test_insecure_existing_database_is_rejected_for_writes(path, mode):
    with open_database(path) as db:
        db.finish_session(db.begin_session(ICCID, "iccid", ["sms"]))
    path.chmod(mode)
    original = path.read_bytes()
    with pytest.raises(StorageError, match="owner-only permissions"):
        open_database(path)
    assert path.read_bytes() == original
    assert path.stat().st_mode & 0o777 == mode
    with open_database(path, readonly=True) as db:
        assert db.sessions()[0]["status"] == "failed"
    path.chmod(0o600)
    with open_database(path) as db:
        assert db.sessions()[0]["status"] == "failed"


@pytest.mark.parametrize("mask", [0o000, 0o022, 0o077])
def test_nested_database_directories_are_owner_only(tmp_path, mask):
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    existing.chmod(0o755)
    path = existing / "first" / "second" / "simpylify.db"
    old = os.umask(mask)
    try:
        with open_database(path):
            pass
    finally:
        os.umask(old)
    assert existing.stat().st_mode & 0o777 == 0o755
    assert (existing / "first").stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_insecure_created_database_directory_is_rejected(tmp_path, monkeypatch):
    original_mkdir = Path.mkdir

    def insecure_mkdir(path, *args, **kwargs):
        original_mkdir(path, *args, **kwargs)
        path.chmod(0o755)

    monkeypatch.setattr(Path, "mkdir", insecure_mkdir)
    path = tmp_path / "first" / "second" / "simpylify.db"
    with pytest.raises(StorageError, match="owner-only"):
        open_database(path)
    assert not (tmp_path / "first" / "second").exists()
    assert not path.exists()


def test_foreign_keys_and_strict_types_are_enforced(path):
    with open_database(path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute("INSERT INTO sessions (uuid, card_id, status, started_at, "
                                  "simpylify_version, pysim_revision, config) "
                                  "VALUES ('u', 999, 'pending', 'now', 'v', 'r', '{}')")
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute("INSERT INTO contacts (result_id, position, source_file, record_number) "
                                  "VALUES (?, 0, 'x', 'one')",
                                  (session.results["contacts"],))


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


@pytest.mark.parametrize("config, expected", [
    (None, {}), ({}, {}), ([], []), (False, False), (0, 0), ("", ""),
    ({"enabled": True}, {"enabled": True}),
])
def test_session_configuration_is_preserved(path, config, expected):
    with open_database(path) as db:
        db.begin_session(ICCID, "iccid", ["contacts"], config=config)
        assert db.sessions()[0]["config"] == json.dumps(
            expected, sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_session_configuration_is_rejected(path, value):
    with open_database(path) as db:
        with pytest.raises(StorageError, match="not JSON serializable"):
            db.begin_session(ICCID, "iccid", ["contacts"], config={"nested": [value]})
        assert db.cards() == []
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


@pytest.mark.parametrize("operation", ["store", "fail", "finish"])
def test_foreign_session_cannot_change_colliding_ids(path, tmp_path, operation):
    with open_database(path) as db, open_database(tmp_path / "other.db") as other:
        local = db.begin_session(ICCID, "iccid", ["contacts"])
        foreign = other.begin_session(OTHER_ICCID, "iccid", ["contacts"])
        assert (local.id, local.card_id, local.results) == (
            foreign.id, foreign.card_id, foreign.results)
        with pytest.raises(StorageError, match="Session does not belong"):
            if operation == "store":
                db.store_category(foreign, "contacts", [contact(1)])
            elif operation == "fail":
                db.fail_category(foreign, "contacts", "failure")
            else:
                db.finish_session(foreign)
        assert db.sessions()[0]["status"] == "pending"
        assert db.category_results(local.id)[0]["status"] == "pending"
        assert db.rows(local.results["contacts"]) == []
        assert db.errors(local.results["contacts"]) == []


def test_session_works_across_connections_to_same_database(path):
    with open_database(path) as first, open_database(path) as second:
        session = first.begin_session(ICCID, "iccid", ["contacts", "sms"])
        assert second.store_category(session, "contacts", [contact(1)]) == "complete"
        second.fail_category(session, "sms", "failure")
        assert second.finish_session(session) == "partial"


def test_session_cannot_modify_a_database_copy(path, tmp_path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
    copy = tmp_path / "copy.db"
    shutil.copyfile(path, copy)
    copy.chmod(0o600)
    with open_database(copy) as db:
        with pytest.raises(StorageError, match="Session does not belong"):
            db.finish_session(session)
        assert db.sessions()[0]["status"] == "pending"
        assert db.category_results(session.id)[0]["status"] == "pending"


def test_category_result_must_belong_to_session(path):
    with open_database(path) as db:
        first = db.begin_session(ICCID, "iccid", ["contacts"])
        second = db.begin_session(OTHER_ICCID, "iccid", ["contacts"])
        first.results["contacts"] = second.results["contacts"]
        with pytest.raises(StorageError, match="Category result does not belong"):
            db.store_category(first, "contacts", [contact(1)])
        with pytest.raises(StorageError, match="Category result does not belong"):
            db.fail_category(first, "contacts", "failure")
        assert db.category_results(second.id)[0]["status"] == "pending"
        assert db.rows(second.results["contacts"]) == []


def test_partial_results_keep_rows_and_errors(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        assert db.store_category(session, "contacts", [contact(1, decoding_error="bad")],
                                 ["record 1: bad"]) == "partial"
        result = session.results["contacts"]
        assert db.rows(result)[0]["decoding_error"] == "bad"
        assert db.errors(result) == ["record 1: bad"]


@pytest.mark.parametrize("category", schema.CATEGORIES)
def test_error_only_results_are_failed_and_preserve_errors(path, category):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        assert db.store_category(session, category, iter(()), iter(["error"])) == "failed"
        result = session.results[category]
        stored = db.category_results(session.id)[0]
        assert (stored["status"], stored["record_count"], stored["error_count"]) == ("failed", 0, 1)
        assert db.rows(result) == []
        assert db.errors(result) == ["error"]
        assert db.finish_session(session) == "failed"
        assert db.sessions()[0]["status"] == "failed"


def test_error_only_and_complete_categories_make_partial_session(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        assert db.store_category(session, "contacts", [], ["error"]) == "failed"
        assert db.store_category(session, "sms", []) == "complete"
        assert db.finish_session(session) == "partial"


@pytest.mark.parametrize("category", schema.CATEGORIES)
def test_result_finalization_validates_counts_and_status(path, category):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        result = session.results[category]
        table = schema.CATEGORIES[category][0]
        conn = db.connection
        if category in ("contacts", "sms"):
            conn.execute(f"INSERT INTO {table} (result_id, position, source_file, record_number) "
                         "VALUES (?, 0, 'synthetic', 1)", (result,))
        else:
            conn.execute(f"INSERT INTO {table} (result_id, position) VALUES (?, 0)", (result,))
        conn.execute("INSERT INTO extraction_errors (result_id, position, message) VALUES (?, 0, 'error')",
                     (result,))
        for status, records, errors in (("complete", 0, 0), ("complete", 1, 1),
                                        ("partial", 1, 0), ("partial", 2, 1),
                                        ("partial", 1, None), ("failed", 1, 1)):
            with pytest.raises(sqlite3.IntegrityError, match="invalid result transition"):
                conn.execute("UPDATE category_results SET status = ?, completed_at = 'now', "
                             "record_count = ?, error_count = ? WHERE id = ?",
                             (status, records, errors, result))
        with pytest.raises(sqlite3.IntegrityError, match="invalid result transition"):
            conn.execute("UPDATE category_results SET category = 'sms' WHERE id = ?", (result,))
        conn.execute("UPDATE category_results SET status = 'partial', completed_at = 'now', "
                     "record_count = 1, error_count = 1 WHERE id = ?", (result,))
        assert db.finish_session(session) == "partial"


def test_session_finalization_validates_category_outcomes(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        conn = db.connection
        for status in ("complete", "partial", "failed"):
            with pytest.raises(sqlite3.IntegrityError, match="invalid session transition"):
                conn.execute("UPDATE sessions SET status = ?, completed_at = 'now' WHERE id = ?",
                             (status, session.id))
        with pytest.raises(sqlite3.IntegrityError, match="invalid session transition"):
            conn.execute("UPDATE sessions SET config = '[]' WHERE id = ?", (session.id,))
        db.store_category(session, "contacts", [])
        db.fail_category(session, "sms", "not completed")
        for status in ("complete", "failed"):
            with pytest.raises(sqlite3.IntegrityError, match="invalid session transition"):
                conn.execute("UPDATE sessions SET status = ?, completed_at = 'now' WHERE id = ?",
                             (status, session.id))
        assert db.finish_session(session) == "partial"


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


def test_failed_status_write_is_reported_and_can_be_retried(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.connection.set_authorizer(
            lambda action, table, column, database, trigger:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and
            table == "category_results" else sqlite3.SQLITE_OK)
        try:
            with pytest.raises(StorageError, match="could not record category failure.*pending") as caught:
                db.store_category(session, "contacts",
                                  [contact(1, name="private value"), {"unexpected": "field"}])
        finally:
            db.connection.set_authorizer(None)
        assert "private" not in str(caught.value)
        assert db.rows(session.results["contacts"]) == []
        assert db.category_results(session.id)[0]["status"] == "pending"
        db.fail_category(session, "contacts", "storage failed")
        assert db.category_results(session.id)[0]["status"] == "failed"


def test_locked_category_failure_is_reported_and_can_be_retried(path):
    with open_database(path) as first, open_database(path, timeout=0) as second:
        session = second.begin_session(ICCID, "iccid", ["contacts"])
        first.connection.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(StorageError, match="locked.*could not record category failure.*pending"):
                second.store_category(session, "contacts", [contact(1)])
        finally:
            first.connection.execute("ROLLBACK")
        assert second.rows(session.results["contacts"]) == []
        assert second.category_results(session.id)[0]["status"] == "pending"
        second.fail_category(session, "contacts", "storage failed")
        assert second.category_results(session.id)[0]["status"] == "failed"


@pytest.mark.parametrize("failure", ["rows", "errors", "binding", "error_text"])
def test_unexpected_store_failures_are_reported_and_marked_failed(path, failure):
    def broken(values):
        yield from values
        raise RuntimeError("sensitive exception text")

    class BrokenText:
        def __str__(self):
            raise RuntimeError("sensitive exception text")

    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        rows = [contact(1)]
        errors = []
        if failure == "rows":
            rows = broken(rows)
        elif failure == "errors":
            errors = broken(["error"])
        elif failure == "binding":
            rows.append(contact(2**63))
        else:
            errors = [BrokenText()]

        with pytest.raises(StorageError) as caught:
            db.store_category(session, "contacts", rows, errors)
        assert "sensitive" not in str(caught.value)
        result = session.results["contacts"]
        assert db.rows(result) == []
        assert db.errors(result) == []
        assert db.category_results(session.id)[0]["status"] == "failed"
        assert db.finish_session(session) == "failed"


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
            conn.execute("INSERT INTO contacts (result_id, position, source_file) VALUES (?, 9, 'x')", (result,))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE contacts SET name = 'changed'")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE category_results SET status = 'pending' WHERE id = ?", (result,))
        with pytest.raises(sqlite3.IntegrityError, match="pending sms"):
            conn.execute("INSERT INTO sms (result_id, position, source_file) VALUES (?, 0, 'x')", (result,))
        db.finish_session(session)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE sessions SET status = 'complete' WHERE id = ?", (session.id,))
        assert [r["name"] for r in db.rows(result)] == ["same", "same"]


@pytest.mark.parametrize("category", ["contacts", "sms"])
@pytest.mark.parametrize("field", ["source_file", "record_number"])
@pytest.mark.parametrize("missing", [False, True])
def test_record_identity_fields_are_required(path, category, field, missing):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        row = dict(source_file="x", record_number=1)
        if missing:
            del row[field]
        else:
            row[field] = None
        with pytest.raises(StorageError):
            db.store_category(session, category, [dict(source_file="x", record_number=2), row])
        assert db.rows(session.results[category]) == []
        assert db.category_results(session.id)[0]["status"] == "failed"

        pending = db.begin_session(ICCID, "iccid", [category])
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.connection.execute(
                f"INSERT INTO {category} (result_id, position, source_file, record_number) "
                "VALUES (?, 0, ?, ?)",
                (pending.results[category], row.get("source_file"), row.get("record_number")))


@pytest.mark.parametrize("category", ["contacts", "sms"])
def test_record_identity_uniqueness(path, category):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        row = dict(source_file="x", record_number=1)
        with pytest.raises(StorageError):
            db.store_category(session, category, [row, row])
        assert db.rows(session.results[category]) == []

        session = db.begin_session(ICCID, "iccid", [category])
        rows = [row, dict(source_file="y", record_number=1), dict(source_file="x", record_number=2)]
        assert db.store_category(session, category, rows) == "complete"
        assert len(db.rows(session.results[category])) == 3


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


@pytest.mark.parametrize("category, column", [
    ("files", "decoded_data"), ("multimedia", "decoded_metadata"),
])
@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_column_is_rejected(path, category, column, constant):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        rows = [dict(source_file="x", **{column: '{"value": 1}'}),
                dict(source_file="x", **{column: '{"value": [' + constant + ']} '})]
        with pytest.raises(StorageError):
            db.store_category(session, category, rows)
        assert db.rows(session.results[category]) == []
        assert db.category_results(session.id)[0]["status"] == "failed"


@pytest.mark.parametrize("category, column", [
    ("files", "decoded_data"), ("multimedia", "decoded_metadata"),
])
def test_json_string_containing_non_finite_names_is_preserved(path, category, column):
    value = '{"value": ["NaN", "Infinity", "-Infinity", 1.5]}'
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", [category])
        db.store_category(session, category, [dict(source_file="x", **{column: value})])
        assert db.rows(session.results[category])[0][column] == value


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
        started = time.monotonic()
        with pytest.raises(StorageError, match="locked"):
            second.begin_session(ICCID, "iccid", ["sms"])
        assert time.monotonic() - started < 2.0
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
    next_version = schema.MIGRATIONS[-1][0] + 1
    extra = (next_version, "synthetic test migration", ["CREATE INDEX synthetic_index ON cards (first_seen_at)"])
    monkeypatch.setattr(schema, "MIGRATIONS", schema.MIGRATIONS + (extra,))
    with pytest.raises(StorageError, match="requires migration"):
        open_database(path, readonly=True)
    with open_database(path) as db:
        assert db.schema_version() == next_version
        assert [v for (v,) in db.connection.execute("SELECT version FROM schema_migrations ORDER BY version")] == [
            version for version, _, _ in schema.MIGRATIONS]
    with open_database(path, readonly=True) as db:
        assert db.schema_version() == next_version


@pytest.mark.parametrize("statement", [
    "UPDATE schema_migrations SET description = 'changed' WHERE version = 1",
    "DELETE FROM schema_migrations WHERE version = 1",
    "INSERT OR REPLACE INTO schema_migrations VALUES (1, 'now', 'test', 'changed')",
])
def test_migration_history_is_immutable(path, statement):
    with open_database(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="migration history is immutable"):
            db.connection.execute(statement)


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("change", [
    "DELETE FROM schema_migrations WHERE version = 1",
    "UPDATE schema_migrations SET version = 999 WHERE version = 1",
    "INSERT INTO schema_migrations VALUES (999, 'now', 'test', 'extra')",
    "PRAGMA user_version = 1",
    "PRAGMA user_version = 0",
])
def test_inconsistent_migration_history_is_rejected(path, readonly, change):
    open_database(path).close()
    connection = sqlite3.connect(path)
    for action in ("update", "delete"):
        connection.execute(f"DROP TRIGGER schema_migrations_{action}")
    connection.execute(change)
    for statement in schema.MIGRATIONS[1][2]:
        connection.execute(statement)
    connection.commit()
    connection.close()
    assert "migration history" in unchanged(path, readonly=readonly)


@pytest.mark.parametrize("tamper", [False, True])
def test_version_one_history_is_checked_before_upgrade(path, monkeypatch, tamper):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:1])
    open_database(path).close()
    if tamper:
        connection = sqlite3.connect(path)
        connection.execute("DELETE FROM schema_migrations")
        connection.commit()
        connection.close()
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    if tamper:
        for readonly in (False, True):
            assert "migration history" in unchanged(path, readonly=readonly)
    else:
        with open_database(path) as db:
            assert db.schema_version() == migrations[-1][0]
            assert [v for (v,) in db.connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version")] == [
                    version for version, _, _ in migrations]


def test_version_two_upgrade_protects_finished_session(path, monkeypatch):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:2])
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(session, "contacts", [])
        db.finish_session(session)
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with pytest.raises(StorageError, match="requires migration"):
        open_database(path, readonly=True)
    with open_database(path) as db:
        assert db.schema_version() == migrations[-1][0]
        with pytest.raises(sqlite3.IntegrityError, match="finished sessions are immutable"):
            db.connection.execute("INSERT INTO category_results (session_id, category, status) "
                                  "VALUES (?, 'sms', 'pending')", (session.id,))
        assert len(db.category_results(session.id)) == 1


def test_upgrade_blocks_updates_to_legacy_pending_results_in_finished_sessions(path, monkeypatch):
    migrations = schema.MIGRATIONS
    monkeypatch.setattr(schema, "MIGRATIONS", migrations[:2])
    with open_database(path) as db:
        finished = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(finished, "contacts", [])
        db.finish_session(finished)
        pending = db.begin_session(ICCID, "iccid", ["sms"])
        result_id = db.connection.execute(
            "INSERT INTO category_results (session_id, category, status) "
            "VALUES (?, 'sms', 'pending')", (finished.id,)).lastrowid
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)
    with open_database(path) as db:
        for result, target in ((result_id, finished.id), (result_id, pending.id),
                               (pending.results["sms"], finished.id)):
            with pytest.raises(sqlite3.IntegrityError, match="finished sessions are immutable"):
                db.connection.execute("UPDATE category_results SET session_id = ? WHERE id = ?",
                                      (target, result))
        with pytest.raises(sqlite3.IntegrityError, match="finished sessions are immutable"):
            db.connection.execute(
                "UPDATE category_results SET status = 'complete', completed_at = 'now', "
                "record_count = 0, error_count = 0 WHERE id = ?", (result_id,))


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


def test_history_rows_cannot_be_deleted_or_edited(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["sms", "contacts"])
        db.store_category(session, "sms", [dict(source_file="s", record_number=1)], ["e1"])
        db.finish_session(session)
        conn = db.connection
        for statement in ("DELETE FROM sms", "DELETE FROM extraction_errors",
                          "UPDATE extraction_errors SET message = 'tampered'",
                          "UPDATE cards SET identity = 'other'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
        for table, message in (("category_results", "results cannot be deleted"),
                               ("sessions", "sessions cannot be deleted"),
                               ("cards", "stored cards are immutable")):
            with pytest.raises(sqlite3.IntegrityError, match=message):
                conn.execute(f"DELETE FROM {table}")
        assert len(db.rows(session.results["sms"])) == 1
        assert db.errors(session.results["sms"]) == ["e1"]


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("conflict", ["id", "category"])
def test_finished_empty_result_cannot_be_replaced(path, conflict, finished):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(session, "contacts", [])
        if finished:
            db.finish_session(session)
        result_id = session.results["contacts"]
        original = db.category_results(session.id)
        result_id_to_insert = result_id if conflict == "id" else result_id + 1
        message = "finished sessions are immutable" if finished else "results cannot be deleted"
        with pytest.raises(sqlite3.IntegrityError, match=message):
            db.connection.execute(
                "INSERT OR REPLACE INTO category_results (id, session_id, category, status) "
                "VALUES (?, ?, 'contacts', 'pending')", (result_id_to_insert, session.id))
        assert db.category_results(session.id) == original
        with pytest.raises(sqlite3.IntegrityError, match="result is not a pending contacts result"):
            db.connection.execute("INSERT INTO contacts (result_id, position) VALUES (?, 0)",
                                  (result_id,))

    for readonly in (False, True):
        with open_database(path, readonly=readonly) as db:
            assert db.connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1


@pytest.mark.parametrize("outcome", ["complete", "partial", "failed"])
def test_category_results_cannot_be_added_to_finished_session(path, outcome):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts", "sms"])
        if outcome == "failed":
            db.fail_category(session, "contacts", "error")
        else:
            db.store_category(session, "contacts", [])
        if outcome == "complete":
            db.store_category(session, "sms", [])
        else:
            db.fail_category(session, "sms", "error")
        assert db.finish_session(session) == outcome
        original = db.category_results(session.id)
        with pytest.raises(sqlite3.IntegrityError, match="finished sessions are immutable"):
            db.connection.execute("INSERT INTO category_results (session_id, category, status) "
                                  "VALUES (?, 'inventory', 'pending')", (session.id,))
        assert db.category_results(session.id) == original


def test_category_results_can_be_added_to_pending_session(path):
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.connection.execute("INSERT INTO category_results (session_id, category, status) "
                              "VALUES (?, 'sms', 'pending')", (session.id,))
        assert {result["category"] for result in db.category_results(session.id)} == {"contacts", "sms"}


def test_schema_check_includes_sqlite_like_names(path):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("CREATE TRIGGER sqliteevil AFTER INSERT ON contacts "
                       "BEGIN DELETE FROM contacts WHERE id = NEW.id; END")
    connection.close()
    assert "does not match" in unchanged(path)


@pytest.mark.parametrize("name", ["sqlite_stat1evil", "sqlite_stat1"])
@pytest.mark.parametrize("readonly", [False, True])
def test_schema_check_includes_stat_like_triggers(path, name, readonly):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("CREATE TRIGGER unexpected AFTER INSERT ON contacts "
                       "BEGIN DELETE FROM contacts WHERE id = NEW.id; END")
    connection.execute("PRAGMA writable_schema = ON")
    connection.execute("UPDATE sqlite_schema SET name = ?, sql = replace(sql, 'unexpected', ?) "
                       "WHERE name = 'unexpected'", (name, name))
    connection.commit()
    connection.close()
    assert "does not match" in unchanged(path, readonly=readonly)


def test_schema_check_includes_forged_statistics_table(path):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE unexpected (data TEXT)")
    connection.execute("PRAGMA writable_schema = ON")
    connection.execute("UPDATE sqlite_schema SET name = 'sqlite_stat1', tbl_name = 'sqlite_stat1', "
                       "sql = replace(sql, 'unexpected', 'sqlite_stat1') WHERE name = 'unexpected'")
    connection.commit()
    connection.close()
    assert "does not match" in unchanged(path)


@pytest.mark.parametrize("readonly", [False, True])
def test_schema_check_allows_analyze_statistics(path, readonly):
    open_database(path).close()
    connection = sqlite3.connect(path)
    connection.execute("ANALYZE")
    connection.close()
    with open_database(path, readonly=readonly):
        pass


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


def test_valid_wal_database_switches_to_delete(path):
    open_database(path).close()
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    connection.close()
    with open_database(path) as db:
        assert db.connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_writable_open_rejects_non_delete_journal_mode(path, monkeypatch):
    open_database(path).close()
    real_connect = sqlite3.connect

    class WalConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == "PRAGMA journal_mode = DELETE":
                return super().execute("SELECT 'wal'")
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        return real_connect(*args, factory=WalConnection, **kwargs)

    monkeypatch.setattr(storage_db.sqlite3, "connect", connect)
    with pytest.raises(StorageError, match="DELETE journal mode"):
        open_database(path)


@pytest.mark.parametrize("foreign", [True, False])
def test_hot_journal_is_rejected_without_recovery(tmp_path, foreign):
    path = tmp_path / "hot.db"
    if foreign:
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE other (x)")
        connection.close()
        path.chmod(0o600)
    else:
        open_database(path).close()
    script = ("import os, sqlite3\n"
              f"c = sqlite3.connect({str(path)!r}, isolation_level=None)\n"
              "c.execute('PRAGMA cache_size = 10')\n"
              "c.execute('BEGIN IMMEDIATE')\n"
              "c.execute('CREATE TABLE scratch (x)')\n"
              "c.executemany('INSERT INTO scratch VALUES (?)', [('x' * 4000,)] * 200)\n"
              "os._exit(0)\n")
    subprocess.run([sys.executable, "-c", script], check=True)
    journal = Path(str(path) + "-journal")
    original, journal_original = path.read_bytes(), journal.read_bytes()
    assert journal_original[:8] == bytes.fromhex("d9d505f920a163d7")
    with pytest.raises(StorageError):
        open_database(path)
    assert path.read_bytes() == original
    assert journal.read_bytes() == journal_original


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
