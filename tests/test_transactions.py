"""Hardware-free tests for export transactions and provenance."""

import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from simpylify import cli
from simpylify.exporters.csv import CSVSchemaError, contains_card_id, validate_csv, write_csv
from simpylify.exporters.provenance import output_lock, pysim_revision
from simpylify.extractors import contacts


@contextmanager
def opened(index):
    yield SimpleNamespace(card_id=lambda: "private-card-id")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        self.args = ["--contacts", "--output", str(self.output)]

    def run_cli(self, extractor, args=None):
        with patch.object(cli, "open_card", opened), \
                patch.object(cli, "pysim_revision", return_value="a" * 40), \
                patch.object(contacts, "extract", extractor), redirect_stdout(io.StringIO()):
            return cli.main(args or self.args)

    def state(self):
        return json.loads((self.output / ".simpylify-contacts.json").read_text())

    def test_partial_is_separate_and_retry_commits(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "private name"}], ["error"])), 1)
        self.assertFalse((self.output / "contacts.csv").exists())
        partial = list(self.output.glob("contacts.partial-*.csv"))
        self.assertEqual(len(partial), 1)
        self.assertEqual(partial[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_cli(lambda card: ([{"name": "complete"}], [])), 0)
        with (self.output / "contacts.csv").open(newline="", encoding="utf-8") as stream:
            self.assertEqual([row["name"] for row in csv.DictReader(stream)], ["complete"])
        calls = []
        self.assertEqual(self.run_cli(lambda card: (calls.append(True) or [], [])), 0)
        self.assertFalse(calls)
        state = self.state()
        self.assertEqual([a["status"] for a in state["attempts"]], ["failed", "complete"])
        self.assertEqual(state["attempts"][0]["pysim_revision"], "a" * 40)
        self.assertEqual(state["attempts"][0]["mode"], "spreadsheet-safe")
        serialized = json.dumps(state)
        self.assertNotIn("private-card-id", serialized)
        self.assertNotIn("private name", serialized)
        self.assertEqual((self.output / ".simpylify-contacts.json").stat().st_mode & 0o777, 0o600)

    def test_failed_second_card_does_not_change_completed_csv(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "first"}], [])), 0)
        path = self.output / "contacts.csv"
        original = path.read_bytes()

        @contextmanager
        def another_card(index):
            yield SimpleNamespace(card_id=lambda: "another-card")

        with patch.object(cli, "open_card", another_card), \
                patch.object(cli, "pysim_revision", return_value="unknown"), \
                patch.object(contacts, "extract", return_value=([{"name": "partial"}], ["error"])), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(self.args + ["--raw-csv"]), 1)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual([a["mode"] for a in self.state()["attempts"]], ["spreadsheet-safe", "raw"])

    def test_interrupted_commit_fails_closed(self):
        with patch.object(cli, "save_state", side_effect=OSError("interrupted")):
            self.assertEqual(self.run_cli(lambda card: ([{"name": "result"}], [])), 1)
        self.assertTrue((self.output / "contacts.csv").exists())
        self.assertEqual(self.state()["attempts"][-1]["status"], "pending")
        calls = []
        self.assertEqual(self.run_cli(lambda card: (calls.append(True) or [], [])), 1)
        self.assertFalse(calls)

    def test_extractor_exception_is_recorded_failed_and_can_retry(self):
        def broken(card):
            raise RuntimeError("private message")

        with self.assertLogs(level="ERROR") as logs:
            self.assertEqual(self.run_cli(broken), 1)
        self.assertNotIn("private message", "\n".join(logs.output))
        self.assertEqual(self.state()["attempts"][-1]["status"], "failed")
        self.assertFalse((self.output / "contacts.csv").exists())
        self.assertEqual(self.run_cli(lambda card: ([{"name": "complete"}], [])), 0)
        self.assertEqual([a["status"] for a in self.state()["attempts"]], ["failed", "complete"])

    def test_serialization_failure_preserves_csv_and_can_retry(self):
        self.assertEqual(self.run_cli(lambda card: ([{"name": "first"}], [])), 0)
        path = self.output / "contacts.csv"
        original = path.read_bytes()

        @contextmanager
        def another_card(index):
            yield SimpleNamespace(card_id=lambda: "another-card")

        with patch.object(cli, "open_card", another_card), \
                patch.object(cli, "pysim_revision", return_value="unknown"), \
                patch.object(contacts, "extract", return_value=([{"unexpected": "field"}], [])), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(self.args), 1)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.state()["attempts"][-1]["status"], "failed")
        with patch.object(cli, "open_card", another_card), \
                patch.object(cli, "pysim_revision", return_value="unknown"), \
                patch.object(contacts, "extract", return_value=([{"name": "second"}], [])), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(self.args), 0)
        with path.open(newline="", encoding="utf-8") as stream:
            self.assertEqual([row["name"] for row in csv.DictReader(stream)], ["first", "second"])

    def test_legacy_csv_rejected_without_modification(self):
        path = self.output / "contacts.csv"
        write_csv(path, ("card_id", *contacts.COLUMNS), [{"card_id": "private-card-id"}])
        original = path.read_bytes()
        self.assertEqual(self.run_cli(lambda card: ([], [])), 1)
        self.assertEqual(path.read_bytes(), original)

    def test_atomic_write_leaves_original_on_serialization_error(self):
        path = self.output / "contacts.csv"
        columns = ("card_id", *contacts.COLUMNS)
        write_csv(path, columns, [{"card_id": "first", "name": "original"}])
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            write_csv(path, columns, [{"card_id": "second"}, {"unexpected": "field"}])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.output.glob(".simpylify-csv-*")), [])

    def test_fifo_is_rejected_without_blocking(self):
        path = self.output / "contacts.csv"
        os.mkfifo(path)
        with self.assertRaises(CSVSchemaError):
            validate_csv(path, ("card_id",))

    def test_existing_symlink_is_not_followed(self):
        target = self.output / "other.csv"
        target.write_text("unchanged", encoding="utf-8")
        path = self.output / "contacts.csv"
        path.symlink_to(target)
        with self.assertRaises(OSError):
            write_csv(path, ("card_id",), [{"card_id": "first"}])
        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    def test_large_transparent_file_fields_round_trip(self):
        path = self.output / "files.csv"
        columns = ("card_id", "raw_data", "decoded_data")
        raw = "ab" * 65535
        decoded = json.dumps({"text": "\u1234" * 65535}, ensure_ascii=True)
        write_csv(path, columns, [{"card_id": "first", "raw_data": raw, "decoded_data": decoded}])
        self.assertTrue(contains_card_id(path, columns, "first"))
        write_csv(path, columns, [{"card_id": "second", "raw_data": raw, "decoded_data": decoded}])
        with path.open(newline="", encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["card_id"] for row in rows], ["first", "second"])
        self.assertEqual(rows[1]["raw_data"], raw)
        self.assertEqual(rows[1]["decoded_data"], decoded)

    def test_lock_rejects_another_process_and_releases(self):
        script = ("from pathlib import Path\n"
                  "from simpylify.exporters.provenance import output_lock\n"
                  f"with output_lock(Path({str(self.output)!r})):\n"
                  "    print('acquired')\n")
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        with output_lock(self.output):
            result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Another export", result.stderr)
        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)

    def test_cli_lock_contention_fails_before_card_access(self):
        calls = []
        with output_lock(self.output), patch.object(cli, "open_card", side_effect=lambda index: calls.append(index)):
            self.assertEqual(cli.main(self.args), 1)
        self.assertFalse(calls)

    def test_pysim_revision_never_invents_tested_revision(self):
        with patch.dict(sys.modules, {"pySim": SimpleNamespace(__file__=None)}), \
                patch("simpylify.exporters.provenance.importlib.metadata.packages_distributions",
                      return_value={}):
            self.assertEqual(pysim_revision(), "unknown")
        module_path = self.output / "pySim" / "__init__.py"
        dist = SimpleNamespace(
            read_text=lambda name: json.dumps({"vcs_info": {"vcs": "git", "commit_id": "B" * 40}}),
            locate_file=lambda name: module_path,
        )
        with patch.dict(sys.modules, {"pySim": SimpleNamespace(__file__=str(module_path))}), \
                patch("simpylify.exporters.provenance.importlib.metadata.packages_distributions",
                   return_value={"pySim": ["upstream"]}), \
                patch("simpylify.exporters.provenance.importlib.metadata.distribution", return_value=dist):
            self.assertEqual(pysim_revision(), "b" * 40)

    def test_pysim_revision_clean_editable_checkout(self):
        module_path = self.output / "pySim" / "__init__.py"
        revision = "A" * 40
        dist = SimpleNamespace(
            read_text=lambda name: json.dumps({"dir_info": {"editable": True}}),
            locate_file=lambda name: module_path,
        )
        responses = [
            SimpleNamespace(stdout=str(self.output) + "\n"),
            SimpleNamespace(stdout=""),
            SimpleNamespace(stdout=revision + "\n"),
        ]
        with patch.dict(sys.modules, {"pySim": SimpleNamespace(__file__=str(module_path))}), \
                patch("simpylify.exporters.provenance.importlib.metadata.packages_distributions",
                      return_value={"pySim": ["upstream"]}), \
                patch("simpylify.exporters.provenance.importlib.metadata.distribution", return_value=dist), \
                patch("simpylify.exporters.provenance.subprocess.run", side_effect=responses) as git:
            self.assertEqual(pysim_revision(), revision.lower())
        self.assertEqual([call.args[0] for call in git.call_args_list], [
            ["git", "-C", str(self.output), "rev-parse", "--show-toplevel"],
            ["git", "-C", str(self.output), "-c", "core.fsmonitor=false", "status", "--porcelain"],
            ["git", "-C", str(self.output), "rev-parse", "HEAD"],
        ])

    def test_pysim_revision_dirty_checkout_is_unknown(self):
        module_path = self.output / "pySim" / "__init__.py"
        responses = [
            SimpleNamespace(stdout=str(self.output) + "\n"),
            SimpleNamespace(stdout=" M pySim/__init__.py\n"),
            SimpleNamespace(stdout="a" * 40 + "\n"),
        ]
        with patch.dict(sys.modules, {"pySim": SimpleNamespace(__file__=str(module_path))}), \
                patch("simpylify.exporters.provenance.importlib.metadata.packages_distributions",
                      return_value={}), \
                patch("simpylify.exporters.provenance.subprocess.run", side_effect=responses):
            self.assertEqual(pysim_revision(), "unknown")

    def test_pysim_revision_ignores_unrelated_distribution_metadata(self):
        module_path = self.output / "checkout" / "pySim" / "__init__.py"
        other_path = self.output / "installed" / "pySim" / "__init__.py"
        dist = SimpleNamespace(
            read_text=lambda name: json.dumps({"vcs_info": {"vcs": "git", "commit_id": "b" * 40}}),
            locate_file=lambda name: other_path,
        )
        with patch.dict(sys.modules, {"pySim": SimpleNamespace(__file__=str(module_path))}), \
                patch("simpylify.exporters.provenance.importlib.metadata.packages_distributions",
                      return_value={"pySim": ["upstream"]}), \
                patch("simpylify.exporters.provenance.importlib.metadata.distribution", return_value=dist), \
                patch("simpylify.exporters.provenance.subprocess.run",
                      side_effect=subprocess.CalledProcessError(128, ["git"])):
            self.assertEqual(pysim_revision(), "unknown")


if __name__ == "__main__":
    unittest.main()
