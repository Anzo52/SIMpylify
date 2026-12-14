"""The only interface to pySim's runtime and reader APIs."""

from argparse import Namespace
from contextlib import contextmanager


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
    try:
        from smartcard.System import readers
        from pySim.app import init_card
        from pySim.transport.pcsc import PcscSimLink
    except ImportError as exc:
        raise CardError("Install pyscard and Osmocom pySim and its dependencies") from exc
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
            try:
                link.disconnect()
            except Exception:
                pass


class PySimCard:
    def __init__(self, channel):
        self.channel = channel

    def records(self, path):
        self.channel.select(path)
        count = self.channel.selected_file_num_of_rec()
        if count is None:
            raise CardError(f"{path}: record count unavailable")
        file = self.channel.selected_file
        for number in range(1, count + 1):
            try:
                raw, _ = self.channel.read_record(number)
                yield number, raw, file, None
            except Exception as exc:
                yield number, "", file, str(exc)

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
