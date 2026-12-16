"""The only interface to pySim's runtime and reader APIs."""

from argparse import Namespace
from contextlib import contextmanager
from importlib import import_module
import logging
import sys


class CardError(Exception):
    """Card setup or communication failed."""


class FileSelectionError(CardError):
    """A selected path cannot be read as a supported elementary file."""


def select_reader(readers, index):
    """Validate a zero-based PC/SC reader index, raising CardError on failure."""
    if not readers:
        raise CardError("No PC/SC readers found")
    if index < 0 or index >= len(readers):
        raise CardError(f"Reader index {index} is out of range (found {len(readers)})")
    return index


def check_dependencies():
    """Check the card setup entry points without opening a reader."""
    # pySim log messages can contain card data, including raw APDU responses.
    logging.getLogger("pySim").setLevel(logging.CRITICAL + 1)
    root = logging.getLogger()
    root_level = root.level
    try:
        from smartcard.System import readers
        app = import_module("pySim.app")
        pcsc = import_module("pySim.transport.pcsc")
    except ImportError as exc:
        raise CardError("Install pyscard and Osmocom pySim and its dependencies") from exc
    finally:
        # Importing pySim.log changes the root logger's level.
        root.setLevel(root_level)
    init_card = getattr(app, "init_card", None)
    PcscSimLink = getattr(pcsc, "PcscSimLink", None)
    if not callable(readers) or not callable(init_card) or not callable(PcscSimLink):
        raise CardError("Installed Osmocom pySim is incompatible: required entry points are missing")
    logging.getLogger(__name__).debug(
        "pySim compatibility: required entry points are present; full compatibility is not verified")
    return readers, init_card, PcscSimLink


@contextmanager
def open_card(index=0):
    """Yield a read-only adapter on basic channel 0 and always disconnect.

    Setup, communication, and cleanup failures become CardError. No PIN or
    authentication command is issued; callers must treat exception text as
    potentially sensitive. Upstream payload logging remains disabled.
    """
    readers, init_card, PcscSimLink = check_dependencies()
    logging.getLogger(__name__).warning(
        "pySim compatibility: required entry points are present; installed revision and full compatibility are not verified")
    link = None
    try:
        selected = select_reader(readers(), index)
        link = PcscSimLink(Namespace(pcsc_dev=selected))
        runtime, _ = init_card(link)
        if runtime is None:
            raise CardError("Unsupported card profile")
        yield PySimCard(runtime.lchan[0])
    except CardError:
        raise
    except Exception as exc:
        raise CardError(f"Card or reader error: {exc}") from exc
    finally:
        if link is not None:
            active_error = sys.exception()
            try:
                link.disconnect()
            except Exception as exc:
                if active_error is not None:
                    raise CardError(f"{active_error}; reader disconnect failed: {exc}") from exc
                raise CardError(f"Reader disconnect failed: {exc}") from exc


class PySimCard:
    """Read-only facade over a stateful pySim logical channel.

    Iterators operate on the currently selected EF. Finish consuming one before
    selecting another file; interleaving reads would change the card's state.
    """

    def __init__(self, channel):
        """Use an initialized runtime channel without opening another channel."""
        self.channel = channel

    def card_id(self):
        """Read and validate the card's ICCID without logging its value."""
        try:
            self.channel.select("MF/EF.ICCID")
            raw, sw = self.channel.read_binary(length=10)
            if sw.lower() != "9000" or len(raw) != 20:
                raise ValueError("invalid ICCID response")
            iccid = self.channel.selected_file.decode_hex(raw)["iccid"]
            if not isinstance(iccid, str) or not 18 <= len(iccid) <= 20 or not iccid.isascii() or not iccid.isdecimal():
                raise ValueError("invalid ICCID")
            return iccid
        except Exception as exc:
            raise CardError("Unable to read a valid ICCID; use --card-id to supply a label") from exc

    def files(self, probe=False):
        """Yield (file, metadata) for known paths, not undiscovered file IDs.

        Missing parents prevent child selection. Optional probes read one byte,
        one record, or a tag list, discarding payloads. Consume each yielded EF
        before advancing: advancing changes the channel's selection.
        """
        from pySim.filesystem import CardADF, CardDF, BerTlvEF

        def walk(file, blocked=None):
            """Traverse one subtree while preserving unavailable-child rows."""
            row = dict(source_file=file.fully_qualified_path_str(),
                       file_id=file.fid or "", file_type=type(file).__name__,
                       select_status="", read_status="", decoding_error="")
            if blocked:
                row["select_status"] = "ancestor_unavailable"
            elif isinstance(file, CardADF) and not file.has_fs:
                row["select_status"] = "no_filesystem"
            else:
                try:
                    self.channel.select_file(file)
                    row["select_status"] = "9000"
                except Exception as exc:
                    row["select_status"] = self._status(exc)
                    if row["select_status"] not in ("6a82", "9404"):
                        row["decoding_error"] = self._error(exc)
            if probe and row["select_status"] == "9000" and not isinstance(file, CardDF):
                try:
                    if isinstance(file, BerTlvEF):
                        self.channel.retrieve_tags()
                        row["read_status"] = "tags_readable"
                    else:
                        result = next(self.file_data(file, probe=True), None)
                        if result is None:
                            row["read_status"] = "no_records"
                            yield file, row
                            return
                        _, _, _, sw, error = result
                        row["read_status"] = sw
                        row["decoding_error"] = error
                except Exception as exc:
                    row["read_status"] = self._status(exc)
                    row["decoding_error"] = self._error(exc)
            yield file, row
            if isinstance(file, CardDF):
                for child in list(file.children.values()):
                    yield from walk(child, row["select_status"] != "9000")

        mf = self.channel.rs.mf
        yield from walk(mf)
        for application in list(mf.applications.values()):
            yield from walk(application)

    def select_path(self, path):
        """Select an explicit path, including numeric FIDs unknown to pySim.

        pySim may infer generic models for unknown files; the detected structure
        is checked before reading so an unsupported type is not misinterpreted.
        """
        from pySim.filesystem import CardDF, TransparentEF, LinFixedEF, BerTlvEF

        self.channel.select(path)
        file = self.channel.selected_file
        if isinstance(file, CardDF):
            raise FileSelectionError("Path identifies a directory, not an elementary file")
        try:
            structure = self.channel.selected_file_structure()
        except (KeyError, TypeError):
            raise FileSelectionError("File structure unavailable in select response") from None
        supported = ((structure == "transparent" and isinstance(file, TransparentEF)) or
                     (structure in ("linear_fixed", "cyclic") and isinstance(file, LinFixedEF)) or
                     (structure == "ber_tlv" and isinstance(file, BerTlvEF)))
        if not supported:
            raise FileSelectionError("Unsupported or mismatched file structure")
        return file, dict(source_file=file.fully_qualified_path_str(), file_id=file.fid or "",
                          file_type=type(file).__name__, select_status="9000",
                          read_status="", decoding_error="")

    @staticmethod
    def _file_types():
        """Load upstream types lazily so CLI help does not require pySim."""
        from pySim.filesystem import TransparentEF, LinFixedEF, BerTlvEF
        return TransparentEF, LinFixedEF, BerTlvEF

    @staticmethod
    def _status(exc):
        """Return the card status word, or 'failed' for non-card exceptions."""
        # pySim wraps failed numeric-FID probes in RuntimeError.
        while exc is not None:
            sw = getattr(exc, "sw_actual", None)
            if isinstance(sw, str):
                return sw.lower()
            exc = exc.__cause__
        return "failed"

    @classmethod
    def _error(cls, exc):
        """Describe failures without including payload-bearing exception text."""
        # Exception messages from decoders can contain personal data.
        if isinstance(exc, FileSelectionError):
            return str(exc)
        status = cls._status(exc)
        meanings = {"6982": "security status not satisfied", "6983": "authentication blocked",
                    "6a82": "file not found", "9404": "file not found"}
        return meanings.get(status, type(exc).__name__) + (f" (SW={status})" if status != "failed" else "")

    def file_data(self, file, probe=False):
        """Yield (record, tag, raw_hex, status, error) from the selected EF.

        Reads are bounded to 65535 bytes or 255 records. Unknown record counts
        terminate at record-not-found; reaching the bound is an explicit error.
        Security denial stops record iteration, while other known-count record
        failures preserve subsequent reads. This method does not select file.
        """
        transparent, records, objects = self._file_types()
        if isinstance(file, transparent):
            try:
                size = self.channel.selected_file_size()
                if not probe and (size is None or not 0 <= size <= 65535):
                    yield None, None, "", "failed", "transparent file size unavailable or exceeds 65535 bytes"
                    return
                raw, sw = self.channel.read_binary(length=1 if probe else size)
                yield None, None, raw, sw, ""
            except Exception as exc:
                yield None, None, "", self._status(exc), self._error(exc)
        elif isinstance(file, records):
            count = self.channel.selected_file_num_of_rec()
            if count is not None and (not isinstance(count, int) or not 0 <= count <= 255):
                yield None, None, "", "failed", "invalid record count"
                return
            if count == 0:
                return
            for number in range(1, (1 if probe else count if count is not None else 255) + 1):
                try:
                    raw, sw = self.channel.read_record(number)
                    yield number, None, raw, sw, ""
                except Exception as exc:
                    status = self._status(exc)
                    if count is None and status in ("9402", "6a83"):
                        return
                    yield number, None, "", status, self._error(exc)
                    if status in ("6982", "6983") or count is None:
                        return
            if not probe and count is None:
                yield None, None, "", "failed", "unknown record count: reached 255-record limit"
        elif isinstance(file, objects):
            for tag in self.channel.retrieve_tags():
                try:
                    raw, sw = self.channel.retrieve_data(tag)
                    yield None, tag, raw, sw, ""
                except Exception as exc:
                    yield None, tag, "", self._status(exc), self._error(exc)
        else:
            yield None, None, "", "failed", "unsupported file structure"

    def records(self, path):
        """Select path and yield (number, raw_hex, decoder, error) per record.

        Failed reads yield empty raw data. A security denial stops the file's
        iteration after one error; other failures continue for known counts.
        """
        self.channel.select(path)
        count = self.channel.selected_file_num_of_rec()
        file = self.channel.selected_file
        if count is not None and (not isinstance(count, int) or not 0 <= count <= 255):
            raise CardError(f"{path}: invalid record count {count}")
        for number in range(1, (count if count is not None else 255) + 1):
            try:
                raw, _ = self.channel.read_record(number)
                yield number, raw, file, None
            except Exception as exc:
                status = self._status(exc)
                if count is None and status in ("9402", "6a83"):
                    return
                yield number, "", file, str(exc)
                # Security state applies to the EF, so retrying each slot is wasteful.
                if status in ("6982", "6983") or count is None:
                    return

    def record(self, path, number):
        """Select and decode one numbered record; propagate read/decode errors."""
        self.channel.select(path)
        raw, _ = self.channel.read_record(number)
        return raw, self.channel.selected_file.decode_record_hex(raw, number)

    def objects(self, path):
        """Select a BER-TLV EF and yield (tag, full_raw_tlv, error) per object."""
        self.channel.select(path)
        for tag in self.channel.retrieve_tags():
            try:
                raw, _ = self.channel.retrieve_data(tag)
                yield tag, raw, None
            except Exception as exc:
                yield tag, "", str(exc)
