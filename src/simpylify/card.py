"""The only interface to pySim's runtime and reader APIs."""

from argparse import Namespace
from contextlib import contextmanager
import logging
import sys


class CardError(Exception):
    """Card setup or communication failed."""


def select_reader(readers, index):
    if not readers:
        raise CardError("No PC/SC readers found")
    if index < 0 or index >= len(readers):
        raise CardError(f"Reader index {index} is out of range (found {len(readers)})")
    return index


@contextmanager
def open_card(index=0):
    # pySim log messages can contain card data, including raw APDU responses.
    logging.getLogger("pySim").setLevel(logging.CRITICAL + 1)
    root = logging.getLogger()
    root_level = root.level
    try:
        from smartcard.System import readers
        from pySim.app import init_card
        from pySim.transport.pcsc import PcscSimLink
    except ImportError as exc:
        raise CardError("Install pyscard and Osmocom pySim and its dependencies") from exc
    finally:
        # Importing pySim.log changes the root logger's level.
        root.setLevel(root_level)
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
    def __init__(self, channel):
        self.channel = channel

    def files(self, probe=False):
        """Walk known files, skipping descendants of unselectable directories."""
        from pySim.filesystem import CardADF, CardDF

        def walk(file, blocked=None):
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
                    if isinstance(file, self._file_types()[2]):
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

    @staticmethod
    def _file_types():
        from pySim.filesystem import TransparentEF, LinFixedEF, BerTlvEF
        return TransparentEF, LinFixedEF, BerTlvEF

    @staticmethod
    def _status(exc):
        sw = getattr(exc, "sw_actual", None)
        return sw.lower() if isinstance(sw, str) else "failed"

    @classmethod
    def _error(cls, exc):
        # Exception messages from decoders can contain personal data.
        status = cls._status(exc)
        meanings = {"6982": "security status not satisfied", "6983": "authentication blocked",
                    "6a82": "file not found", "9404": "file not found"}
        return meanings.get(status, type(exc).__name__) + (f" (SW={status})" if status != "failed" else "")

    def file_data(self, file, probe=False):
        """Read the currently selected EF without decoding or authentication."""
        transparent, records, objects = self._file_types()
        if isinstance(file, transparent):
            try:
                size = self.channel.selected_file_size()
                if not probe and (size is None or not 0 <= size <= 65535):
                    raise CardError("Transparent file size unavailable or exceeds 65535 bytes")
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
                if count is None and getattr(exc, "sw_actual", "").lower() in ("9402", "6a83"):
                    return
                yield number, "", file, str(exc)
                if count is None:
                    return

    def record(self, path, number):
        self.channel.select(path)
        raw, _ = self.channel.read_record(number)
        return raw, self.channel.selected_file.decode_record_hex(raw, number)

    def objects(self, path):
        self.channel.select(path)
        for tag in self.channel.retrieve_tags():
            try:
                raw, _ = self.channel.retrieve_data(tag)
                yield tag, raw, None
            except Exception as exc:
                yield tag, "", str(exc)
