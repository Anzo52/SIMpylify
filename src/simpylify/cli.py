"""Command-line entry point."""

import argparse
from collections import Counter
import logging
from pathlib import Path
import re

from .card import CardError, check_dependencies, open_card
from .exporters.csv import (CSVSchemaError, commit_csv, contains_card_id, sanitize_spreadsheet_value,
                            stage_csv, validate_csv)
from .exporters.provenance import (ExportStateError, begin_attempt, output_lock,
                                   pysim_revision, read_state, save_state)
from .extractors import contacts, multimedia, sms, inventory, files
from .storage import StorageError, open_database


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
    result = argparse.ArgumentParser(
        description="Extract accessible SIM records into SQLite (all modes by default)")
    result.add_argument("--reader", type=int, default=0, help="PC/SC reader index (default: 0)")
    persistence = result.add_mutually_exclusive_group()
    persistence.add_argument("--database", type=Path,
                             help="SQLite database (default: ./sim-export/simpylify.db)")
    persistence.add_argument("--output", type=Path,
                             help="legacy direct-CSV output directory (compatibility mode)")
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
    csv_mode.add_argument("--spreadsheet-safe", action="store_true", dest="spreadsheet_safe", default=None,
                          help="CSV only: prefix formula-like text (default with --output)")
    csv_mode.add_argument("--raw-csv", action="store_false", dest="spreadsheet_safe",
                          help="preserve raw text; unsafe to open in spreadsheets")
    result.add_argument("--dry-run", action="store_true",
                        help="validate the database, or legacy CSVs with --output, without card access")
    result.add_argument("--check-dependencies", action="store_true",
                        help="check required pySim and PC/SC entry points without accessing a card")
    result.add_argument("--verbose", action="store_true", help="show diagnostic details")
    return result


def validate_outputs(directory, selected):
    states = {}
    for name, module in selected.items():
        states[name] = read_state(directory, name)
        try:
            validate_csv(directory / (name + ".csv"), ("card_id", *module.COLUMNS))
        except CSVSchemaError as exc:
            raise CSVSchemaError(f"{name}.csv: {exc}; use a new output directory") from exc
    return states


def extract_selected(args, selected, states):
    total_errors = 0
    with open_card(args.reader) as card:
        revision = pysim_revision()
        card_id = args.card_id if args.card_id is not None else card.card_id()
        for name, module in selected.items():
            output = args.output / (name + ".csv")
            attempt = None
            publication_started = False
            try:
                if contains_card_id(output, ("card_id", *module.COLUMNS), card_id):
                    print(f"{name}: skipped (card already present) -> {output}")
                    continue
                state = states[name]
                attempt = begin_attempt(args.output, name, state,
                                        "spreadsheet-safe" if args.spreadsheet_safe else "raw",
                                        revision)
                if name == "files" and args.file_path:
                    rows, errors = module.extract(card, paths=args.file_path)
                else:
                    rows, errors = module.extract(card)
                target = output
                if errors:
                    target = args.output / f"{name}.partial-{attempt['id']}.csv"
                with stage_csv(target, ("card_id", *module.COLUMNS),
                               ({"card_id": card_id, **row} for row in rows),
                               spreadsheet_safe=args.spreadsheet_safe) as staged:
                    publication_started = True
                    commit_csv(staged, target)
                attempt["status"] = "failed" if errors else "complete"
                if errors:
                    attempt["partial_file"] = target.name
                save_state(args.output, name, state)
                print(f"{name}: {len(rows)} records, {len(errors)} errors -> {target}")
                statuses = status_counts(rows)
                if statuses:
                    summary = ", ".join(f"{status}={count}" for status, count in sorted(statuses.items()))
                    print(f"{name}: status rows: {summary}")
                error_rows = error_row_counts(rows)
                if error_rows:
                    summary = ", ".join(f"{kind}={count}" for kind, count in sorted(error_rows.items()))
                    print(f"{name}: error rows: {summary}")
                if errors:
                    logging.warning("%s: %d extraction errors; partial results saved separately",
                                    name, len(errors))
                total_errors += len(errors)
            except (CSVSchemaError, ExportStateError) as exc:
                if attempt is not None and not publication_started:
                    attempt["status"] = "failed"
                    save_state(args.output, name, state)
                total_errors += 1
                logging.error("%s: %s", name, exc)
            except Exception as exc:
                if attempt is not None and not publication_started:
                    attempt["status"] = "failed"
                    save_state(args.output, name, state)
                total_errors += 1
                logging.error("%s: operation failed (%s)%s", name, type(exc).__name__,
                              "; inspect provenance before retrying" if publication_started else "")
    return 1 if total_errors else 0


def extract_to_database(args, selected):
    """Extract one historical session, committing each category independently."""
    total_errors = 0
    with open_database(args.database) as database:
        with open_card(args.reader) as card:
            revision = pysim_revision()
            identity = args.card_id if args.card_id is not None else card.card_id()
            try:
                session = database.begin_session(
                    identity, "label" if args.card_id is not None else "iccid", list(selected),
                    config={"reader": args.reader, "file_paths": list(args.file_path)},
                    pysim_revision=revision)
            except StorageError as exc:
                logging.error("Unable to create extraction session: %s", exc)
                return 1
            for name, module in selected.items():
                try:
                    if name == "files" and args.file_path:
                        rows, errors = module.extract(card, paths=args.file_path)
                    else:
                        rows, errors = module.extract(card)
                    status = database.store_category(session, name, rows, errors)
                    count = len(rows)
                    error_count = next(result["error_count"] for result in
                                       database.category_results(session.id) if result["category"] == name)
                    total_errors += error_count
                    print(f"{name}: {count} records, {error_count} errors "
                          f"(status: {status}) -> {args.database}")
                    statuses = status_counts(rows)
                    if statuses:
                        summary = ", ".join(
                            f"{status}={count}" for status, count in sorted(statuses.items()))
                        print(f"{name}: status rows: {summary}")
                    error_rows = error_row_counts(rows)
                    if error_rows:
                        summary = ", ".join(
                            f"{kind}={count}" for kind, count in sorted(error_rows.items()))
                        print(f"{name}: error rows: {summary}")
                    if error_count:
                        logging.warning("%s: %d extraction errors; partial results saved",
                                        name, error_count)
                except StorageError as exc:
                    total_errors += 1
                    logging.error("%s: %s", name, exc)
                except Exception as exc:
                    total_errors += 1
                    try:
                        database.fail_category(session, name, type(exc).__name__)
                    except StorageError:
                        pass
                    logging.error("%s: extraction failed (%s)", name, type(exc).__name__)
            try:
                status = database.finish_session(session)
                print(f"Session {session.uuid}: {status}")
            except StorageError as exc:
                total_errors += 1
                logging.error("Unable to finalize extraction session: %s", exc)
    return 1 if total_errors else 0


def validate_database(path):
    """Validate an existing database without creating or migrating it."""
    with open_database(path, readonly=True):
        pass


def main(argv=None):
    """Extract selected categories and return 0 on success, 1 on any failure.

    No category flags select all modes. SQLite is the default output; passing
    --output explicitly preserves the legacy direct-to-CSV workflow.
    Individual category failures do not stop later categories. Logs contain
    counts/types rather than extracted payloads or card identifiers.
    Argparse handles invalid arguments by raising SystemExit with status 2.
    """
    args = parser().parse_args(argv)
    if args.card_id is not None and not args.card_id.strip():
        parser().error("--card-id must not be empty")
    csv_mode = args.output is not None
    if not csv_mode:
        args.database = args.database or Path("./sim-export/simpylify.db")
    elif args.database is not None:
        parser().error("--database and --output cannot be used together")
    if csv_mode and args.spreadsheet_safe is None:
        args.spreadsheet_safe = True
    if not csv_mode and args.spreadsheet_safe is not None:
        parser().error("CSV safety options require --output")
    if (csv_mode and args.spreadsheet_safe and args.card_id is not None and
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
        if args.dry_run:
            if csv_mode:
                validate_outputs(args.output, selected)
                for name in selected:
                    print(f"{name}: planned -> {args.output / (name + '.csv')}")
            else:
                validate_database(args.database)
                print(f"Database schema valid: {args.database}")
                for name in selected:
                    print(f"{name}: planned -> {args.database}")
            print("Dry run: no card access or export performed")
            return 0
        if not csv_mode:
            return extract_to_database(args, selected)
        args.output.mkdir(parents=True, exist_ok=True)
        with output_lock(args.output):
            return extract_selected(args, selected, validate_outputs(args.output, selected))
    except (CSVSchemaError, ExportStateError, StorageError) as exc:
        logging.error("%s", exc)
        return 1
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
