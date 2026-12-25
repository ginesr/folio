"""Offline catalog validation for the folio command and python -m folio."""

import argparse
import sys
from pathlib import Path

from .catalog import Catalog
from .compiler import DIALECTS
from .errors import CatalogError


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="folio", description="Check Folio SQL catalogs."
    )
    commands = parser.add_subparsers(required=True)
    validate = commands.add_parser(
        "validate",
        help="validate every definition in a catalog",
        description="Check YAML, placeholders and statement definitions without connecting to a database.",
    )
    validate.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=Path("queries"),
        help="catalog root (default: queries)",
    )
    validate.add_argument(
        "--dialect",
        choices=DIALECTS,
        default="sqlite",
        help="SQL dialect (default: sqlite)",
    )
    validate.add_argument(
        "--list",
        action="store_true",
        dest="list_names",
        help="print validated names, one per line",
    )
    args = parser.parse_args()
    try:
        names = Catalog(args.directory, dialect=args.dialect).validate()
        if not names:
            raise CatalogError(f"{args.directory}: no statements found")
    except (CatalogError, OSError) as exc:
        print(f"folio: {exc}", file=sys.stderr)
        return 1

    if args.list_names:
        print(*names, sep="\n")
    else:
        noun = "statement" if len(names) == 1 else "statements"
        print(f"Validated {len(names)} {noun} in {args.directory} ({args.dialect}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
