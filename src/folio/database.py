"""Materialize SQLite reads on the application's connection."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass

from .catalog import Catalog
from .compiler import Query
from .errors import ExecutionError, ResultError


@dataclass(frozen=True)
class Result:
    rows: list[dict[str, object]]
    total: int | None = None


class Database:
    def __init__(self, connection: sqlite3.Connection, catalog: Catalog):
        self.connection = connection
        self.catalog = catalog

    def run(self, name: str, /, **params: object):
        """Return a Result, an optional row or a single value as declared in YAML."""
        query = self.catalog.compile(name, **params)
        rows = self._fetch(name, query)
        if query.result != "rows":
            return rows
        total = self._total(name, query.count) if query.count else None
        return Result(rows, total)

    def count(self, name: str, /, **params: object) -> int:
        """Execute only the explicit count query for a listing."""
        return self._total(name, self.catalog.compile_count(name, **params))

    def _total(self, name: str, query: Query) -> int:
        value = self._fetch(f"{name}.count", query)
        if type(value) is not int or value < 0:
            raise ResultError(f"{name}: count must be a nonnegative integer")
        return value

    def _fetch(self, name: str, query: Query):
        try:
            with closing(self.connection.cursor()) as cursor:
                # Override application row factories only for this cursor.
                cursor.row_factory = None
                cursor.execute(query.sql, query.params)
                columns = [column[0] for column in cursor.description]
                if len(columns) != len(set(columns)):
                    raise ResultError(f"{name}: duplicate column names")
                if query.result == "rows":
                    return [dict(zip(columns, row, strict=True)) for row in cursor]

                rows = cursor.fetchmany(2)
                if len(rows) > 1:
                    raise ResultError(f"{name}: expected at most one row")
                if query.result == "row":
                    return dict(zip(columns, rows[0], strict=True)) if rows else None
                if not rows or len(columns) != 1:
                    raise ResultError(f"{name}: expected exactly one cell")
                return rows[0][0]
        except sqlite3.Error as exc:
            # Driver diagnostics may contain values supplied by the caller.
            code = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise ExecutionError(f"{name}: {code}") from None
