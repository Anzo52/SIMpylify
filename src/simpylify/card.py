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
