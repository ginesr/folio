"""Synchronous driver differences. Optional drivers load only when used."""

import sqlite3
from contextlib import closing, contextmanager
from uuid import uuid4

from .errors import ExecutionError


def adapter_for(connection):
    if isinstance(connection, sqlite3.Connection):
        return SQLite(connection, sqlite3)
    # Check the base classes too, e.g. a custom psycopg Connection subclass.
    modules = {cls.__module__.split(".")[0] for cls in type(connection).__mro__}
    if "psycopg" in modules:
        import psycopg  # ty: ignore[import-not-found]

        if isinstance(connection, psycopg.Connection):
            return Postgres(connection, psycopg)
    if "pymysql" in modules:
        import pymysql  # ty: ignore[import-not-found]

        if isinstance(connection, pymysql.connections.Connection):
            return MySQL(connection, pymysql)
    if "MySQLdb" in modules:
        import MySQLdb  # ty: ignore[import-not-found]
        import MySQLdb.connections  # ty: ignore[import-not-found]
        import MySQLdb.cursors  # ty: ignore[import-not-found]

        if isinstance(connection, MySQLdb.connections.Connection):
            return MySQLdbAdapter(connection, MySQLdb)
    if "mysql" in modules:
        import mysql.connector  # ty: ignore[import-not-found]
        import mysql.connector.abstracts  # ty: ignore[import-not-found]

        if isinstance(connection, mysql.connector.abstracts.MySQLConnectionAbstract):
            return MySQLConnector(connection, mysql.connector)
    raise TypeError(
        "expected a sqlite3, psycopg, PyMySQL, MySQLdb or mysql-connector-python connection"
    )


class Adapter:
    def __init__(self, connection, driver):
        self.connection = connection
        self.driver = driver

    def cursor(self, stream=False):
        raise NotImplementedError

    def control(self, sql):
        with closing(self.cursor()) as cursor:
            cursor.execute(sql)

    def write(self, cursor, query):
        cursor.execute(query.sql, query.params)
        return cursor.rowcount

    def insert_id(self, cursor, statement):
        return None

    @contextmanager
    def errors(self, name):
        try:
            yield
        except self.driver.Error as exc:
            # Driver text can contain bound data. Keep the diagnostic code only.
            code = (
                getattr(exc, "sqlite_errorname", None)
                or getattr(exc, "sqlstate", None)
                or getattr(exc, "errno", None)
            )
            if not code and exc.args and isinstance(exc.args[0], int):
                code = exc.args[0]
            error_type = type(exc).__name__
            op_type = getattr(self.driver, "OperationalError", None)
            operational = isinstance(op_type, type) and isinstance(exc, op_type)
            raise ExecutionError(
                f"{name}: {code or error_type}",
                statement=name,
                code=code,
                driver_error=error_type,
                operational=operational,
            ) from None


class SQLite(Adapter):
    dialect = "sqlite"

    def cursor(self, stream=False):
        cursor = self.connection.cursor()
        cursor.row_factory = None
        return cursor

    @contextmanager
    def transaction(self):
        # SQLite resolves repeated savepoint names to the innermost active one.
        self.control("SAVEPOINT folio")
        try:
            yield
            self.control("RELEASE folio")
        except BaseException:
            if self.connection.in_transaction:
                self.control("ROLLBACK TO folio")
                self.control("RELEASE folio")
            raise

    def write(self, cursor, query):
        cursor.execute(query.sql, query.params)
        if cursor.description:
            # PRAGMA count_changes delays the final rowcount.
            cursor.fetchall()
        if cursor.rowcount == -1:
            # Python's sqlite3 reports -1 for DML prefixed with WITH.
            return cursor.execute("SELECT changes()").fetchone()[0]
        return cursor.rowcount

    def insert_id(self, cursor, statement):
        # WITHOUT ROWID inserts retain the previous insert ID.
        if not statement.target or sqlite3.sqlite_version_info < (3, 37):
            return None
        schema, table = statement.target
        rowid = cursor.lastrowid
        matches = cursor.execute(
            "SELECT wr FROM pragma_table_list(?) WHERE (? IS NULL OR schema = ? COLLATE NOCASE)",
            (table, schema, schema),
        ).fetchall()
        return rowid if matches == [(0,)] else None


class Postgres(Adapter):
    dialect = "postgres"

    def cursor(self, stream=False):
        # Named cursors fetch from the server on demand.
        name = "folio_" + uuid4().hex if stream else ""
        return self.connection.cursor(name, row_factory=self.driver.rows.tuple_row)

    def transaction(self):
        return self.connection.transaction()


class _MySQLBase(Adapter):
    dialect = "mysql"

    def insert_id(self, cursor, statement):
        if "UPDATE" not in statement.sql.outer:
            return cursor.lastrowid or None
        return None

    @contextmanager
    def _savepoint(self):
        point = "folio_" + uuid4().hex
        self.control(f"SAVEPOINT {point}")
        try:
            yield
            self.control(f"RELEASE SAVEPOINT {point}")
        except BaseException:
            self.control(f"ROLLBACK TO SAVEPOINT {point}")
            self.control(f"RELEASE SAVEPOINT {point}")
            raise


class MySQL(_MySQLBase):
    """Adapter for PyMySQL connections."""

    def cursor(self, stream=False):
        cursors = self.driver.cursors
        return self.connection.cursor(cursors.SSCursor if stream else cursors.Cursor)

    @contextmanager
    def transaction(self):
        conn = self.connection
        # PyMySQL doesn't refresh server_status on every SELECT. When autocommit
        # is off the caller owns the transaction, even after a read.
        in_trans = self.driver.constants.SERVER_STATUS.SERVER_STATUS_IN_TRANS
        nested = not conn.get_autocommit() or conn.server_status & in_trans
        if nested:
            with self._savepoint():
                yield
            return
        conn.begin()
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


class MySQLdbAdapter(_MySQLBase):
    """Adapter for mysqlclient (MySQLdb) connections."""

    def __init__(self, connection, driver):
        super().__init__(connection, driver)
        self._tx_depth = 0

    def cursor(self, stream=False):
        cursors = self.driver.cursors
        return self.connection.cursor(cursors.SSCursor if stream else cursors.Cursor)

    @contextmanager
    def transaction(self):
        conn = self.connection
        # mysqlclient does not expose server_status; when autocommit is off the
        # caller owns the outer transaction, and _tx_depth tracks nested blocks.
        nested = not conn.get_autocommit() or self._tx_depth > 0
        if nested:
            with self._savepoint():
                yield
            return
        conn.begin()
        self._tx_depth += 1
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            self._tx_depth -= 1


class _DrainingCursor:
    """Drain unread rows in bounded batches before closing an unbuffered cursor."""

    def __init__(self, cursor, connection):
        self._cursor = cursor
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __iter__(self):
        return iter(self._cursor)

    def close(self):
        try:
            if getattr(self._connection, "unread_result", False):
                while self._cursor.fetchmany(256):
                    pass
        finally:
            self._cursor.close()


class MySQLConnector(_MySQLBase):
    """Adapter for mysql-connector-python connections (pure Python and C ext)."""

    def cursor(self, stream=False):
        cursor = self.connection.cursor(buffered=not stream, dictionary=False)
        return _DrainingCursor(cursor, self.connection) if stream else cursor

    @contextmanager
    def transaction(self):
        conn = self.connection
        nested = bool(conn.in_transaction) or not conn.autocommit
        if nested:
            with self._savepoint():
                yield
            return
        conn.start_transaction()
        try:
            yield
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
