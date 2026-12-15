"""Compatibility tests against the installed Osmocom pySim implementation."""

import logging
from types import SimpleNamespace

import pytest

from pySim.exceptions import SwMatchError
from pySim.filesystem import CardMF
from pySim.runtime import RuntimeLchan
from pySim.sms import AddressField, SMS_DELIVER, SMS_SUBMIT
from pySim.ts_31_102_telecom import EF_MML
from pySim.ts_51_011 import DF_TELECOM, EF_ADN, EF_EXT, EF_ICCID, EF_SMS

from simpylify.card import CardError, PySimCard
from simpylify.extractors import contacts, multimedia, sms


class Commands:
    def __init__(self, records=(), objects=None):
        self.records = records
        self.objects = objects or {}

    def read_record(self, fid, number):
        if number > len(self.records):
            raise SwMatchError("6a83", "9000")
        return self.records[number - 1], "9000"

    def retrieve_data(self, fid, tag):
        if tag == 0x5c:
            return "5c" + f"{len(self.objects):02x}" + bytes(self.objects).hex(), "9000"
        return self.objects[tag], "9000"


def channel(file, commands, count=None):
    lchan = RuntimeLchan.__new__(RuntimeLchan)
    lchan.selected_file = file
    lchan.selected_file_fcp = {"file_descriptor": {"num_of_rec": count}}
    lchan.scc = commands
    lchan.select = lambda path: None
    return lchan


def test_card_id_reads_iccid_with_real_runtime_and_decoder():
    class BinaryCommands:
        def read_binary(self, fid, length, offset):
            assert (fid, length, offset) == ("2fe2", 10, 0)
            return "981032547698103254f6", "9000"

    lchan = channel(EF_ICCID(), BinaryCommands())
    paths = []
    lchan.select = paths.append
    assert PySimCard(lchan).card_id() == "8901234567890123456"
    assert paths == ["MF/EF.ICCID"]


@pytest.mark.parametrize("data,sw", [
    ("ffff", "9000"),
    ("ff" * 10, "9000"),
    ("981032547698103254f6", "6982"),
])
def test_card_id_rejects_invalid_or_denied_data(data, sw):
    class BinaryCommands:
        def read_binary(self, fid, length, offset):
            return data, sw

    with pytest.raises(CardError, match="Unable to read a valid ICCID"):
        PySimCard(channel(EF_ICCID(), BinaryCommands())).card_id()


def test_real_record_and_extension_decoders():
    # Length says only two digits are valid even though stale BCD digits follow.
    adn = "416c696365" + "ff" * 11 + "02912143" + "ff" * 8 + "ff01"
    extension = "02022143" + "ff" * 9
    files = {contacts.PATH: channel(EF_ADN(), Commands([adn, "ff" * 30]), 2),
             contacts.EXT: channel(EF_EXT("6f4a"), Commands([extension]), 1)}

    class Card:
        def records(self, path):
            return PySimCard(files[path]).records(path)

        def record(self, path, number):
            return PySimCard(files[path]).record(path, number)

    rows, errors = contacts.extract(Card())
    assert not errors
    assert len(rows) == 1
    assert rows[0]["name"] == "Alice"
    assert rows[0]["telephone_number"] == "121234"
    assert rows[0]["number_type"] == "international"


def test_runtime_channel_unknown_count_and_status_words():
    lchan = channel(EF_SMS(), Commands(["01" + "ff" * 175]))
    records = list(PySimCard(lchan).records(sms.PATH))
    assert len(records) == 1
    assert records[0][0] == 1
    assert records[0][2].decode_record_hex(records[0][1], 1)["status"] == "message_read"

    class Denied(Commands):
        def read_record(self, fid, number):
            raise SwMatchError("6982", "9000")

    records = list(PySimCard(channel(EF_SMS(), Denied())).records(sms.PATH))
    assert len(records) == 1
    assert "6982" in records[0][3]


@pytest.mark.parametrize("sw", ["6982", "6983"])
@pytest.mark.parametrize("module", [contacts, sms])
def test_legacy_extraction_stops_after_security_denial(sw, module):
    """One denied EF read replaces hundreds of identical failed APDUs."""
    class Denied(Commands):
        def __init__(self):
            self.calls = []

        def read_record(self, fid, number):
            self.calls.append(number)
            raise SwMatchError(sw, "9000")

    commands = Denied()
    ef = EF_ADN() if module is contacts else EF_SMS()
    rows, errors = module.extract(PySimCard(channel(ef, commands, 250)))
    assert commands.calls == [1]
    assert len(rows) == len(errors) == 1
    assert sw in rows[0]["decoding_error"]


def test_runtime_channel_real_tag_retrieval():
    lchan = channel(EF_MML(), Commands(objects={0x80: "80020102", 0x81: "8101ff"}))
    assert list(PySimCard(lchan).objects(multimedia.FILES[0][0])) == [
        (0x80, "80020102", None), (0x81, "8101ff", None)]


def test_real_runtime_select_resolves_paths():
    mf = CardMF()
    mf.add_file(DF_TELECOM())
    lchan = channel(mf, Commands())
    del lchan.select

    def select_file(file, cmd_app=None):
        lchan.selected_file = file

    lchan.select_file = select_file
    lchan.select(contacts.PATH)
    assert isinstance(lchan.selected_file, EF_ADN)
    lchan.select(multimedia.FILES[0][0])
    assert isinstance(lchan.selected_file, EF_MML)


@pytest.mark.parametrize("kind", ["deliver", "submit"])
def test_real_sms_tpdu_and_record_decoder(kind):
    address = AddressField("12345", ton="international", npi="isdn_e164")
    if kind == "deliver":
        tpdu = SMS_DELIVER(tp_oa=address, tp_pid=0, tp_dcs=0,
                           tp_scts=bytes.fromhex("42102130405000"),
                           tp_udl=5, tp_ud=bytes.fromhex("e8329bfd06"))
        status = "01"
    else:
        tpdu = SMS_SUBMIT(tp_da=address, tp_mr=0, tp_pid=0, tp_dcs=8,
                          tp_udl=2, tp_ud=b"\x00A")
        status = "07"
    record = (status + "00" + bytes(tpdu.to_bytes()).hex()).ljust(352, "f")
    stale_free = "00" + "12" * 175
    card = PySimCard(channel(EF_SMS(), Commands([record, stale_free]), 2))
    rows, errors = sms.extract(card)
    assert not errors
    assert len(rows) == 1
    assert rows[0]["number"] == "+12345"
    assert rows[0]["body"] == ("hello" if kind == "deliver" else "A")
    if kind == "deliver":
        assert rows[0]["timestamp"] == "2024-01-12T03:04:05+00:00"


def test_open_card_disables_upstream_sensitive_logs(monkeypatch):
    from smartcard import System
    from pySim import app
    from pySim.transport import pcsc
    from simpylify.card import open_card

    link = SimpleNamespace(disconnect=lambda: None)
    monkeypatch.setattr(System, "readers", lambda: [object()])
    monkeypatch.setattr(pcsc, "PcscSimLink", lambda opts: link)
    monkeypatch.setattr(app, "init_card", lambda transport: (SimpleNamespace(lchan={0: object()}), None))
    with open_card():
        assert logging.getLogger("pySim.transport").getEffectiveLevel() > logging.CRITICAL


def test_open_card_reports_primary_and_disconnect_errors(monkeypatch):
    from smartcard import System
    from pySim import app
    from pySim.transport import pcsc
    from simpylify.card import CardError, open_card

    def disconnect():
        raise RuntimeError("disconnect problem")

    def initialize(link):
        raise RuntimeError("initialization problem")

    monkeypatch.setattr(System, "readers", lambda: [object()])
    monkeypatch.setattr(pcsc, "PcscSimLink", lambda opts: SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(app, "init_card", initialize)
    with pytest.raises(CardError, match="initialization problem.*disconnect problem"):
        with open_card():
            pass
