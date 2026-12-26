"""Lazy, file-level loading of named SQL statements."""

import re
from pathlib import Path
from typing import Any, overload

import yaml

from .compiler import DIALECTS, IDENTIFIER, Predicate, Query, predicate
from .errors import BindError, CatalogError
from .spec import QuerySpec, resolve
from .statement import Statement, StatementInfo, statement
from .stub import render_stub

_UNKNOWN_PREDICATE = re.compile(rf"unknown predicate '({IDENTIFIER})'$")


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        # PyYAML normally lets a later definition silently replace earlier SQL.
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or not re.fullmatch(IDENTIFIER, key):
                raise CatalogError(
                    f"invalid key {key!r} on line {key_node.start_mark.line + 1}"
                )
            if key in result:
                raise CatalogError(
                    f"duplicate key {key!r} on line {key_node.start_mark.line + 1}"
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _load(path: Path) -> dict:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    # PyYAML can raise ValueError directly when converting timestamp-like scalars.
    except (OSError, ValueError, yaml.YAMLError, CatalogError) as exc:
        raise CatalogError(f"{path}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise CatalogError(f"{path}: expected one nonempty mapping")
    return data


def _predicate_sql(name: str, entry: object) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and "sql" in entry:
        unknown = entry.keys() - {"sql", "description"}
        if unknown:
            raise CatalogError(f"{name}: unknown field {min(unknown)!r} for predicate")
        if "description" in entry:
            text = entry["description"]
            if not isinstance(text, str) or not text.strip():
                raise CatalogError(f"{name}: description must be a nonempty string")
        return entry["sql"]
    raise CatalogError(f"{name}: expected SQL string or mapping with sql")


def _predicate_prefix(dir_parts: tuple[str, ...]) -> str:
    return ".".join((*dir_parts, "_predicates"))


class Catalog:
    """Resolve dotted names relative to a trusted directory of YAML files."""

    def __init__(self, root: str | Path, *, dialect: str = "sqlite") -> None:
        if dialect not in DIALECTS:
            raise CatalogError(f"unsupported SQL dialect: {dialect}")
        self.dialect = dialect
        self._root = Path(root).resolve()
        if not self._root.is_dir():
            raise CatalogError(f"missing catalog directory: {root}")
        self._files: dict[str, dict[str, Statement]] = {}
        self._predicate_files: dict[tuple[str, ...], dict[str, Predicate]] = {}

    def for_dialect(self, dialect: str) -> "Catalog":
        """Keep dialect-specific compiled statements separate across connections."""
        return self if dialect == self.dialect else Catalog(self._root, dialect=dialect)

    def _predicate_path(self, dir_parts: tuple[str, ...]) -> Path:
        path = self._root
        for part in dir_parts:
            path /= part
            if path.is_symlink():
                raise CatalogError(f"unexpected symlink: {path}")
        path /= "_predicates.yml"
        if path.is_symlink():
            raise CatalogError(f"unexpected symlink: {path}")
        return path

    def _load_predicate_file(
        self, dir_parts: tuple[str, ...]
    ) -> tuple[dict[str, Predicate], list[str], set[str], bool]:
        """Load one directory's _predicates.yml, collecting every error."""
        try:
            path = self._predicate_path(dir_parts)
        except CatalogError as exc:
            return {}, [str(exc)], set(), True
        if not path.exists():
            return {}, [], set(), False
        try:
            definitions = _load(path)
        except CatalogError as exc:
            return {}, [str(exc)], set(), True

        prefix = _predicate_prefix(dir_parts)
        valid: dict[str, Predicate] = {}
        errors: list[str] = []
        broken: set[str] = set()
        for key, entry in definitions.items():
            full = f"{prefix}.{key}"
            try:
                sql = _predicate_sql(full, entry)
                valid[key] = predicate(full, sql, self.dialect)
            except CatalogError as exc:
                errors.append(f"{path}: {exc}")
                broken.add(key)
        return valid, errors, broken, False

    def _predicates_for(self, dir_parts: tuple[str, ...]) -> dict[str, Predicate]:
        """Resolve root-to-directory predicates lazily, rejecting shadowing."""
        merged: dict[str, Predicate] = {}
        for depth in range(len(dir_parts) + 1):
            scope = dir_parts[:depth]
            if scope not in self._predicate_files:
                valid, errors, _, _ = self._load_predicate_file(scope)
                if errors:
                    raise CatalogError(errors[0])
                self._predicate_files[scope] = valid
            local = self._predicate_files[scope]
            for key, compiled in local.items():
                if key in merged:
                    path = self._root.joinpath(*scope, "_predicates.yml")
                    raise CatalogError(
                        f"{path}: {_predicate_prefix(scope)}.{key}: "
                        f"predicate {key!r} shadows an ancestor predicate"
                    )
                merged[key] = compiled
        return merged

    def _file(self, domain: str) -> dict[str, Statement]:
        if domain not in self._files:
            path = self._root
            parts = domain.split(".")
            dir_parts = tuple(parts[:-1])
            file_parts = [*dir_parts, parts[-1] + ".yml"]
            for part in file_parts:
                path /= part
                if path.is_symlink():
                    raise CatalogError(f"unexpected symlink: {path}")
            # Publish only complete files. A broken sibling invalidates the whole file.
            entries = _load(path)
            predicates = self._predicates_for(dir_parts)
            source = path.relative_to(self._root).as_posix()
            try:
                self._files[domain] = {
                    key: statement(
                        f"{domain}.{key}",
                        entry,
                        predicates,
                        self.dialect,
                        source=source,
                    )
                    for key, entry in entries.items()
                }
            except CatalogError as exc:
                raise CatalogError(f"{path}: {exc}") from exc
        return self._files[domain]

    def compile(self, name: str | QuerySpec[Any], /, **params: object) -> Query:
        """Bind values to one statement, leaving transaction control to the caller."""
        name, params = resolve(name, params)
        return self._lookup(name).bind(params)

    def compile_count(self, name: str | QuerySpec[Any], /, **params: object) -> Query:
        """Bind the explicit count with the same filters as the listing."""
        name, params = resolve(name, params)
        return self._lookup(name).bind(params, count_only=True)

    @overload
    def describe(self, name: None = None) -> list[StatementInfo]: ...

    @overload
    def describe(self, name: str) -> StatementInfo: ...

    def describe(self, name: str | None = None) -> StatementInfo | list[StatementInfo]:
        """Return structured metadata for one statement or the entire catalog."""
        if name is not None:
            return self._lookup(name).describe()
        names = self.validate()
        return [self._lookup(item).describe() for item in names]

    def stub(self) -> str:
        """Generate a PEP 484 typing module for every statement in the catalog."""
        return render_stub(self.describe(), dialect=self.dialect)

    def _lookup(self, name: str) -> Statement:
        if not re.fullmatch(rf"{IDENTIFIER}(?:\.{IDENTIFIER})+", name):
            raise CatalogError(f"invalid statement name: {name!r}")
        domain, key = name.rsplit(".", 1)
        entries = self._file(domain)
        if key not in entries:
            raise CatalogError(f"unknown statement: {name}")
        return entries[key]

    def check(self) -> tuple[list[str], list[str]]:
        """Validate the full catalog and return (sorted_names, errors)."""
        errors: list[str] = []
        predicate_scopes: list[tuple[str, ...]] = []
        query_files: list[tuple[Path, tuple[str, ...]]] = []

        for path in sorted(self._root.rglob("*")):
            if path.is_symlink():
                errors.append(f"unexpected symlink: {path}")
                continue
            if path.is_dir() or path.suffix.lower() not in {".yml", ".yaml"}:
                continue
            rel = path.relative_to(self._root)
            dir_parts = rel.parent.parts
            stem = rel.stem
            if stem == "_predicates":
                if path.suffix != ".yml" or not all(
                    re.fullmatch(IDENTIFIER, part) for part in dir_parts
                ):
                    errors.append(f"invalid catalog path: {path}")
                    continue
                predicate_scopes.append(dir_parts)
                continue
            parts = rel.with_suffix("").parts
            if path.suffix != ".yml" or not all(
                re.fullmatch(IDENTIFIER, part) for part in parts
            ):
                errors.append(f"invalid catalog path: {path}")
                continue
            query_files.append((path, parts))

        # Load every _predicates.yml ancestor-first so broken predicates never
        # block diagnostics for sibling predicates or statement files.
        scope_local: dict[tuple[str, ...], dict[str, Predicate]] = {}
        scope_broken: dict[tuple[str, ...], set[str]] = {}
        scope_unreadable: dict[tuple[str, ...], bool] = {}

        for scope in sorted(set(predicate_scopes), key=lambda p: (len(p), p)):
            if scope in self._predicate_files:
                valid = self._predicate_files[scope]
                local_errors: list[str] = []
                broken: set[str] = set()
                unreadable = False
            else:
                valid, local_errors, broken, unreadable = self._load_predicate_file(
                    scope
                )
            errors.extend(local_errors)
            scope_local[scope] = valid
            scope_broken[scope] = broken
            scope_unreadable[scope] = unreadable

        def resolve_scope(
            dir_parts: tuple[str, ...],
            *,
            record_shadow: bool,
        ) -> tuple[dict[str, Predicate], set[str], bool, bool]:
            merged: dict[str, Predicate] = {}
            broken: set[str] = set()
            unreadable = False
            shadowed = False
            for depth in range(len(dir_parts) + 1):
                scope = dir_parts[:depth]
                unreadable = unreadable or scope_unreadable.get(scope, False)
                broken.update(scope_broken.get(scope, ()))
                local = scope_local.get(scope, {})
                for key, compiled in local.items():
                    if key in merged:
                        shadowed = True
                        if record_shadow and scope == dir_parts:
                            path = self._root.joinpath(*scope, "_predicates.yml")
                            errors.append(
                                f"{path}: {_predicate_prefix(scope)}.{key}: "
                                f"predicate {key!r} shadows an ancestor predicate"
                            )
                        continue
                    merged[key] = compiled
            return merged, broken, unreadable, shadowed

        for scope in sorted(set(predicate_scopes), key=lambda p: (len(p), p)):
            _, broken, unreadable, shadowed = resolve_scope(scope, record_shadow=True)
            if not broken and not unreadable and not shadowed:
                self._predicate_files[scope] = scope_local[scope]

        names: list[str] = []
        for path, parts in query_files:
            domain = ".".join(parts)
            if domain in self._files:
                for query in self._files[domain].values():
                    try:
                        query.check_dialect(self.dialect)
                    except BindError as exc:
                        errors.append(f"{path}: {exc}")
                    else:
                        names.append(query.name)
                continue
            dir_parts = parts[:-1]
            predicates, broken_predicates, unreadable_predicates, shadowed = (
                resolve_scope(dir_parts, record_shadow=False)
            )
            source = path.relative_to(self._root).as_posix()
            try:
                entries = _load(path)
            except CatalogError as exc:
                errors.append(str(exc))
                continue
            loaded: dict[str, Statement] = {}
            file_ok = True
            for key, entry in entries.items():
                try:
                    query = statement(
                        f"{domain}.{key}",
                        entry,
                        predicates,
                        self.dialect,
                        source=source,
                    )
                    query.check_dialect(self.dialect)
                except (CatalogError, BindError) as exc:
                    file_ok = False
                    match = _UNKNOWN_PREDICATE.search(str(exc))
                    if match and (
                        unreadable_predicates or match.group(1) in broken_predicates
                    ):
                        continue
                    errors.append(f"{path}: {exc}")
                else:
                    loaded[key] = query
                    names.append(query.name)
            if (
                file_ok
                and not broken_predicates
                and not unreadable_predicates
                and not shadowed
            ):
                self._files[domain] = loaded
        return sorted(names), errors

    def validate(self) -> list[str]:
        """Load the full catalog and return all statement names in sorted order."""
        names, errors = self.check()
        if errors:
            raise CatalogError(errors[0])
        return names
