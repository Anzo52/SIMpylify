"""Exercise known-file traversal with real pySim types and synthetic card I/O."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from pySim.exceptions import SwMatchError
from pySim.filesystem import CardMF, CardDF, CardADF, TransparentEF, LinFixedEF
from pySim.ts_51_011 import EF_ICCID, EF_EXT
from pySim.ts_31_102_telecom import EF_MML

from simpylify import cli
from simpylify.card import PySimCard
from simpylify.extractors import files, inventory


class Channel:
    def __init__(self):
        mf = CardMF()
        mf.add_file(EF_ICCID())
        mf.add_file(LinFixedEF("6f01", name="EF.LOCKED"))
        missing = CardDF(fid="7f01", name="DF.MISSING")
        missing.add_file(TransparentEF("6f02", name="EF.CHILD"))
        mf.add_file(missing)
        mf.add_file(EF_MML())
        self.rs = SimpleNamespace(mf=mf)
        self.calls = []

    def select_file(self, file):
        self.calls.append(("select", file.name))
        if file.name == "DF.MISSING":
            raise SwMatchError("6a82", "9000")
        self.selected_file = file

    def selected_file_size(self):
        return 10

    def selected_file_num_of_rec(self):
        return 250

    def read_binary(self, length):
        self.calls.append(("binary", length))
        return ("981032547698103254f6"[:length * 2], "9000")

    def read_record(self, number):
        self.calls.append(("record", number))
        raise SwMatchError("6982", "9000")

    def retrieve_tags(self):
        return [0x80]

    def retrieve_data(self, tag):
        return "80020102", "9000"


class ExplicitChannel(Channel):
    """Model numeric-FID discovery without requiring card hardware."""

    def select(self, path):
        self.calls.append(("path", path))
        if path == "MF/6fff":
            try:
                raise SwMatchError("6a82", "9000")
            except SwMatchError as exc:
                raise RuntimeError("upstream wrapped failure") from exc
        if path == "MF/7f01":
            self.selected_file = self.rs.mf.children["7f01"]
            return
        if path == "MF/6f99":
            self.selected_file = TransparentEF("6f99", name="EF.6F99")
            self.rs.mf.add_file(self.selected_file)
            return
        raise ValueError("invalid path")

    def selected_file_structure(self):
        return "transparent"


def test_inventory_probes_only_and_skips_missing_descendants():
    channel = Channel()
    rows, errors = inventory.extract(PySimCard(channel))
    assert ("binary", 1) in channel.calls
    assert ("select", "EF.CHILD") not in channel.calls
    assert ("record", 1) in channel.calls
    assert len(errors) == 1
    assert any(row["read_status"] == "6982" for row in rows)
    assert any(row["select_status"] == "ancestor_unavailable" for row in rows)
    assert all("raw_data" not in row and "decoded_data" not in row for row in rows)


def test_generic_extraction_real_decoders_and_access_failures():
    channel = Channel()
    rows, errors = files.extract(PySimCard(channel))
    iccid = next(row for row in rows if row["file_id"] == "2fe2")
    assert json.loads(iccid["decoded_data"])["iccid"] == "8901234567890123456"
    assert iccid["raw_data"] == "981032547698103254f6"
    assert channel.calls.count(("record", 1)) == 1
    assert ("record", 2) not in channel.calls
    assert len(errors) == 1
    tlv = next(row for row in rows if row["file_id"].lower() == "4f47")
    assert json.loads(tlv["decoded_data"]) == {"tag": 128, "value": "0102"}


def test_decode_failure_preserves_raw_without_sensitive_exception_text(monkeypatch):
    channel = Channel()
    def broken(raw):
        raise ValueError("private card payload")
    monkeypatch.setattr(channel.rs.mf.children["2fe2"], "decode_hex", broken)
    rows, errors = files.extract(PySimCard(channel))
    row = next(row for row in rows if row["file_id"] == "2fe2")
    assert row["raw_data"]
    assert row["decoding_error"] == "decode failed (ValueError)"
    assert "private card payload" not in str(errors)


def test_cli_selected_generic_modes(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield PySimCard(Channel())
    monkeypatch.setattr(cli, "open_card", opened)
    assert cli.main(["--inventory", "--files", "--card-id", "test-card", "--output", str(tmp_path)]) == 1
    assert len(list(tmp_path.glob("inventory.partial-*.csv"))) == 1
    assert len(list(tmp_path.glob("files.partial-*.csv"))) == 1
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in tmp_path.iterdir())


def test_generic_reads_all_records_and_serializes_binary():
    channel = Channel()
    channel.selected_file_num_of_rec = lambda: 2
    channel.read_record = lambda number: (f"{number:02x}", "9000")
    rows, errors = files.extract(PySimCard(channel))
    records = [row for row in rows if row["file_id"] == "6f01"]
    assert [row["record_number"] for row in records] == [1, 2]
    assert json.loads(records[0]["decoded_data"]) == {"raw": "01"}
    assert not errors


def test_unknown_size_is_reported_without_full_read():
    channel = Channel()
    channel.selected_file_size = lambda: None
    rows, errors = files.extract(PySimCard(channel))
    assert ("binary", 10) not in channel.calls
    assert next(row for row in rows if row["file_id"] == "2fe2")["decoding_error"]
    assert len(errors) == 2


def test_inventory_empty_record_file():
    channel = Channel()
    channel.selected_file_num_of_rec = lambda: 0
    rows, errors = inventory.extract(PySimCard(channel))
    assert not errors
    assert next(row for row in rows if row["file_id"] == "6f01")["read_status"] == "no_records"


def test_application_files_and_no_filesystem():
    channel = Channel()
    app = CardADF("a000000001", name="ADF.TEST", has_fs=True)
    app.add_file(EF_ICCID())
    channel.rs.mf.add_application_df(app)
    channel.rs.mf.add_application_df(CardADF("a000000002", name="ADF.NOFS"))
    rows, _ = inventory.extract(PySimCard(channel))
    assert any(row["source_file"] == "MF/ADF.TEST/EF.ICCID" and row["read_status"] == "9000"
               for row in rows)
    assert any(row["select_status"] == "no_filesystem" for row in rows)
    assert ("select", "ADF.NOFS") not in channel.calls


def test_upstream_binary_decode_values_are_hex_json():
    channel = Channel()
    channel.rs.mf.add_file(EF_EXT("6f4a", name="EF.EXT1"))
    channel.selected_file_num_of_rec = lambda: 1
    channel.read_record = lambda number: ("02022143" + "ff" * 9, "9000")
    rows, _ = files.extract(PySimCard(channel))
    row = next(row for row in rows if row["file_id"] == "6f4a")
    assert json.loads(row["decoded_data"])["extension_data"] == "022143" + "ff" * 8


def test_tlv_mismatch_reports_error_and_preserves_raw():
    channel = Channel()
    channel.retrieve_data = lambda tag: ("81020102", "9000")
    rows, errors = files.extract(PySimCard(channel))
    row = next(row for row in rows if row["file_id"].lower() == "4f47")
    assert row["raw_data"] == "81020102"
    assert row["decoding_error"] == "decode failed (ValueError)"
    assert len(errors) == 2


def test_explicit_unknown_fid_exports_raw_and_generic_decoding():
    channel = ExplicitChannel()
    rows, _ = files.extract(PySimCard(channel), paths=["MF/6f99", "MF/6f99"])
    row = next(row for row in rows if row.get("file_id") == "6f99")
    assert row["raw_data"] == "981032547698103254f6"
    assert json.loads(row["decoded_data"]) == {"raw": row["raw_data"]}
    assert channel.calls.count(("path", "MF/6f99")) == 1


def test_explicit_missing_path_and_directory_are_errors():
    rows, errors = files.extract(PySimCard(ExplicitChannel()), paths=["MF/6fff", "MF/7f01"])
    missing = next(row for row in rows if row["source_file"] == "MF/6fff")
    directory = next(row for row in rows if row["source_file"] == "MF/7f01")
    assert missing["select_status"] == "6a82"
    assert missing["decoding_error"] == "file not found (SW=6a82)"
    assert directory["decoding_error"] == "Path identifies a directory, not an elementary file"
    assert len(errors) == 3  # Includes the synthetic protected file.


@pytest.mark.parametrize("structure", ["ber_tlv", "linear_fixed", "unknown", None])
def test_explicit_mismatched_structure_is_not_read(structure):
    channel = ExplicitChannel()
    channel.selected_file_structure = lambda: structure
    rows, errors = files.extract(PySimCard(channel), paths=["MF/6f99"])
    row = next(row for row in rows if row["source_file"] == "MF/6f99")
    assert row["select_status"] == "failed"
    assert row["decoding_error"] == "Unsupported or mismatched file structure"
    assert len(errors) == 2
    assert ("binary", 10) not in channel.calls[channel.calls.index(("path", "MF/6f99")):]


def test_missing_structure_is_reported():
    channel = ExplicitChannel()
    def unknown_structure():
        raise KeyError("file_descriptor")
    channel.selected_file_structure = unknown_structure
    rows, _ = files.extract(PySimCard(channel), paths=["MF/6f99"])
    row = next(row for row in rows if row["source_file"] == "MF/6f99")
    assert row["decoding_error"] == "File structure unavailable in select response"


def test_cli_explicit_path_implies_files(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield PySimCard(ExplicitChannel())
    monkeypatch.setattr(cli, "open_card", opened)
    assert cli.main(["--file-path", "MF/6f99", "--card-id", "test-card", "--output", str(tmp_path)]) == 1
    partial = list(tmp_path.glob("files.partial-*.csv"))
    assert len(partial) == 1
    assert "EF.6F99" in partial[0].read_text()
