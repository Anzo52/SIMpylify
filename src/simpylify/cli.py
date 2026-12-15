"""Command-line entry point."""

import argparse
import logging
from pathlib import Path

from .card import CardError, open_card
from .exporters.csv import CSVSchemaError, contains_card_id, validate_csv, write_csv
from .extractors import contacts, multimedia, sms, inventory, files


def parser():
    """Build CLI options for full or explicitly filtered extraction."""
    result = argparse.ArgumentParser(description="Append accessible SIM records to CSV (all modes by default)")
    result.add_argument("--reader", type=int, default=0, help="PC/SC reader index (default: 0)")
    result.add_argument("--output", type=Path, default=Path("./sim-export"),
                        help="output directory (default: ./sim-export)")
    for name in ("contacts", "multimedia", "sms"):
        result.add_argument("--" + name, action="store_true", help=f"extract {name}")
    result.add_argument("--inventory", action="store_true",
                        help="check known card paths and read access without exporting payloads")
    result.add_argument("--files", action="store_true",
                        help="extract and decode accessible known files (sensitive data)")
    result.add_argument("--all", action="store_true",
                        help="run contacts, multimedia, SMS, inventory and generic file extraction")
    result.add_argument("--file-path", action="append", default=[], metavar="PATH",
                        help="also export an explicit MF/ or application path; repeatable (implies --files)")
    result.add_argument("--card-id", metavar="LABEL",
                        help="use a user-supplied card label instead of reading ICCID")
    result.add_argument("--verbose", action="store_true", help="show diagnostic details")
    return result


def main(argv=None):
    """Extract selected categories and return 0 on success, 1 on any failure.

    No category flags select all modes. Existing schemas are checked before
    opening the reader; each category already containing the card ID is skipped.
    Individual category failures do not stop later categories. Logs contain
    counts/types rather than extracted payloads or card identifiers.
    Argparse handles invalid arguments by raising SystemExit with status 2.
    """
    args = parser().parse_args(argv)
    if args.card_id is not None and not args.card_id.strip():
        parser().error("--card-id must not be empty")
    if args.file_path:
        args.files = True
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s: %(message)s")
    modules = {"contacts": contacts, "multimedia": multimedia, "sms": sms,
               "inventory": inventory, "files": files}
    filtered = any(getattr(args, name) for name in modules)
    selected = {name: module for name, module in modules.items()
                if args.all or getattr(args, name) or not filtered}
    try:
        args.output.mkdir(parents=True, exist_ok=True)
        for name, module in selected.items():
            try:
                validate_csv(args.output / (name + ".csv"), ("card_id", *module.COLUMNS))
            except CSVSchemaError as exc:
                logging.error("%s.csv: %s; use a new output directory or archive the old file",
                              name, exc)
                return 1
        total_errors = 0
        with open_card(args.reader) as card:
            card_id = args.card_id if args.card_id is not None else card.card_id()
            for name, module in selected.items():
                output = args.output / (name + ".csv")
                try:
                    if contains_card_id(output, ("card_id", *module.COLUMNS), card_id):
                        print(f"{name}: skipped (card already present) -> {output}")
                        continue
                    if name == "files" and args.file_path:
                        rows, errors = module.extract(card, paths=args.file_path)
                    else:
                        rows, errors = module.extract(card)
                    write_csv(output, ("card_id", *module.COLUMNS),
                              ({"card_id": card_id, **row} for row in rows))
                    print(f"{name}: {len(rows)} records, {len(errors)} errors -> {output}")
                    if errors:
                        logging.warning("%s: %d extraction errors; record details are in the CSV where available",
                                        name, len(errors))
                    total_errors += len(errors)
                except CSVSchemaError as exc:
                    total_errors += 1
                    logging.error("%s.csv: %s; use a new output directory or archive the old file",
                                  name, exc)
                except Exception as exc:
                    total_errors += 1
                    logging.error("%s: operation failed (%s)", name, type(exc).__name__)
        return 1 if total_errors else 0
    except CardError as exc:
        message = str(exc)
        if (message == "No PC/SC readers found" or
                message == "Unsupported card profile" or
                message == "Install pyscard and Osmocom pySim and its dependencies" or
                message == "Unable to read a valid ICCID; use --card-id to supply a label" or
                message.startswith("Reader index ") and " is out of range (found " in message):
            logging.error("%s", message)
        else:
            logging.error("Card or reader operation failed (%s); details withheld", type(exc.__cause__ or exc).__name__)
        return 1
    except OSError as exc:
        logging.error("%s", exc)
        return 1
