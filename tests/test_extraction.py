"""Synthetic regressions for extraction, privacy, CSV, and CLI contracts."""

import csv
import logging
import os
from pathlib import Path
import subprocess
import sys
import types
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from simpylify import cli
from simpylify.card import CardError, PySimCard, select_reader
from simpylify.exporters.csv import CSVSchemaError, contains_card_id, write_csv
from simpylify.exporters.provenance import save_state
from simpylify.extractors import contacts, multimedia, sms, inventory, files
from simpylify.storage import open_database


class Decoder:
    def __init__(self, values):
        self.values = values

    def decode_record_hex(self, raw, number):
        value = self.values[number]
        if isinstance(value, Exception):
            raise value
        return value


class FakeCard:
    def __init__(self, records=(), objects=()):
        self._records = records
        self._objects = objects

    def records(self, path):
        yield from self._records

    def objects(self, path):
        if path.endswith("EF.MMDF"):
            raise ValueError("access denied")
        yield from self._objects


def test_reader_selection():
    assert select_reader(["reader"], 0) == 0
    for readers, index in [([], 0), (["reader"], -1), (["reader"], 1)]:
        with pytest.raises(CardError):
            select_reader(readers, index)


def test_contact_partial_and_extension():
    decoder = Decoder({1: {"alpha_id": "Alice", "dialing_nr": "123", "ton_npi": {
        "type_of_number": "international"}, "ext1_record_id": 1}, 2: ValueError("bad")})
    card = FakeCard([(1, "1234", decoder, None), (2, "0000", decoder, None),
                     (3, "ffff", decoder, None), (4, "", decoder, "locked")])
    # A valid extension has 13 bytes: type, length, ten data bytes, next pointer.
    card.record = lambda path, number: ("02022143" + "ff" * 8 + "ff", {"record_type": 2})
    rows, errors = contacts.extract(card)
    assert rows[0]["telephone_number"] == "1231234"
    assert rows[0]["extension_record"] == 1
    assert rows[1]["raw_record"] == "0000"
    assert rows[1]["decoding_error"] == "bad"
    assert rows[2]["decoding_error"] == "locked"
    assert len(errors) == 2


def test_shared_extensions_are_read_once_per_extraction():
    decoder = Decoder({1: {"dialing_nr": "1", "ext1_record_id": 1},
                       2: {"dialing_nr": "2", "ext1_record_id": 1}})
    card = FakeCard([(1, "0000", decoder, None), (2, "0000", decoder, None)])
    reads = []

    def record(path, number):
        reads.append((path, number))
        return "02022143" + "ff" * 9, {"record_type": 2}

    card.record = record
    rows, errors = contacts.extract(card)
    assert not errors
    assert [row["telephone_number"] for row in rows] == ["11234", "21234"]
    assert reads == [(contacts.EXT, 1)]
    contacts.extract(card)
    assert reads == [(contacts.EXT, 1), (contacts.EXT, 1)]


def test_extension_cache_does_not_hide_cycles():
    decoder = Decoder({1: {"dialing_nr": "1", "ext1_record_id": 1}})
    card = FakeCard([(1, "0000", decoder, None)])
    card.record = lambda path, number: ("02022143" + "ff" * 8 + "01", {"record_type": 2})
    rows, errors = contacts.extract(card)
    assert len(errors) == 1
    assert "cyclic extension chain" in rows[0]["decoding_error"]


def test_multimedia_partial_failure():
    rows, errors = multimedia.extract(FakeCard(objects=[(0x80, "800101", None),
                                                       (0x81, "", "protected")]))
    assert rows[0]["raw_data"] == "800101"
    assert rows[1]["decoding_error"] == "protected"
    assert len(errors) == 2


def test_sms_bodies_and_timestamp():
    tpdu = SimpleNamespace(tp_dcs=0, tp_udl=5, tp_ud=bytes.fromhex("e8329bfd06"),
                           tp_udhi=False)
    assert sms._body(tpdu) == ("GSM 7-bit", "hello")
    tpdu.tp_dcs, tpdu.tp_udl, tpdu.tp_ud = 8, 4, "Hi".encode("utf-16-be")
    assert sms._body(tpdu) == ("UCS-2", "Hi")
    tpdu.tp_dcs, tpdu.tp_udl, tpdu.tp_ud = 4, 3, b"\x00\xfe\xff"
    assert sms._body(tpdu) == ("8-bit", "00feff")
    tpdu.tp_udl = 4
    with pytest.raises(ValueError, match="truncated"):
        sms._body(tpdu)
    assert sms._timestamp(bytes.fromhex("42102130405000")) == "2024-01-12T03:04:05+00:00"


def test_sms_udh_and_reserved_encoding():
    # Six header octets occupy seven septets, followed by "A".
    packed = bytes.fromhex("05000301020182")
    tpdu = SimpleNamespace(tp_dcs=0, tp_udl=8, tp_ud=packed, tp_udhi=True)
    assert sms._body(tpdu) == ("GSM 7-bit", "A")
    tpdu.tp_dcs = 12
    with pytest.raises(ValueError, match="reserved"):
        sms._body(tpdu)


def test_sms_records(monkeypatch):
    parser = types.ModuleType("pySim.sms")
    class Deliver:
        @staticmethod
        def from_bytes(data):
            assert data[0] == 0
            return SimpleNamespace(tp_oa=SimpleNamespace(ton="international", digits="123"),
                                   tp_scts=bytes.fromhex("42102130405000"),
                                   tp_dcs=8, tp_udl=2, tp_ud=b"\x00A", tp_udhi=False)
    parser.SMS_DELIVER = Deliver
    parser.SMS_SUBMIT = object
    monkeypatch.setitem(sys.modules, "pySim", types.ModuleType("pySim"))
    monkeypatch.setitem(sys.modules, "pySim.sms", parser)
    decoder = Decoder({1: {"status": "message_read", "direction": "mt", "remainder": "0000"},
                       2: {"status": "free_space", "direction": None, "remainder": "ffff"},
                       3: ValueError("malformed")})
    rows, errors = sms.extract(FakeCard([(1, "010000", decoder, None),
                                         (2, "00ffff", decoder, None),
                                         (3, "0312", decoder, None)]))
    assert rows[0]["number"] == "+123" and rows[0]["body"] == "A"
    assert rows[1]["raw_pdu"] == "12" and rows[1]["decoding_error"] == "malformed"
    assert len(rows) == 2 and len(errors) == 1


def test_channel_read_continues_after_failure():
    class Channel:
        selected_file = object()
        def select(self, path): pass
        def selected_file_num_of_rec(self): return 2
        def read_record(self, number):
            if number == 1:
                raise ValueError("denied")
            return "aabb", "9000"
    records = list(PySimCard(Channel()).records("MF/EF.X"))
    assert records[0][3] == "denied"
    assert records[1][1] == "aabb"


def test_malformed_contact_does_not_stop_later_records():
    decoder = Decoder({2: {"alpha_id": "Bob", "dialing_nr": "456"}})
    rows, errors = contacts.extract(FakeCard([(1, "invalid", decoder, None),
                                               (2, "0000", decoder, None)]))
    assert rows[0]["raw_record"] == "invalid" and rows[0]["decoding_error"]
    assert rows[1]["name"] == "Bob"
    assert len(errors) == 1


def test_csv_schema_quoting_and_append(tmp_path):
    path = tmp_path / "contacts.csv"
    write_csv(path, contacts.COLUMNS, [{"name": "A, B\nC", "record_number": 1}])
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert tuple(reader.fieldnames) == contacts.COLUMNS
        assert next(reader)["name"] == "A, B\nC"
    write_csv(path, contacts.COLUMNS, [{"name": "Second"}])
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["name"] for row in rows] == ["A, B\nC", "Second"]
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
        ("  +cmd", "'  +cmd"),
        ("\t-2", "'\t-2"),
        ("\ttext", "'\ttext"),
        ("@function()", "'@function()"),
        ("normal value", "normal value"),
        (1234, 1234),
        (-12, "'-12"),
    ],
)
def test_csv_neutralizes_spreadsheet_formula_values(tmp_path, value, expected):
    path = tmp_path / "contacts.csv"
    write_csv(path, contacts.COLUMNS, [{"name": value}])
    with path.open(encoding="utf-8", newline="") as stream:
        row = next(csv.DictReader(stream))
    assert row["name"] == str(expected)


@pytest.mark.parametrize("contents", ["", "wrong,header\n", "name,record_number"])
def test_csv_rejects_incompatible_existing_files(tmp_path, contents):
    path = tmp_path / "contacts.csv"
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(CSVSchemaError):
        write_csv(path, contacts.COLUMNS, [])
    assert path.read_text(encoding="utf-8") == contents


def test_csv_rejects_unterminated_valid_header(tmp_path):
    path = tmp_path / "contacts.csv"
    contents = ",".join(contacts.COLUMNS)
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(CSVSchemaError, match="incomplete final line"):
        write_csv(path, contacts.COLUMNS, [{"name": "new"}])
    assert path.read_text(encoding="utf-8") == contents


def test_contains_card_id_handles_quoted_multiline_fields_and_exact_matches(tmp_path):
    path = tmp_path / "contacts.csv"
    columns = ("card_id", *contacts.COLUMNS)
    assert not contains_card_id(path, columns, "card-a")
    write_csv(path, columns, [])
    assert not contains_card_id(path, columns, "card-a")
    write_csv(path, columns, [{"card_id": "card-a", "name": "First,\nSecond"},
                              {"card_id": "card-ab", "name": "Third"}])
    assert contains_card_id(path, columns, "card-a")
    assert contains_card_id(path, columns, "card-ab")
    assert not contains_card_id(path, columns, "card")


def test_spreadsheet_safe_rejects_formula_card_id_without_collision(tmp_path):
    path = tmp_path / "contacts.csv"
    columns = ("card_id", *contacts.COLUMNS)
    write_csv(path, columns, [{"card_id": "'=CARD-A", "name": "First"}], spreadsheet_safe=True)
    assert not contains_card_id(path, columns, "=CARD-A")
    with pytest.raises(CSVSchemaError, match="Card ID"):
        write_csv(path, columns, [{"card_id": "=CARD-A"}], spreadsheet_safe=True)
    assert contains_card_id(path, columns, "'=CARD-A")


def test_csv_raw_mode_preserves_text_and_rejects_extra_fields(tmp_path):
    path = tmp_path / "contacts.csv"
    write_csv(path, contacts.COLUMNS, [{"name": "+123"}], spreadsheet_safe=False)
    with path.open(encoding="utf-8", newline="") as stream:
        assert next(csv.DictReader(stream))["name"] == "+123"
    with pytest.raises(ValueError, match="fields not in fieldnames"):
        write_csv(path, contacts.COLUMNS, [{"unexpected": "value"}], spreadsheet_safe=True)


def test_csv_rejects_malformed_existing_rows_before_append(tmp_path):
    path = tmp_path / "contacts.csv"
    original = ",".join(contacts.COLUMNS) + "\nwrong,number\n"
    path.write_text(original, encoding="utf-8")
    with pytest.raises(CSVSchemaError, match="malformed row"):
        write_csv(path, contacts.COLUMNS, [{"name": "new"}])
    assert path.read_text(encoding="utf-8") == original


def test_cli_spreadsheet_safe_export_and_card_identity(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(contacts, "extract", lambda card: ([{"name": "=1+1"}], []))
    args = ["--contacts", "--output", str(tmp_path)]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    with (tmp_path / "contacts.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["name"] == "'=1+1"
    assert rows[0]["card_id"] == "card-a"
    with pytest.raises(SystemExit) as exc:
        cli.main(args + ["--card-id", "=unsafe"])
    assert exc.value.code == 2


def test_cli_raw_csv_explicitly_preserves_formula_text(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(contacts, "extract", lambda card: ([{"name": "=1+1"}], []))
    assert cli.main(["--contacts", "--raw-csv", "--output", str(tmp_path)]) == 0
    with (tmp_path / "contacts.csv").open(newline="", encoding="utf-8") as stream:
        assert next(csv.DictReader(stream))["name"] == "=1+1"


def test_cli_partial_result_is_saved_separately_and_retried(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    calls = []
    def partial(card):
        calls.append(True)
        return [{"name": "partial"}], ["record failed"]

    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(contacts, "extract", partial)
    args = ["--contacts", "--output", str(tmp_path)]
    assert cli.main(args) == 1
    assert not (tmp_path / "contacts.csv").exists()
    with next(tmp_path.glob("contacts.partial-*.csv")).open(newline="", encoding="utf-8") as stream:
        assert [row["name"] for row in csv.DictReader(stream)] == ["partial"]
    monkeypatch.setattr(contacts, "extract", lambda card: ([{"name": "complete"}], []))
    assert cli.main(args) == 0
    with (tmp_path / "contacts.csv").open(newline="", encoding="utf-8") as stream:
        assert [row["name"] for row in csv.DictReader(stream)] == ["complete"]


def test_cli_extracts_through_mock_pcsc_transport(tmp_path, monkeypatch, caplog):
    events = []
    channel = SimpleNamespace(
        selected_file=Decoder({1: {"alpha_id": "Alice", "dialing_nr": "123"}}),
        select=lambda path: events.append(("select", path)),
        selected_file_num_of_rec=lambda: 1,
        read_record=lambda number: ("1234", "9000"),
    )
    link = SimpleNamespace(disconnect=lambda: events.append(("disconnect",)))
    modules = {name: types.ModuleType(name) for name in (
        "smartcard", "smartcard.System", "pySim", "pySim.app",
        "pySim.transport", "pySim.transport.pcsc"
    )}
    modules["smartcard.System"].readers = lambda: [object()]
    modules["pySim.app"].init_card = lambda transport: (SimpleNamespace(lchan={0: channel}), None)
    modules["pySim.transport.pcsc"].PcscSimLink = lambda options: link
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    caplog.set_level(logging.DEBUG, logger="simpylify.card")
    assert cli.main(["--contacts", "--card-id", "test-card", "--output", str(tmp_path)]) == 0
    with (tmp_path / "contacts.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [(row["card_id"], row["name"], row["telephone_number"]) for row in rows] == [
        ("test-card", "Alice", "123")
    ]
    assert events == [("select", contacts.PATH), ("disconnect",)]
    assert "required entry points are present" in caplog.text
    assert "full compatibility are not verified" in caplog.text


@pytest.mark.parametrize("missing", ["init_card", "PcscSimLink"])
def test_cli_reports_incompatible_pysim_api(tmp_path, monkeypatch, caplog, missing):
    modules = {name: types.ModuleType(name) for name in (
        "smartcard", "smartcard.System", "pySim", "pySim.app",
        "pySim.transport", "pySim.transport.pcsc"
    )}
    modules["smartcard.System"].readers = lambda: [object()]
    modules["pySim.app"].init_card = lambda link: None
    modules["pySim.transport.pcsc"].PcscSimLink = lambda options: None
    target = modules["pySim.app" if missing == "init_card" else "pySim.transport.pcsc"]
    monkeypatch.delattr(target, missing)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    assert cli.main(["--contacts", "--card-id", "test-card", "--output", str(tmp_path)]) == 1
    assert "pySim is incompatible" in caplog.text
    assert not (tmp_path / "contacts.csv").exists()


def test_cli_groups_status_rows_without_logging_payload(tmp_path, monkeypatch, capsys):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    rows = [
        {"select_status": "9000", "read_status": "6982",
         "decoding_error": "secret message (SW=6982)"},
        {"select_status": "6A82"},
        {"select_status": "9000", "read_status": "6982"},
        {"select_status": "ancestor_unavailable"},
    ]
    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(inventory, "extract", lambda card: (rows, ["private"]))
    assert cli.main(["--inventory", "--output", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "status rows: 6982=2, 6a82=1" in output
    assert "error rows: access denied=1" in output
    assert "secret message" not in output
    assert "private" not in output


def test_dependency_check_does_not_open_reader_or_create_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "check_dependencies", lambda: None)
    monkeypatch.setattr(cli, "open_card", lambda index: pytest.fail("reader opened"))
    output = tmp_path / "not-created"
    assert cli.main(["--check-dependencies", "--output", str(output)]) == 0
    assert not output.exists()
    assert "full compatibility are not verified" in capsys.readouterr().out


def test_dependency_check_reports_failure_without_card_access(tmp_path, monkeypatch, caplog):
    def incompatible():
        raise CardError("Installed Osmocom pySim is incompatible: required entry points are missing")
    monkeypatch.setattr(cli, "check_dependencies", incompatible)
    assert cli.main(["--check-dependencies", "--output", str(tmp_path)]) == 1
    assert "pySim is incompatible" in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_setup_refuses_existing_non_checkout(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    marker = existing / "keep"
    marker.write_text("unchanged", encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "setup.sh"
    result = subprocess.run(
        ["sh", str(script)], env={**os.environ, "PYSIM_DIR": str(existing)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert "not a git checkout" in result.stderr
    assert marker.read_text(encoding="utf-8") == "unchanged"


@pytest.mark.parametrize("dirty,expected", [
    (False, "not at the tested revision"),
    (True, "has local changes"),
])
def test_setup_preserves_existing_checkout(tmp_path, dirty, expected):
    repo = tmp_path / "pysim"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = repo / "keep"
    marker.write_text("original", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "keep"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "commit", "-qm", "test"], check=True)
    if dirty:
        marker.write_text("modified", encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "setup.sh"
    result = subprocess.run(
        ["sh", str(script)], env={**os.environ, "PYSIM_DIR": str(repo)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert expected in result.stderr
    assert marker.read_text(encoding="utf-8") == ("modified" if dirty else "original")


def test_cli_dry_run_does_not_open_reader_or_create_output(tmp_path, monkeypatch, capsys):
    def unexpected(index):
        pytest.fail("dry run must not access the reader")
    monkeypatch.setattr(cli, "open_card", unexpected)
    output = tmp_path / "not-created"
    assert cli.main(["--dry-run", "--sms", "--output", str(output)]) == 0
    assert not output.exists()
    assert "sms: planned" in capsys.readouterr().out


def test_cli_dry_run_rejects_malformed_existing_rows(tmp_path, monkeypatch):
    def unexpected(index):
        pytest.fail("dry run must not access the reader")
    monkeypatch.setattr(cli, "open_card", unexpected)
    path = tmp_path / "sms.csv"
    original = ",".join(("card_id", *sms.COLUMNS)) + "\ncard,broken\n"
    path.write_text(original, encoding="utf-8")
    save_state(tmp_path, "sms", {"version": 1, "category": "sms", "attempts": [{"status": "complete"}]})
    assert cli.main(["--dry-run", "--sms", "--output", str(tmp_path)]) == 1
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("bad_row", [
    '"unterminated\n', 'card-a,too,few\n', '"card-a"junk,field\n',
    "card-a," + ",".join(["x"] * (len(contacts.COLUMNS) + 1)) + "\n",
])
def test_contains_card_id_rejects_malformed_rows(tmp_path, bad_row):
    path = tmp_path / "contacts.csv"
    columns = ("card_id", *contacts.COLUMNS)
    path.write_text(",".join(columns) + "\n" + bad_row, encoding="utf-8")
    with pytest.raises(CSVSchemaError, match="malformed row"):
        contains_card_id(path, columns, "card-a")


def test_cli_filters_and_partial_failure(tmp_path, monkeypatch, capsys):
    @contextmanager
    def opened(index):
        assert index == 2
        yield SimpleNamespace(card_id=lambda: "card-a")
    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(contacts, "extract", lambda card: ([], ["unavailable"]))
    monkeypatch.setattr(sms, "extract", lambda card: ([{"body": "Hello"}], []))
    assert cli.main(["--reader", "2", "--output", str(tmp_path), "--contacts", "--sms"]) == 1
    assert not (tmp_path / "contacts.csv").exists()
    assert list(tmp_path.glob("contacts.partial-*.csv"))
    assert (tmp_path / "sms.csv").exists()
    assert not (tmp_path / "multimedia.csv").exists()
    assert "sms: 1 records" in capsys.readouterr().out
    assert cli.main(["--reader", "2", "--output", str(tmp_path), "--sms"]) == 0
    assert "sms: skipped" in capsys.readouterr().out
    with (tmp_path / "sms.csv").open(newline="", encoding="utf-8") as stream:
        assert [row["card_id"] for row in csv.DictReader(stream)] == ["card-a"]


def test_cli_skips_only_existing_categories_without_reading_them(tmp_path, monkeypatch, capsys):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.setattr(cli, "open_card", opened)
    write_csv(tmp_path / "contacts.csv", ("card_id", *contacts.COLUMNS),
              [{"card_id": "card-a", "name": "A"}])
    save_state(tmp_path, "contacts", {"version": 1, "category": "contacts",
                                     "attempts": [{"status": "complete"}]})
    original = (tmp_path / "contacts.csv").read_bytes()
    def unexpected(card):
        pytest.fail("existing category must not be extracted again")
    monkeypatch.setattr(contacts, "extract", unexpected)
    monkeypatch.setattr(sms, "extract", lambda card: ([{"body": "Hello"}], []))
    assert cli.main(["--contacts", "--sms", "--output", str(tmp_path)]) == 0
    assert (tmp_path / "contacts.csv").read_bytes() == original
    with (tmp_path / "sms.csv").open(newline="", encoding="utf-8") as stream:
        assert [row["card_id"] for row in csv.DictReader(stream)] == ["card-a"]
    assert "contacts: skipped" in capsys.readouterr().out


def test_cli_rejects_malformed_rows_without_extracting(tmp_path, monkeypatch, caplog):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")
    monkeypatch.setattr(cli, "open_card", opened)
    path = tmp_path / "contacts.csv"
    contents = ",".join(("card_id", *contacts.COLUMNS)) + "\ncard-a,broken\n"
    path.write_text(contents, encoding="utf-8")
    save_state(tmp_path, "contacts", {"version": 1, "category": "contacts",
                                     "attempts": [{"status": "complete"}]})
    def unexpected(card):
        pytest.fail("malformed file must not be appended")
    monkeypatch.setattr(contacts, "extract", unexpected)
    assert cli.main(["--contacts", "--output", str(tmp_path)]) == 1
    assert path.read_text(encoding="utf-8") == contents
    assert "malformed row" in caplog.text


def test_cli_default_writes_all_categories_to_database(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        assert index == 0
        yield SimpleNamespace(card_id=lambda: "8900000000000000001")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_card", opened)
    modules = (contacts, multimedia, sms, inventory, files)
    for module in modules:
        monkeypatch.setattr(module, "extract", lambda card: ([], []))
    assert cli.main([]) == 0
    with open_database(tmp_path / "sim-export" / "simpylify.db", readonly=True) as db:
        session = db.sessions()[0]
        assert session["status"] == "complete"
        assert {result["category"] for result in db.category_results(session["id"])} == {
            "contacts", "multimedia", "sms", "inventory", "files"
        }
        assert all(result["record_count"] == 0
                   for result in db.category_results(session["id"]))


def test_cli_explicit_output_preserves_legacy_csv_workflow(tmp_path, monkeypatch):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_card", opened)
    for module in (contacts, multimedia, sms, inventory, files):
        monkeypatch.setattr(module, "extract", lambda card: ([], []))
    assert cli.main(["--output", "custom"]) == 0
    output = tmp_path / "custom"
    assert {path.name for path in output.glob("*.csv")} == {
        "contacts.csv", "multimedia.csv", "sms.csv", "inventory.csv", "files.csv"
    }
    for name, module in (("contacts", contacts), ("multimedia", multimedia), ("sms", sms),
                         ("inventory", inventory), ("files", files)):
        with (output / (name + ".csv")).open(newline="", encoding="utf-8") as stream:
            assert next(csv.reader(stream)) == ["card_id", *module.COLUMNS]


def test_cli_all_runs_every_mode_and_passes_explicit_paths(tmp_path, monkeypatch):
    calls = []

    @contextmanager
    def opened(index):
        assert index == 2
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.setattr(cli, "open_card", opened)
    modules = (contacts, multimedia, sms, inventory, files)
    def extractor(module):
        def extract(card):
            calls.append(module)
            return [], []
        return extract

    for module in modules[:-1]:
        monkeypatch.setattr(module, "extract", extractor(module))

    def extract_files(card, paths=()):
        calls.append((files, paths))
        return [], []

    monkeypatch.setattr(files, "extract", extract_files)
    assert cli.main(["--all", "--contacts", "--reader", "2", "--output", str(tmp_path),
                     "--file-path", "MF/6f99"]) == 0
    assert calls == list(modules[:-1]) + [(files, ["MF/6f99"])]
    for name, module in zip(("contacts", "multimedia", "sms", "inventory", "files"), modules):
        with (tmp_path / (name + ".csv")).open(newline="", encoding="utf-8") as stream:
            assert next(csv.reader(stream)) == ["card_id", *module.COLUMNS]


def test_cli_all_rejects_legacy_schema_before_opening_reader(tmp_path, monkeypatch):
    existing = tmp_path / "inventory.csv"
    existing.write_text("keep", encoding="utf-8")

    @contextmanager
    def opened(index):
        pytest.fail("reader must not be opened when a selected output exists")
        yield

    monkeypatch.setattr(cli, "open_card", opened)
    assert cli.main(["--all", "--output", str(tmp_path)]) == 1
    assert existing.read_text(encoding="utf-8") == "keep"


def test_cli_default_continues_after_failure_and_appends_multiple_cards(tmp_path, monkeypatch):
    current_card = ["card-a"]
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: current_card[0])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "open_card", opened)
    for module in (multimedia, sms, inventory, files):
        monkeypatch.setattr(module, "extract", lambda card: ([{}], []))
    monkeypatch.setattr(contacts, "extract", lambda card: ([{}], ["unavailable"]))
    assert cli.main(["--output", "sim-export"]) == 1
    output = tmp_path / "sim-export"
    assert (output / "files.csv").exists()
    current_card[0] = "card-b"
    assert cli.main(["--output", "sim-export"]) == 1
    assert not (output / "contacts.csv").exists()
    assert len(list(output.glob("contacts.partial-*.csv"))) == 2
    for name in ("multimedia", "sms", "inventory", "files"):
        with (output / (name + ".csv")).open(newline="", encoding="utf-8") as stream:
            assert [row["card_id"] for row in csv.DictReader(stream)] == ["card-a", "card-b"]


def test_cli_card_identity_failure_and_manual_label(tmp_path, monkeypatch, caplog):
    @contextmanager
    def opened(index):
        def fail():
            raise CardError("Unable to read a valid ICCID; use --card-id to supply a label")
        yield SimpleNamespace(card_id=fail)

    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(sms, "extract", lambda card: ([{"body": "Hello"}], []))
    assert cli.main(["--output", str(tmp_path), "--sms"]) == 1
    assert not (tmp_path / "sms.csv").exists()
    assert "--card-id" in caplog.text
    assert cli.main(["--output", str(tmp_path), "--sms", "--card-id", "manual-card"]) == 0
    with (tmp_path / "sms.csv").open(newline="", encoding="utf-8") as stream:
        assert next(csv.DictReader(stream))["card_id"] == "manual-card"
    assert "manual-card" not in caplog.text


def test_cli_does_not_log_extraction_error_details(tmp_path, monkeypatch, caplog):
    @contextmanager
    def opened(index):
        yield SimpleNamespace(card_id=lambda: "card-a")

    monkeypatch.setattr(cli, "open_card", opened)
    monkeypatch.setattr(contacts, "extract", lambda card: ([], ["private message content"]))
    assert cli.main(["--output", str(tmp_path), "--contacts", "--verbose"]) == 1
    assert "private message content" not in caplog.text
    assert "1 extraction errors" in caplog.text


def test_cli_does_not_log_card_error_details(tmp_path, monkeypatch, caplog):
    @contextmanager
    def opened(index):
        raise CardError("private message content")
        yield

    monkeypatch.setattr(cli, "open_card", opened)
    assert cli.main(["--output", str(tmp_path), "--sms"]) == 1
    assert "private message content" not in caplog.text
    assert "Card or reader operation failed" in caplog.text
