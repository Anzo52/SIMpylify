"""Hardware-free tests for the SQLite export backend."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from simpylify import cli
from simpylify.exporters.provenance import ExportStateError
from simpylify.exporters.sqlite import open_store
from simpylify.extractors import contacts, files, inventory, multimedia, sms


@contextmanager
def opened(index):
    yield SimpleNamespace(card_id=lambda: "card-a")


class SQLiteExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "exports.sqlite"
        self.args = ["--format", "sqlite", "--output", str(self.database), "--contacts"]

    def run_cli(self, extractor):
        with patch.object(cli, "open_card", opened), \
                patch.object(cli, "pysim_revision", return_value="b" * 40), \
                patch.object(contacts, "extract", extractor), redirect_stdout(StringIO()):
            return cli.main(self.args)

    def query(self, statement, params=()):
        with sqlite3.connect(self.database) as connection:
            return connection.execute(statement, params).fetchall()

    def test_sqlite_cli_writes_default_safe_data_and_skips_duplicate_card(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "=formula", "record_number": 4}], [])), 0)
        self.assertEqual(self.run_cli(lambda card: self.fail("duplicate card should be skipped")), 0)
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)
        row = self.query('SELECT card_id, name, record_number FROM contacts')
        self.assertEqual(row, [("card-a", "=formula", 4)])
        attempts = self.query(
            "SELECT status, mode, pysim_revision FROM _simpylify_attempts WHERE category='contacts'")
        self.assertEqual(attempts, [("complete", "sqlite", "b" * 40)])

    def test_sqlite_failed_rows_use_separate_table_then_retry(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "partial"}], ["read error"])), 1)
        partial_table = self.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'contacts_partial_%'")[0][0]
        self.assertTrue(partial_table.startswith("contacts_partial_"))
        self.assertEqual(self.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='contacts'"), [])
        self.assertEqual(self.query(
            "SELECT status, partial_table FROM _simpylify_attempts"),
            [("failed", partial_table)])
        self.assertEqual(self.run_cli(lambda card: ([{"name": "complete"}], [])), 0)
        self.assertEqual(self.query("SELECT name FROM contacts"), [("complete",)])

    def test_sqlite_dry_run_does_not_create_database(self):
        args = ["--format", "sqlite", "--output", str(self.database),
                "--contacts", "--dry-run"]
        with redirect_stdout(StringIO()):
            self.assertEqual(cli.main(args), 0)
        self.assertFalse(self.database.exists())

    def test_sqlite_all_creates_each_category_table(self):
        extractors = (contacts, multimedia, sms, inventory, files)
        args = ["--format", "sqlite", "--output", str(self.database), "--all"]
        with ExitStack() as stack:
            stack.enter_context(patch.object(cli, "open_card", opened))
            stack.enter_context(patch.object(cli, "pysim_revision", return_value="b" * 40))
            for module in extractors:
                stack.enter_context(patch.object(module, "extract", lambda card: ([], [])))
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.main(args), 0)
        tables = {row[0] for row in self.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"contacts", "multimedia", "sms", "inventory", "files"} <= tables)
        self.assertEqual(self.query(
            "SELECT count(DISTINCT category) FROM _simpylify_attempts"), [(5,)])

    def test_sqlite_dry_run_opens_existing_database_read_only(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "first"}], [])), 0)
        before = self.database.stat().st_mtime_ns
        args = ["--format", "sqlite", "--output", str(self.database),
                "--contacts", "--dry-run"]
        with redirect_stdout(StringIO()):
            self.assertEqual(cli.main(args), 0)
        self.assertEqual(self.database.stat().st_mtime_ns, before)

    def test_sqlite_refuses_non_simpylify_database(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.execute("PRAGMA journal_mode=WAL")
        self.database.chmod(0o640)
        with self.assertLogs(level="ERROR") as logs:
            self.assertEqual(self.run_cli(lambda card: ([], [])), 1)
        self.assertIn("not a SIMpylify database", "\n".join(logs.output))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o640)

    def test_sqlite_refuses_schema_mismatch_and_keeps_database(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "first"}], [])), 0)
        with sqlite3.connect(self.database) as connection:
            connection.execute("DROP TABLE contacts")
            connection.execute("CREATE TABLE contacts (card_id TEXT, wrong TEXT)")
        with self.assertLogs(level="ERROR") as logs:
            self.assertEqual(self.run_cli(lambda card: ([], [])), 1)
        self.assertIn("incompatible schema", "\n".join(logs.output))

    def test_sqlite_serializes_structured_values_as_json(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": {"text": "é", "raw": b"\x01"}}], [])), 0)
        value = self.query("SELECT name FROM contacts")[0][0]
        self.assertEqual(json.loads(value), {"raw": "01", "text": "é"})

    def test_sqlite_lock_is_per_database(self):
        other_db = Path(self.temp.name) / "other.sqlite"
        other_args = ["--format", "sqlite", "--output", str(other_db), "--contacts", "--dry-run"]
        with redirect_stdout(StringIO()):
            self.assertEqual(cli.main(other_args), 0)

    def test_open_store_rejects_directory_or_symlink(self):
        directory = Path(self.temp.name) / "directory"
        directory.mkdir()
        with self.assertRaises(ExportStateError):
            with open_store(directory, {"contacts": contacts.COLUMNS}, create=False):
                pass
        target = self.database.with_name("target.sqlite")
        target.touch()
        link = self.database.with_name("link.sqlite")
        link.symlink_to(target)
        with self.assertRaises(ExportStateError):
            with open_store(link, {"contacts": contacts.COLUMNS}, create=True):
                pass


if __name__ == "__main__":
    unittest.main()
