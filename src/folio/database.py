"""Run named statements on the application's connection."""

from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass

from .adapters import adapter_for
from .catalog import Catalog
from .compiler import Query
from .errors import BindError, ExecutionError, ResultError
from .spec import QuerySpec, resolve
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
        connection,
        catalog: Catalog,
        *,
        read_only: bool = False,
    ):
        self.connection = connection
        self._adapter = adapter_for(connection)
        self.catalog = catalog.for_dialect(self._adapter.dialect)
        self._streaming = False
        self.read_only = read_only

    def run(self, name: str | QuerySpec, /, **params: object):
        """Return a Result, an optional row or a single value as declared in YAML."""
        spec = name if isinstance(name, QuerySpec) else None
        name, params = resolve(name, params)
        query = self.catalog._lookup(name).bind(params)
        if query.operation != "select":
            raise BindError(f"{name}: use execute for writes")
        result = self._fetch(name, query)
        return spec.transform(result, self) if spec is not None else result

    def count(self, name: str | QuerySpec, /, **params: object) -> int:
        """Execute only the explicit count query for a listing."""
        name, params = resolve(name, params)
        return self._total(
            name, self.catalog._lookup(name).bind(params, count_only=True)
        )

    def _write_statement(self, name: str) -> Statement:
        if self.read_only:
            raise ExecutionError(f"{name}: database is read-only")
        statement = self.catalog._lookup(name)
        if statement.operation == "select":
            raise BindError(f"{name}: use run for reads")
        if statement.result and self._adapter.dialect == "mysql":
            raise BindError(f"{name}: MySQL does not support RETURNING")
        return statement

    def execute(self, name: str | QuerySpec, /, **params: object):
        """Run one write, returning metadata or the declared RETURNING shape."""
        spec = name if isinstance(name, QuerySpec) else None
        name, params = resolve(name, params)
        statement = self._write_statement(name)
        query = statement.bind(params)
        with self.transaction():
            if query.result:
                result = self._fetch(name, query)
            else:
                with self._cursor(name) as cursor:
                    count = self._adapter.write(cursor, query)
                    last_id = None
                    if count and query.operation == "insert":
                        last_id = self._adapter.insert_id(cursor, statement)
                    result = WriteResult(count, last_id)
            return spec.transform(result, self) if spec is not None else result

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
            return WriteResult(
                sum(self._adapter.write(cursor, query) for query in queries)
            )

    @contextmanager
    def transaction(self):
        """Commit the outermost scope, or nest inside an existing transaction."""
        self._check_available()
        with self._adapter.errors("transaction"), self._adapter.transaction():
            yield self

    def _check_available(self):
        if self._streaming:
            raise ExecutionError("close the active stream before reusing the database")

    @contextmanager
    def _cursor(self, name: str, *, stream=False):
        self._check_available()
        with (
            self._adapter.errors(name),
            closing(self._adapter.cursor(stream)) as cursor,
        ):
            yield cursor

    @contextmanager
    def cursor(self, name: str | QuerySpec, /, **params: object):
        """Yield a bounded-memory iterator of dictionaries within a with block."""
        name, params = resolve(name, params)
        query = self.catalog._lookup(name).bind(params)
        if query.operation != "select" or query.result != "rows" or query.count:
            raise BindError(f"{name}: streaming requires a rows read without totals")
        # PostgreSQL named cursors live inside a transaction.
        scope = (
            self.transaction() if self._adapter.dialect == "postgres" else nullcontext()
        )
        with scope, self._cursor(name, stream=True) as cursor:
            cursor.execute(query.sql, query.params)
            columns = _columns(name, cursor)
            self._streaming = True
            try:
                with closing(_stream(cursor, columns)) as rows:
                    yield rows
            finally:
                self._streaming = False

    def _total(self, name: str, query: Query) -> int:
        value = self._fetch(f"{name}.count", query)
        if type(value) is not int or value < 0:
            raise ResultError(f"{name}: count must be a nonnegative integer")
        return value

    def _fetch(self, name: str, query: Query):
        with self._cursor(name) as cursor:
            cursor.execute(query.sql, query.params)
            columns = _columns(name, cursor)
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


def _columns(name, cursor):
    columns = [column[0] for column in cursor.description]
    if len(columns) != len(set(columns)):
        raise ResultError(f"{name}: duplicate column names")
    return columns


def _stream(cursor, columns):
    while batch := cursor.fetchmany(256):
        for row in batch:
            yield dict(zip(columns, row, strict=True))
