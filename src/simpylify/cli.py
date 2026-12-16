"""Command-line entry point."""

import argparse
from collections import Counter
import logging
from pathlib import Path
import re

from .card import CardError, check_dependencies, open_card
from .exporters.csv import (CSVSchemaError, contains_card_id, sanitize_spreadsheet_value,
                            validate_csv, write_csv)
from .extractors import contacts, multimedia, sms, inventory, files


def status_counts(rows):
    """Count explicitly reported non-success status words per row."""
    counts = Counter()
    for row in rows:
        statuses = set()
        for field in ("select_status", "read_status"):
            value = row.get(field)
            if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{4}", value):
                statuses.add(value.lower())
        error = row.get("decoding_error")
        if isinstance(error, str):
            statuses.update(match.lower() for match in
                            re.findall(r"\bSW=([0-9a-fA-F]{4})\b", error, re.IGNORECASE))
        statuses.discard("9000")
        counts.update(statuses)
    return counts


def error_row_counts(rows):
    """Group rows with decoding errors without disclosing their contents."""
    counts = Counter()
    for row in rows:
        error = row.get("decoding_error")
        if not isinstance(error, str) or not error:
            continue
        statuses = status_counts([row])
        if statuses.keys() & {"6982", "6983"}:
            kind = "access denied"
        elif statuses.keys() & {"6a82", "9404"}:
            kind = "file not found"
        elif error.startswith("decode failed ("):
            kind = "decode failed"
        else:
            kind = "other"
        counts[kind] += 1
    return counts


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
    csv_mode = result.add_mutually_exclusive_group()
    csv_mode.add_argument("--spreadsheet-safe", action="store_true", dest="spreadsheet_safe", default=True,
                          help="prefix potentially formula-like text (default)")
    csv_mode.add_argument("--raw-csv", action="store_false", dest="spreadsheet_safe",
                          help="preserve raw text; unsafe to open in spreadsheets")
    result.add_argument("--dry-run", action="store_true",
                        help="validate existing CSVs and show selected outputs without accessing a card")
    result.add_argument("--check-dependencies", action="store_true",
                        help="check required pySim and PC/SC entry points without accessing a card")
    result.add_argument("--verbose", action="store_true", help="show diagnostic details")
    return result


def main(argv=None):
    """Extract selected categories and return 0 on success, 1 on any failure.

    No category flags select all modes. Existing exports are checked before
    opening the reader; each category already containing the card ID is skipped.
    Individual category failures do not stop later categories. Logs contain
    counts/types rather than extracted payloads or card identifiers.
    Argparse handles invalid arguments by raising SystemExit with status 2.
    """
    args = parser().parse_args(argv)
    if args.card_id is not None and not args.card_id.strip():
        parser().error("--card-id must not be empty")
    if (args.spreadsheet_safe and args.card_id is not None and
            sanitize_spreadsheet_value(args.card_id) != args.card_id):
        parser().error("--card-id cannot start with a spreadsheet formula prefix in spreadsheet-safe mode")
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
        if args.check_dependencies:
            check_dependencies()
            print("Required pySim and PC/SC entry points are present; revision and full compatibility are not verified")
            return 0
        for name, module in selected.items():
            try:
                validate_csv(args.output / (name + ".csv"), ("card_id", *module.COLUMNS))
            except CSVSchemaError as exc:
                logging.error("%s.csv: %s; use a new output directory or archive the old file",
                              name, exc)
                return 1
        if args.dry_run:
            for name in selected:
                print(f"{name}: planned -> {args.output / (name + '.csv')}")
            print("Dry run: no card access or export performed")
            return 0
        args.output.mkdir(parents=True, exist_ok=True)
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
                              ({"card_id": card_id, **row} for row in rows),
                              spreadsheet_safe=args.spreadsheet_safe)
                    print(f"{name}: {len(rows)} records, {len(errors)} errors -> {output}")
                    statuses = status_counts(rows)
                    if statuses:
                        summary = ", ".join(f"{status}={count}" for status, count in sorted(statuses.items()))
                        print(f"{name}: status rows: {summary}")
                    error_rows = error_row_counts(rows)
                    if error_rows:
                        summary = ", ".join(f"{kind}={count}" for kind, count in sorted(error_rows.items()))
                        print(f"{name}: error rows: {summary}")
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
                message == "Installed Osmocom pySim is incompatible: required entry points are missing" or
                message == "Unable to read a valid ICCID; use --card-id to supply a label" or
                message.startswith("Reader index ") and " is out of range (found " in message):
            logging.error("%s", message)
        else:
            logging.error("Card or reader operation failed (%s); details withheld", type(exc.__cause__ or exc).__name__)
        return 1
    except OSError as exc:
        logging.error("%s", exc)
        return 1
