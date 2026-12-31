"""Run named statements synchronously on the application's connection."""

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from time import perf_counter
from typing import Any, overload

from .adapters import adapter_for
from .catalog import Catalog
from .compiler import Query
from .errors import BindError, ExecutionError, ResultError
from .pagination import Page, Sort
from .spec import QuerySpec, resolve
from .statement import Statement

type Row = dict[str, Any]
type QueryObserver = Callable[["QueryEvent"], object]


@dataclass(frozen=True)
class Result[T]:
    rows: list[T]
    total: int | None = None


@dataclass(frozen=True)
class WriteResult:
    rowcount: int
    last_id: int | None = None


@dataclass(frozen=True)
class QueryEvent:
    """Post-execution telemetry for one query call (never includes bound values)."""

    statement: str
    operation: str
    dialect: str
    duration_ms: float
    rowcount: int | None = None
    batch_size: int | None = None
    streaming: bool = False
    sql: str | None = None
    error: str | None = None


def _error_label(exc: BaseException) -> str:
    if isinstance(exc, ExecutionError) and exc.code is not None:
        return str(exc.code)
    return type(exc).__name__


class Database:
    def __init__(
        self,
        connection: Any,
        catalog: Catalog,
        *,
        read_only: bool = False,
        on_query: QueryObserver | None = None,
    ) -> None:
        if on_query is not None and not callable(on_query):
            raise TypeError("on_query must be callable")
        self.connection = connection
        self._adapter = adapter_for(connection)
        self.catalog = catalog.for_dialect(self._adapter.dialect)
        self._streaming = False
        self.read_only = read_only
        self._on_query = on_query

    def _emit(
        self,
        statement: str,
        operation: str,
        started: float,
        *,
        rowcount: int | None = None,
        batch_size: int | None = None,
        streaming: bool = False,
        sql: str | None = None,
        error: str | None = None,
    ) -> None:
        if self._on_query is None:
            return
        event = QueryEvent(
            statement=statement,
            operation=operation,
            dialect=self._adapter.dialect,
            duration_ms=(perf_counter() - started) * 1000.0,
            rowcount=rowcount,
            batch_size=batch_size,
            streaming=streaming,
            sql=sql,
            error=error,
        )
        try:
            self._on_query(event)
        except Exception:
            # Never let telemetry callbacks abort commits, cause retries, or mask DB errors.
            pass

    @overload
    def run[R](
        self,
        name: QuerySpec[R],
        /,
        *,
        page: Page | None = ...,
        sort: Sort | None = ...,
    ) -> R: ...

    @overload
    def run(self, name: str, /, **params: object) -> Any: ...

    def run(self, name: str | QuerySpec[Any], /, **params: object) -> Any:
        """Return a Result, an optional row or a single value as declared in YAML."""
        spec = name if isinstance(name, QuerySpec) else None
        name, params = resolve(name, params)
        query = self.catalog._lookup(name).bind(params)
        if query.operation != "select":
            raise BindError(f"{name}: use execute for writes")
        result = self._fetch(name, query)
        return spec.transform(result, self) if spec is not None else result

    def count(self, name: str | QuerySpec[Any], /, **params: object) -> int:
        """Execute only the explicit count query for a listing."""
        name, params = resolve(name, params)
        return self._total(
            name, self.catalog._lookup(name).bind(params, count_only=True)
        )

    def _write_statement(self, name: str) -> Statement:
        if self.read_only:
            raise ExecutionError(f"{name}: database is read-only", statement=name)
        statement = self.catalog._lookup(name)
        if statement.operation == "select":
            raise BindError(f"{name}: use run for reads")
        statement.check_dialect(self._adapter.dialect)
        return statement

    @overload
    def execute[R](self, name: QuerySpec[R], /) -> R: ...

    @overload
    def execute(self, name: str, /, **params: object) -> Any: ...

    def execute(self, name: str | QuerySpec[Any], /, **params: object) -> Any:
        """Run one write, returning metadata or the declared RETURNING shape."""
        spec = name if isinstance(name, QuerySpec) else None
        name, params = resolve(name, params)
        statement = self._write_statement(name)
        query = statement.bind(params)
        with self.transaction():
            if query.result:
                result = self._fetch(name, query)
            else:
                started = perf_counter() if self._on_query is not None else 0.0
                try:
                    with self._cursor(name) as cursor:
                        count = self._adapter.write(cursor, query)
                        last_id = None
                        if count and query.operation == "insert":
                            last_id = self._adapter.insert_id(cursor, statement)
                        result = WriteResult(count, last_id)
                except BaseException as exc:
                    self._emit(
                        name,
                        query.operation,
                        started,
                        sql=query.sql,
                        error=_error_label(exc),
                    )
                    raise
                self._emit(
                    name,
                    query.operation,
                    started,
                    rowcount=count,
                    sql=query.sql,
                )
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
        started = perf_counter() if self._on_query is not None else 0.0
        sql = queries[0].sql if len({q.sql for q in queries}) == 1 else None
        try:
            with self.transaction(), self._cursor(name) as cursor:
                total = sum(self._adapter.write(cursor, query) for query in queries)
        except BaseException as exc:
            self._emit(
                name,
                statement.operation,
                started,
                batch_size=len(queries),
                sql=sql,
                error=_error_label(exc),
            )
            raise
        self._emit(
            name,
            statement.operation,
            started,
            rowcount=total,
            batch_size=len(queries),
            sql=sql,
        )
        return WriteResult(total)

    @contextmanager
    def transaction(self) -> Generator["Database"]:
        """Commit the outermost scope, or nest inside an existing transaction."""
        self._check_available()
        with self._adapter.errors("transaction"), self._adapter.transaction():
            yield self

    def _check_available(self) -> None:
        if self._streaming:
            raise ExecutionError("close the active stream before reusing the database")

    @contextmanager
    def _cursor(self, name: str, *, stream: bool = False):
        self._check_available()
        with (
            self._adapter.errors(name),
            closing(self._adapter.cursor(stream)) as cursor,
        ):
            yield cursor

    @contextmanager
    def cursor(
        self,
        name: str | QuerySpec[Any],
        /,
        *,
        batch_size: int = 256,
        **params: object,
    ) -> Generator[Iterator[Row]]:
        """Yield a bounded-memory iterator of dictionaries within a with block."""
        if type(batch_size) is not int or batch_size < 1:
            raise BindError("batch_size must be a positive integer")
        name, params = resolve(name, params)
        query = self.catalog._lookup(name).bind(params)
        if query.operation != "select" or query.result != "rows" or query.count:
            raise BindError(f"{name}: streaming requires a rows read without totals")
        # PostgreSQL named cursors live inside a transaction.
        scope = (
            self.transaction() if self._adapter.dialect == "postgres" else nullcontext()
        )
        started = perf_counter() if self._on_query is not None else 0.0
        yielded = 0
        started_stream = False
        error: str | None = None
        try:
            with scope, self._cursor(name, stream=True) as cursor:
                cursor.execute(query.sql, query.params)
                columns = _columns(name, cursor)
                started_stream = True
                self._streaming = True
                try:

                    def counted() -> Generator[Row]:
                        nonlocal yielded
                        for row in _stream(cursor, columns, batch_size):
                            yielded += 1
                            yield row

                    with closing(counted()) as rows:
                        yield rows
                finally:
                    self._streaming = False
        except BaseException as exc:
            error = _error_label(exc)
            raise
        finally:
            self._emit(
                name,
                query.operation,
                started,
                rowcount=yielded if started_stream else None,
                streaming=True,
                sql=query.sql,
                error=error,
            )

    def _total(self, name: str, query: Query) -> int:
        value = self._fetch(f"{name}.count", query)
        if type(value) is not int or value < 0:
            raise ResultError(f"{name}: count must be a nonnegative integer")
        return value

    def _fetch(self, name: str, query: Query) -> Any:
        started = perf_counter() if self._on_query is not None else 0.0
        rows_list: list[Row] | None = None
        output: Any = None
        try:
            with self._cursor(name) as cursor:
                cursor.execute(query.sql, query.params)
                columns = _columns(name, cursor)
                if query.result == "rows":
                    rows_list = [dict(zip(columns, row, strict=True)) for row in cursor]
                    rowcount = len(rows_list)
                else:
                    fetched = cursor.fetchmany(2)
                    if len(fetched) > 1:
                        raise ResultError(f"{name}: expected at most one row")
                    if query.result == "row":
                        output = (
                            dict(zip(columns, fetched[0], strict=True))
                            if fetched
                            else None
                        )
                        rowcount = 1 if output is not None else 0
                    else:
                        if not fetched or len(columns) != 1:
                            raise ResultError(f"{name}: expected exactly one cell")
                        output = fetched[0][0]
                        rowcount = 1
        except BaseException as exc:
            self._emit(
                name,
                query.operation,
                started,
                sql=query.sql,
                error=_error_label(exc),
            )
            raise

        self._emit(
            name,
            query.operation,
            started,
            rowcount=rowcount,
            sql=query.sql,
        )
        if rows_list is not None:
            total = self._total(name, query.count) if query.count else None
            return Result(rows_list, total)
        return output


def _columns(name: str, cursor: Any) -> list[str]:
    columns = [column[0] for column in cursor.description]
    if len(columns) != len(set(columns)):
        raise ResultError(f"{name}: duplicate column names")
    return columns


def _stream(cursor: Any, columns: list[str], batch_size: int = 256) -> Iterator[Row]:
    while batch := cursor.fetchmany(batch_size):
        for row in batch:
            yield dict(zip(columns, row, strict=True))
