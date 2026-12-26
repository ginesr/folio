"""Offline catalog validation, inspection, compilation and stub generation."""

import argparse
import json
import sys
from pathlib import Path

from .catalog import Catalog
from .compiler import DIALECTS, Array
from .errors import BindError, CatalogError, FolioError
from .pagination import Page, Sort, parse_sort_term
from .statement import StatementInfo


def _parse_kv(item: str) -> tuple[str, str]:
    if "=" not in item:
        raise BindError("expected KEY=VALUE for parameter")
    key, value = item.split("=", 1)
    if not key:
        raise BindError("missing parameter name before '='")
    return key, value


def _parse_value(raw: str) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _parse_sort_arg(terms: list[str]) -> Sort:
    parsed: list[tuple[str, str]] = []
    for raw in terms:
        for chunk in raw.split(","):
            piece = chunk.strip()
            if not piece:
                continue
            if ":" in piece and " " not in piece:
                key, direction = piece.split(":", 1)
                piece = f"{key} {direction.upper()}"
            else:
                parts = piece.split()
                if len(parts) >= 2:
                    piece = " ".join([parts[0], *(p.upper() for p in parts[1:])])
            try:
                parsed.append(parse_sort_term(piece))
            except ValueError:
                raise BindError("invalid --sort term") from None
    return Sort(tuple(parsed))


def _parse_page_arg(raw: str, *, with_total: bool, base: int, max_size: int) -> Page:
    if ":" not in raw:
        raise BindError("expected NUMBER:SIZE for --page")
    left, right = raw.split(":", 1)
    try:
        number = int(left)
        size = int(right)
    except ValueError:
        raise BindError("invalid --page value (expected NUMBER:SIZE)") from None
    return Page(
        number=number,
        size=size,
        with_total=with_total,
        base=base,
        max_size=max_size,
    )


def _format_info(info: StatementInfo) -> str:
    shape = info.result or "write"
    lines = [f"{info.name} ({info.operation}, {shape}) [{info.path}]"]
    if info.description:
        lines.append(f"  description: {info.description}")
    if info.params:
        params = ", ".join(
            f"{key}[]" if kind == "list" else key for key, kind in info.params.items()
        )
        lines.append(f"  params: {params}")
    if info.filters:
        filters = ", ".join(
            f"{name}({', '.join(f'{k}[]' if v == 'list' else k for k, v in binds.items())})"
            for name, binds in info.filters.items()
        )
        lines.append(f"  filters: {filters}")
    if info.sort:
        default = ", ".join(info.default_sort)
        lines.append(f"  sort: {', '.join(info.sort)} (default: {default})")
    if info.paged:
        extra = ", count" if info.has_count else ""
        lines.append(f"  page: max_size={info.max_page_size}{extra}")
    if info.operation in ("update", "delete") and info.allow_all:
        lines.append("  allow_all: true")
    return "\n".join(lines)


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        catalog = Catalog(args.directory, dialect=args.dialect)
        names, errors = catalog.check()
    except (CatalogError, OSError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "directory": str(args.directory),
                        "dialect": args.dialect,
                        "statements": [],
                        "errors": [str(exc)],
                    },
                    indent=2,
                )
            )
        else:
            print(f"folio: {exc}", file=sys.stderr)
        return 1

    if not errors and not names:
        errors = [f"{args.directory}: no statements found"]

    if errors:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "directory": str(args.directory),
                        "dialect": args.dialect,
                        "statements": names,
                        "errors": errors,
                    },
                    indent=2,
                )
            )
        else:
            for error in errors:
                print(f"folio: {error}", file=sys.stderr)
        return 1

    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "directory": str(args.directory),
                    "dialect": args.dialect,
                    "statements": names,
                    "errors": [],
                },
                indent=2,
            )
        )
    elif args.list_names:
        print(*names, sep="\n")
    else:
        noun = "statement" if len(names) == 1 else "statements"
        print(f"Validated {len(names)} {noun} in {args.directory} ({args.dialect}).")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    try:
        catalog = Catalog(args.directory, dialect=args.dialect)
        if args.statement:
            stmt = catalog._lookup(args.statement)
            stmt.check_dialect(args.dialect)
            info = stmt.describe()
            if args.as_json:
                payload = {"ok": True, "dialect": args.dialect, **info.to_dict()}
                print(json.dumps(payload, indent=2))
            else:
                print(_format_info(info))
        else:
            infos = catalog.describe()
            if not infos:
                raise CatalogError(f"{args.directory}: no statements found")
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "directory": str(args.directory),
                            "dialect": args.dialect,
                            "statements": [item.to_dict() for item in infos],
                        },
                        indent=2,
                    )
                )
            else:
                print("\n\n".join(_format_info(item) for item in infos))
    except (FolioError, OSError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "directory": str(args.directory),
                        "dialect": args.dialect,
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            print(f"folio: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_compile(args: argparse.Namespace) -> int:
    try:
        catalog = Catalog(args.directory, dialect=args.dialect)
        stmt = catalog._lookup(args.statement)
        stmt.check_dialect(args.dialect)
        params: dict[str, object] = {}
        if args.params_json is not None:
            try:
                loaded = json.loads(args.params_json)
            except json.JSONDecodeError:
                raise BindError("invalid --params JSON") from None
            if not isinstance(loaded, dict):
                raise BindError("--params must be a JSON object")
            params.update(loaded)
        for item in args.param:
            key, raw = _parse_kv(item)
            params[key] = _parse_value(raw)
        for item in args.str_param:
            key, raw = _parse_kv(item)
            params[key] = raw
        for item in args.array_param:
            key, raw = _parse_kv(item)
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError:
                raise BindError(
                    f"invalid JSON list for --array-param {key!r}"
                ) from None
            params[key] = Array(loaded)
        if args.sort:
            params["sort"] = _parse_sort_arg(args.sort)
        if args.page:
            max_size = (
                args.max_page_size
                if args.max_page_size is not None
                else stmt.max_page_size
            )
            params["page"] = _parse_page_arg(
                args.page,
                with_total=args.with_total,
                base=args.base,
                max_size=max_size,
            )

        query = (
            catalog.compile_count(args.statement, **params)
            if args.count
            else catalog.compile(args.statement, **params)
        )
    except (FolioError, OSError) as exc:
        if args.as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "name": args.statement,
                        "dialect": args.dialect,
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            print(f"folio: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        payload: dict[str, object] = {
            "ok": True,
            "name": args.statement,
            "dialect": args.dialect,
            "operation": query.operation,
            "result": query.result,
            "sql": query.sql,
            "params": list(query.params),
            "count": (
                {"sql": query.count.sql, "params": list(query.count.params)}
                if query.count is not None
                else None
            ),
        }
        print(json.dumps(payload, indent=2))
    else:
        print(query.sql)
        print(f"Params: {list(query.params)!r}")
        if query.count is not None:
            print("\n-- count --")
            print(query.count.sql)
            print(f"Params: {list(query.count.params)!r}")
    return 0


def _cmd_stub(args: argparse.Namespace) -> int:
    try:
        catalog = Catalog(args.directory, dialect=args.dialect)
        names = catalog.validate()
        if not names:
            raise CatalogError(f"{args.directory}: no statements found")
        content = catalog.stub()
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(content, encoding="utf-8")
            noun = "statement" if len(names) == 1 else "statements"
            print(f"Wrote stubs for {len(names)} {noun} to {args.output}.")
        else:
            sys.stdout.write(content)
    except (FolioError, OSError) as exc:
        print(f"folio: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="folio", description="Check, inspect and compile Folio SQL catalogs."
    )
    commands = parser.add_subparsers(dest="command", required=True)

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
    validate.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="output validation result as JSON",
    )
    validate.set_defaults(handler=_cmd_validate)

    inspect_cmd = commands.add_parser(
        "inspect",
        help="describe catalog statements, parameters, filters and sorting",
        description="Show structured metadata for every statement or one named statement.",
    )
    inspect_cmd.add_argument(
        "statement",
        nargs="?",
        help="optional dotted statement name to inspect",
    )
    inspect_cmd.add_argument(
        "-d",
        "--dir",
        dest="directory",
        type=Path,
        default=Path("queries"),
        help="catalog root (default: queries)",
    )
    inspect_cmd.add_argument(
        "--dialect",
        choices=DIALECTS,
        default="sqlite",
        help="SQL dialect (default: sqlite)",
    )
    inspect_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="output catalog manifest as JSON",
    )
    inspect_cmd.set_defaults(handler=_cmd_inspect)

    compile_cmd = commands.add_parser(
        "compile",
        help="compile one statement offline with sample parameters",
        description="Bind parameters, filters, sort and pagination without connecting to a database.",
    )
    compile_cmd.add_argument("statement", help="dotted statement name")
    compile_cmd.add_argument(
        "-d",
        "--dir",
        dest="directory",
        type=Path,
        default=Path("queries"),
        help="catalog root (default: queries)",
    )
    compile_cmd.add_argument(
        "--dialect",
        choices=DIALECTS,
        default="sqlite",
        help="SQL dialect (default: sqlite)",
    )
    compile_cmd.add_argument(
        "-p",
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="bind parameter (JSON-parsed, falls back to string; repeatable)",
    )
    compile_cmd.add_argument(
        "--str-param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="bind parameter as a literal string (repeatable)",
    )
    compile_cmd.add_argument(
        "--array-param",
        action="append",
        default=[],
        metavar="KEY=JSON_LIST",
        help="bind native PostgreSQL Array parameter from JSON list (repeatable)",
    )
    compile_cmd.add_argument(
        "--params",
        dest="params_json",
        metavar="JSON",
        help="JSON object of parameters",
    )
    compile_cmd.add_argument(
        "--sort",
        action="append",
        default=[],
        metavar="TERM",
        help="sort term such as 'total DESC' or 'date DESC NULLS LAST' (repeatable)",
    )
    compile_cmd.add_argument(
        "--page",
        metavar="NUMBER:SIZE",
        help="pagination control such as '1:25'",
    )
    compile_cmd.add_argument(
        "--base",
        type=int,
        default=1,
        help="page number base, 0 or 1 (default: 1)",
    )
    compile_cmd.add_argument(
        "--max-page-size",
        type=int,
        default=None,
        help="override maximum allowed page size on Page",
    )
    compile_cmd.add_argument(
        "--with-total",
        action="store_true",
        help="also compile the explicit count query",
    )
    compile_cmd.add_argument(
        "--count",
        action="store_true",
        help="compile only the explicit count query",
    )
    compile_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="output compiled SQL and params as JSON",
    )
    compile_cmd.set_defaults(handler=_cmd_compile)

    stub_cmd = commands.add_parser(
        "stub",
        help="generate typed Python protocols from a catalog",
        description="Emit PEP 484 Protocol definitions with overloads for every statement.",
    )
    stub_cmd.add_argument(
        "-d",
        "--dir",
        dest="directory",
        type=Path,
        default=Path("queries"),
        help="catalog root (default: queries)",
    )
    stub_cmd.add_argument(
        "--dialect",
        choices=DIALECTS,
        default="sqlite",
        help="SQL dialect (default: sqlite)",
    )
    stub_cmd.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="write generated typing module to a file instead of stdout",
    )
    stub_cmd.set_defaults(handler=_cmd_stub)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
