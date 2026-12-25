"""Lazy, file-level loading of named SQL statements."""

import re
from functools import cached_property
from pathlib import Path

import yaml

from .compiler import DIALECTS, IDENTIFIER, Predicate, Query, predicate
from .errors import BindError, CatalogError
from .spec import QuerySpec, resolve
from .statement import Statement, statement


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


class Catalog:
    """Resolve dotted names relative to a trusted directory of YAML files."""

    def __init__(self, root: str | Path, *, dialect: str = "sqlite"):
        if dialect not in DIALECTS:
            raise CatalogError(f"unsupported SQL dialect: {dialect}")
        self.dialect = dialect
        self._root = Path(root).resolve()
        if not self._root.is_dir():
            raise CatalogError(f"missing catalog directory: {root}")
        self._files: dict[str, dict[str, Statement]] = {}

    def for_dialect(self, dialect: str) -> "Catalog":
        """Keep dialect-specific compiled statements separate across connections."""
        return self if dialect == self.dialect else Catalog(self._root, dialect=dialect)

    @cached_property
    def _predicates(self) -> dict[str, Predicate]:
        path = self._root / "_predicates.yml"
        if path.is_symlink():
            raise CatalogError(f"unexpected symlink: {path}")
        if not path.exists():
            return {}
        definitions = _load(path)
        try:
            return {
                key: predicate(f"_predicates.{key}", sql, self.dialect)
                for key, sql in definitions.items()
            }
        except CatalogError as exc:
            raise CatalogError(f"{path}: {exc}") from exc

    def _file(self, domain: str) -> dict[str, Statement]:
        if domain not in self._files:
            path = self._root
            parts = domain.split(".")
            parts[-1] += ".yml"
            for part in parts:
                path /= part
                if path.is_symlink():
                    raise CatalogError(f"unexpected symlink: {path}")
            # Publish only complete files. A broken sibling invalidates the whole file.
            entries = _load(path)
            predicates = self._predicates
            try:
                self._files[domain] = {
                    key: statement(f"{domain}.{key}", entry, predicates, self.dialect)
                    for key, entry in entries.items()
                }
            except CatalogError as exc:
                raise CatalogError(f"{path}: {exc}") from exc
        return self._files[domain]

    def compile(self, name: str | QuerySpec, /, **params: object) -> Query:
        """Bind values to one statement, leaving transaction control to the caller."""
        name, params = resolve(name, params)
        return self._lookup(name).bind(params)

    def compile_count(self, name: str | QuerySpec, /, **params: object) -> Query:
        """Bind the explicit count with the same filters as the listing."""
        name, params = resolve(name, params)
        return self._lookup(name).bind(params, count_only=True)

    def _lookup(self, name: str) -> Statement:
        if not re.fullmatch(rf"{IDENTIFIER}(?:\.{IDENTIFIER})+", name):
            raise CatalogError(f"invalid statement name: {name!r}")
        domain, key = name.rsplit(".", 1)
        entries = self._file(domain)
        if key not in entries:
            raise CatalogError(f"unknown statement: {name}")
        return entries[key]

    def validate(self) -> list[str]:
        """Load the full catalog and return all statement names in sorted order."""
        _ = self._predicates
        names = []
        for path in sorted(self._root.rglob("*")):
            if path.is_symlink():
                raise CatalogError(f"unexpected symlink: {path}")
            if path.is_dir() or path.suffix.lower() not in {".yml", ".yaml"}:
                continue
            if path == self._root / "_predicates.yml":
                continue
            parts = path.relative_to(self._root).with_suffix("").parts
            if path.suffix != ".yml" or not all(
                re.fullmatch(IDENTIFIER, p) for p in parts
            ):
                raise CatalogError(f"invalid catalog path: {path}")
            domain = ".".join(parts)
            # A full check covers even statements that normal lazy lookup never runs.
            for query in self._file(domain).values():
                try:
                    query.check_dialect(self.dialect)
                except BindError as exc:
                    raise CatalogError(f"{path}: {exc}") from exc
                names.append(query.name)
        return sorted(names)
