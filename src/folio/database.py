"""Run named SQLite statements on the application's connection."""

import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass

from .catalog import Catalog
from .compiler import Query
from .errors import BindError, ExecutionError, ResultError
from .statement import Statement


@dataclass(frozen=True)
class Result:
    rows: list[dict[str, object]]
    total: int | None = None


@dataclass(frozen=True)
class WriteResult:
    rowcount: int
    last_id: int | None = None


class Database:
    def __init__(
        self,
        connection: sqlite3.Connection,
        catalog: Catalog,
        *,
        read_only: bool = False,
    ):
        self.connection = connection
        self.catalog = catalog
        self.read_only = read_only

    def run(self, name: str, /, **params: object):
        """Return a Result, an optional row or a single value as declared in YAML."""
        query = self.catalog.compile(name, **params)
        if query.operation != "select":
            raise BindError(f"{name}: use execute for writes")
        return self._fetch(name, query)

    def count(self, name: str, /, **params: object) -> int:
        """Execute only the explicit count query for a listing."""
        return self._total(name, self.catalog.compile_count(name, **params))

    def _write_statement(self, name: str) -> Statement:
        if self.read_only:
            raise ExecutionError(f"{name}: database is read-only")
        statement = self.catalog._lookup(name)
        if statement.operation == "select":
            raise BindError(f"{name}: use run for reads")
        return statement

    def execute(self, name: str, /, **params: object):
        """Run one write, returning metadata or the declared RETURNING shape."""
        statement = self._write_statement(name)
        query = statement.bind(params)
        with self.transaction():
            if query.result:
                return self._fetch(name, query)
            with self._cursor(name) as cursor:
                count = _write(cursor, query)
                last_id = None
                if count and statement.target:
                    last_id = _insert_id(cursor, *statement.target)
                return WriteResult(count, last_id)

    def execute_many(
        self, name: str, rows: Iterable[Mapping[str, object]]
    ) -> WriteResult:
        """Bind the full batch before executing any writes, then apply it atomically."""
        statement = self._write_statement(name)
        if statement.result:
            raise BindError(f"{name}: use execute for RETURNING")
        queries = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise BindError(f"{name}: expected a mapping per batch item")
            queries.append(statement.bind(dict(row)))
        if not queries:
            return WriteResult(0)
        # Collection binds can produce different SQL lengths within one batch.
        with self.transaction(), self._cursor(name) as cursor:
            return WriteResult(sum(_write(cursor, query) for query in queries))

    @contextmanager
    def transaction(self):
        """Commit the outermost scope, or nest inside an existing transaction."""
        # SQLite resolves repeated savepoint names to the innermost active one.
        self._control("SAVEPOINT folio")
        try:
            yield self
            self._control("RELEASE folio")
        except BaseException:
            # A SQLite conflict policy may already have rolled back the transaction.
            if self.connection.in_transaction:
                self._control("ROLLBACK TO folio")
                self._control("RELEASE folio")
            raise

    def _control(self, sql: str):
        with self._cursor("transaction") as cursor:
            cursor.execute(sql)

    @contextmanager
    def _cursor(self, name: str):
        try:
            with closing(self.connection.cursor()) as cursor:
                # Override application row factories only for this cursor.
                cursor.row_factory = None
                yield cursor
        except sqlite3.Error as exc:
            # Driver diagnostics may contain values supplied by the caller.
            code = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise ExecutionError(f"{name}: {code}") from None

    def _total(self, name: str, query: Query) -> int:
        value = self._fetch(f"{name}.count", query)
        if type(value) is not int or value < 0:
            raise ResultError(f"{name}: count must be a nonnegative integer")
        return value

    def _fetch(self, name: str, query: Query):
        with self._cursor(name) as cursor:
            cursor.execute(query.sql, query.params)
            columns = [column[0] for column in cursor.description]
            if len(columns) != len(set(columns)):
                raise ResultError(f"{name}: duplicate column names")
            if query.result == "rows":
                rows = [dict(zip(columns, row, strict=True)) for row in cursor]
                total = self._total(name, query.count) if query.count else None
                return Result(rows, total)

            rows = cursor.fetchmany(2)
            if len(rows) > 1:
                raise ResultError(f"{name}: expected at most one row")
            if query.result == "row":
                return dict(zip(columns, rows[0], strict=True)) if rows else None
            if not rows or len(columns) != 1:
                raise ResultError(f"{name}: expected exactly one cell")
            return rows[0][0]


def _write(cursor: sqlite3.Cursor, query: Query) -> int:
    cursor.execute(query.sql, query.params)
    if cursor.description:
        # PRAGMA count_changes produces a row that delays the final rowcount.
        cursor.fetchall()
    # Python's sqlite3 reports -1 for DML prefixed with WITH.
    if cursor.rowcount == -1:
        return cursor.execute("SELECT changes()").fetchone()[0]
    return cursor.rowcount


def _insert_id(cursor: sqlite3.Cursor, schema: str | None, table: str) -> int | None:
    # WITHOUT ROWID inserts leave lastrowid set to an unrelated previous insert.
    # Only expose it when SQLite can confirm an unambiguous rowid table.
    if sqlite3.sqlite_version_info < (3, 37):
        return None
    rowid = cursor.lastrowid
    matches = cursor.execute(
        "SELECT wr FROM pragma_table_list(?) WHERE (? IS NULL OR schema = ? COLLATE NOCASE)",
        (table, schema, schema),
    ).fetchall()
    return rowid if matches == [(0,)] else None
