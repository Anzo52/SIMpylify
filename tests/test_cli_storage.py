"""Hardware-free tests for SQLite-backed CLI extraction."""

from contextlib import contextmanager
import os
import sqlite3
from types import SimpleNamespace

import pytest

from simpylify import cli
from simpylify.card import CardError
from simpylify.extractors import contacts, files, inventory, multimedia, sms
from simpylify.storage import StorageError, open_database
from simpylify.storage.database import Database


ICCID = "8900000000000000001"


@contextmanager
def opened(index):
    yield SimpleNamespace(card_id=lambda: ICCID)


def install_card(monkeypatch):
    monkeypatch.setattr(cli, "open_card", opened)


def test_selected_extraction_records_provenance_and_partial_results(tmp_path, monkeypatch, capsys):
    install_card(monkeypatch)
    monkeypatch.setattr(cli, "pysim_revision", lambda: "a" * 40)
    monkeypatch.setattr(contacts, "extract", lambda card: (
        [{"source_file": "MF/EF.ADN", "record_number": 1, "name": "=Exact text",
          "telephone_number": "+123", "raw_record": "00ff"}], []))
    monkeypatch.setattr(sms, "extract", lambda card: (
        [{"source_file": "MF/EF.SMS", "record_number": 1, "body": "partial"}],
        ["synthetic extraction error"]))
    path = tmp_path / "cards.db"
    assert cli.main(["--database", str(path), "--contacts", "--sms",
                     "--file-path", "MF/6f99", "--reader", "3"]) == 1
    with open_database(path, readonly=True) as db:
        session = db.sessions()[0]
        assert session["status"] == "partial"
        assert session["pysim_revision"] == "a" * 40
        assert session["config"] == '{"file_paths": ["MF/6f99"], "reader": 3}'
        results = {r["category"]: r for r in db.category_results(session["id"])}
        assert results["contacts"]["status"] == "complete"
        assert results["contacts"]["record_count"] == 1
        assert results["sms"]["status"] == "partial"
        assert db.rows(results["contacts"]["id"])[0]["name"] == "=Exact text"
        assert db.rows(results["contacts"]["id"])[0]["raw_record"] == b"\x00\xff"
        assert db.errors(results["sms"]["id"]) == ["synthetic extraction error"]
        assert {r["category"] for r in db.category_results(session["id"])} == {"contacts", "sms", "files"}
    output = capsys.readouterr().out
    assert ICCID not in output
    assert "private" not in output
    assert "Session" in output and "partial" in output


def test_no_arguments_uses_default_database_and_all_modules(tmp_path, monkeypatch):
    install_card(monkeypatch)
    monkeypatch.chdir(tmp_path)
    calls = []
    for module in (contacts, multimedia, sms, inventory, files):
        monkeypatch.setattr(module, "extract", lambda card, _module=module: (calls.append(_module) or [], []))
    assert cli.main([]) == 0
    assert calls == [contacts, multimedia, sms, inventory, files]
    with open_database(tmp_path / "sim-export" / "simpylify.db", readonly=True) as db:
        assert db.sessions()[0]["status"] == "complete"
        assert len(db.category_results(db.sessions()[0]["id"])) == 5


def test_manual_label_is_not_csv_sanitized_in_database(tmp_path, monkeypatch):
    install_card(monkeypatch)
    monkeypatch.setattr(contacts, "extract", lambda card: ([], []))
    path = tmp_path / "labels.db"
    assert cli.main(["--database", str(path), "--contacts", "--card-id", "=card-label"]) == 0
    with open_database(path, readonly=True) as db:
        assert db.cards()[0]["identity"] == "=card-label"
        assert db.cards()[0]["identity_kind"] == "label"
    with pytest.raises(SystemExit) as exc:
        cli.main(["--raw-csv", "--contacts"])
    assert exc.value.code == 2


def test_legacy_csv_workflow_only_when_output_is_explicit(tmp_path, monkeypatch):
    install_card(monkeypatch)
    monkeypatch.setattr(contacts, "extract", lambda card: ([{"name": "=name"}], []))
    out = tmp_path / "csv"
    assert cli.main(["--output", str(out), "--contacts"]) == 0
    assert (out / "contacts.csv").exists()
    assert not (tmp_path / "sim-export" / "simpylify.db").exists()


@pytest.mark.parametrize("mode", ["--database", "--output"])
def test_status_reporting_never_reads_decoder_error_text(tmp_path, monkeypatch, capsys, mode):
    install_card(monkeypatch)
    monkeypatch.setattr(contacts, "extract", lambda card: (
        [{"source_file": "MF/EF.ADN", "record_number": 1,
          "decoding_error": "secret SW=1234"}], []))
    assert cli.main([mode, str(tmp_path / "output"), "--contacts"]) == 0
    output = capsys.readouterr().out
    assert "1234" not in output
    assert "secret" not in output
    assert "error rows: other=1" in output


def test_dry_run_uses_readonly_database_and_fails_if_missing(tmp_path, monkeypatch, capsys):
    def unexpected(index):
        pytest.fail("dry-run must not access the reader")
    monkeypatch.setattr(cli, "open_card", unexpected)
    path = tmp_path / "existing.db"
    with open_database(path) as db:
        session = db.begin_session(ICCID, "iccid", ["contacts"])
        db.store_category(session, "contacts", [])
        db.finish_session(session)
    before = path.read_bytes()
    assert cli.main(["--dry-run", "--database", str(path), "--contacts"]) == 0
    assert path.read_bytes() == before
    output = capsys.readouterr().out
    assert "Database schema valid" in output and "contacts: planned" in output
    missing = tmp_path / "missing.db"
    assert cli.main(["--dry-run", "--database", str(missing), "--contacts"]) == 1
    assert not missing.exists()


def test_dry_run_help_describes_both_modes(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "validate the database" in help_text
    assert "legacy CSVs with --output" in help_text


def test_non_sim_database_is_rejected_without_card_access(tmp_path, monkeypatch):
    def unexpected(index):
        pytest.fail("invalid database must be rejected before card access")
    monkeypatch.setattr(cli, "open_card", unexpected)
    path = tmp_path / "foreign.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
    path.chmod(0o600)
    original = path.read_bytes()
    assert cli.main(["--database", str(path), "--contacts"]) == 1
    assert path.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_insecure_database_rejected_before_card_access_but_dry_run_works(tmp_path, monkeypatch):
    def unexpected(index):
        pytest.fail("insecure database must be rejected before card access")
    monkeypatch.setattr(cli, "open_card", unexpected)
    path = tmp_path / "existing.db"
    open_database(path).close()
    path.chmod(0o644)
    original = path.read_bytes()
    assert cli.main(["--database", str(path), "--contacts"]) == 1
    assert cli.main(["--dry-run", "--database", str(path), "--contacts"]) == 0
    assert path.read_bytes() == original
    assert path.stat().st_mode & 0o777 == 0o644


def test_database_failure_does_not_log_payload_or_identifier(tmp_path, monkeypatch, caplog):
    install_card(monkeypatch)
    monkeypatch.setattr(contacts, "extract", lambda card: ([{"unexpected": "secret payload"}], []))
    with caplog.at_level("ERROR"):
        assert cli.main(["--database", str(tmp_path / "failed.db"), "--contacts", "--verbose"]) == 1
    assert "secret payload" not in caplog.text
    assert ICCID not in caplog.text
    with open_database(tmp_path / "failed.db", readonly=True) as db:
        session = db.sessions()[0]
        assert db.category_results(session["id"])[0]["status"] == "failed"
        assert session["status"] == "failed"


def test_storage_conversion_error_is_reported(tmp_path, monkeypatch, capsys):
    install_card(monkeypatch)
    monkeypatch.setattr(contacts, "extract", lambda card: (
        [{"source_file": "MF/EF.ADN", "record_number": 1,
          "raw_record": "invalid", "decoding_error": "malformed"}], []))
    path = tmp_path / "contacts.db"
    assert cli.main(["--database", str(path), "--contacts"]) == 1
    assert "1 records, 1 errors (status: partial)" in capsys.readouterr().out
    with open_database(path, readonly=True) as db:
        result = db.category_results(db.sessions()[0]["id"])[0]
        assert result["error_count"] == 1


def test_extractor_exception_does_not_block_later_category(tmp_path, monkeypatch, caplog):
    install_card(monkeypatch)

    def broken(card):
        raise RuntimeError("sensitive decoder detail")

    monkeypatch.setattr(contacts, "extract", broken)
    monkeypatch.setattr(sms, "extract", lambda card: (
        [{"source_file": "MF/EF.SMS", "record_number": 1, "body": "stored"}], []))
    path = tmp_path / "partial.db"
    with caplog.at_level("ERROR"):
        assert cli.main(["--database", str(path), "--contacts", "--sms", "--verbose"]) == 1
    assert "sensitive decoder detail" not in caplog.text
    with open_database(path, readonly=True) as db:
        session = db.sessions()[0]
        results = {r["category"]: r for r in db.category_results(session["id"])}
        assert session["status"] == "partial"
        assert results["contacts"]["status"] == "failed"
        assert results["sms"]["status"] == "complete"
        assert db.rows(results["sms"]["id"])[0]["body"] == "stored"


def test_open_card_failure_does_not_create_session(tmp_path, monkeypatch):
    @contextmanager
    def failed(index):
        raise CardError("private card error")
        yield
    monkeypatch.setattr(cli, "open_card", failed)
    path = tmp_path / "failed-card.db"
    assert cli.main(["--database", str(path), "--contacts"]) == 1
    with open_database(path, readonly=True) as db:
        assert db.sessions() == []


def test_session_creation_failure_keeps_storage_diagnostic(tmp_path, monkeypatch, caplog):
    @contextmanager
    def card_context(index):
        try:
            yield SimpleNamespace(card_id=lambda: ICCID)
        except Exception:
            raise CardError("card failure") from None

    def failed(*args, **kwargs):
        raise StorageError("Database is locked by another process; retry later")

    monkeypatch.setattr(cli, "open_card", card_context)
    monkeypatch.setattr(Database, "begin_session", failed)
    with caplog.at_level("ERROR"):
        assert cli.main(["--database", str(tmp_path / "test.db"), "--contacts"]) == 1
    assert "Database is locked" in caplog.text
    assert "card failure" not in caplog.text
