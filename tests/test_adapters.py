"""Unit tests for synchronous MySQL driver adapters without a live server."""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from folio import Catalog, Database, ExecutionError, WriteResult


def _fake_mysqldb():
    root = types.ModuleType("MySQLdb")
    connections = types.ModuleType("MySQLdb.connections")
    cursors = types.ModuleType("MySQLdb.cursors")

    class Error(Exception):
        pass

    class OperationalError(Error):
        pass

    class Cursor:
        def __init__(self, conn):
            self.conn = conn
            self.description = [("id",), ("name",)]
            self.rowcount = 1
            self.lastrowid = 42
            self._rows = [(1, "Ada"), (2, "Grace")]
            self.fetch_sizes = []
            self.closed = False

        def execute(self, sql, params=None):
            self.conn.log.append((type(self).__name__, sql, params))
            if self.conn.fail_on and self.conn.fail_on in sql:
                if self.conn.fail_operational:
                    raise OperationalError("server has gone away")
                raise Error(1062, "Duplicate entry 'secret-value' for key 'email'")

        def fetchmany(self, size=1):
            self.conn.fetch_sizes.append(size)
            batch, self._rows = self._rows[:size], self._rows[size:]
            return batch

        def __iter__(self):
            return iter(self._rows)

        def close(self):
            self.closed = True

    class SSCursor(Cursor):
        pass

    class Connection:
        def __init__(self, *, autocommit=True):
            self._autocommit = autocommit
            self.log = []
            self.fetch_sizes = []
            self.fail_on = None
            self.fail_operational = False

        def get_autocommit(self):
            return self._autocommit

        def cursor(self, cursorclass=None):
            cls = cursorclass or Cursor
            return cls(self)

        def begin(self):
            self.log.append(("conn", "BEGIN", None))

        def commit(self):
            self.log.append(("conn", "COMMIT", None))

        def rollback(self):
            self.log.append(("conn", "ROLLBACK", None))

    Connection.__module__ = "MySQLdb.connections"
    root.Error = Error
    root.OperationalError = OperationalError
    root.connections = connections
    root.cursors = cursors
    connections.Connection = Connection
    cursors.Cursor = Cursor
    cursors.SSCursor = SSCursor
    return {
        "MySQLdb": root,
        "MySQLdb.connections": connections,
        "MySQLdb.cursors": cursors,
    }, Connection


def _fake_mysql_connector():
    mysql_pkg = types.ModuleType("mysql")
    connector = types.ModuleType("mysql.connector")
    abstracts = types.ModuleType("mysql.connector.abstracts")

    class Error(Exception):
        def __init__(self, msg="", *, errno=None, sqlstate=None):
            super().__init__(msg)
            self.msg = msg
            self.errno = errno
            self.sqlstate = sqlstate

    class FakeCursor:
        def __init__(self, conn, *, buffered, dictionary):
            self.conn = conn
            self.buffered = buffered
            self.dictionary = dictionary
            self.description = [("id",), ("name",)]
            self.rowcount = 1
            self.lastrowid = 99
            self._rows = [(i, f"user-{i}") for i in range(1, 301)]
            self.closed = False

        def execute(self, sql, params=None):
            self.conn.log.append(
                (
                    ("stream" if not self.buffered else "buffered"),
                    self.dictionary,
                    sql,
                    params,
                )
            )
            if self.conn.fail_on and self.conn.fail_on in sql:
                raise Error(
                    "Duplicate entry 'secret-value'", errno=1062, sqlstate="23000"
                )
            if not self.buffered and sql.startswith("SELECT"):
                self.conn.unread_result = True

        def fetchmany(self, size=1):
            batch, self._rows = self._rows[:size], self._rows[size:]
            if not self._rows:
                self.conn.unread_result = False
            return batch

        def __iter__(self):
            return iter(self._rows)

        def close(self):
            self.closed = True
            self.conn.closed_cursors.append(self)

    class MySQLConnectionAbstract:
        def __init__(self, *, autocommit=True, in_transaction=False):
            self.autocommit = autocommit
            self.in_transaction = in_transaction
            self.unread_result = False
            self.log = []
            self.closed_cursors = []
            self.fail_on = None

        def cursor(self, *, buffered=True, dictionary=False):
            if self.unread_result:
                raise Error("Unread result found", errno=2053)
            return FakeCursor(self, buffered=buffered, dictionary=dictionary)

        def start_transaction(self):
            self.in_transaction = True
            self.log.append(("conn", False, "START TRANSACTION", None))

        def commit(self):
            self.in_transaction = False
            self.log.append(("conn", False, "COMMIT", None))

        def rollback(self):
            self.in_transaction = False
            self.log.append(("conn", False, "ROLLBACK", None))

    class CMySQLConnection(MySQLConnectionAbstract):
        pass

    MySQLConnectionAbstract.__module__ = "mysql.connector.abstracts"
    CMySQLConnection.__module__ = "mysql.connector.connection_cext"
    mysql_pkg.connector = connector
    connector.Error = Error
    connector.abstracts = abstracts
    abstracts.MySQLConnectionAbstract = MySQLConnectionAbstract
    return {
        "mysql": mysql_pkg,
        "mysql.connector": connector,
        "mysql.connector.abstracts": abstracts,
    }, CMySQLConnection


class MySQLAdaptersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "users.yml").write_text(
            yaml.safe_dump(
                {
                    "list": {"sql": "SELECT id, name FROM users ORDER BY id"},
                    "create": {
                        "operation": "insert",
                        "sql": "INSERT INTO users (name) VALUES (:name)",
                    },
                    "upsert": {
                        "operation": "insert",
                        "sql": (
                            "INSERT INTO users (name) VALUES (:name) "
                            "ON DUPLICATE KEY UPDATE name = VALUES(name)"
                        ),
                    },
                }
            ),
            encoding="utf-8",
        )
        self.catalog = Catalog(self.root)

    def test_unknown_connection_rejected(self):
        with self.assertRaises(TypeError):
            Database(object(), self.catalog)

    def test_mysqldb_adapter_transactions_streaming_insert_id_and_errors(self):
        modules, Connection = _fake_mysqldb()
        with patch.dict(sys.modules, modules):
            conn = Connection(autocommit=True)
            db = Database(conn, self.catalog)
            self.assertEqual(db.catalog.dialect, "mysql")

            # Nested transaction: outermost uses begin/commit, inner uses SAVEPOINT.
            with db.transaction():
                created = db.execute("users.create", name="Ada")
                self.assertEqual(created, WriteResult(1, 42))
                upserted = db.execute("users.upsert", name="Ada")
                self.assertEqual(upserted, WriteResult(1, None))
            ops = [entry[1] for entry in conn.log]
            self.assertEqual(ops[0], "BEGIN")
            self.assertTrue(any(op.startswith("SAVEPOINT folio_") for op in ops))
            self.assertTrue(
                any(op.startswith("RELEASE SAVEPOINT folio_") for op in ops)
            )
            self.assertEqual(ops[-1], "COMMIT")

            # Streaming uses SSCursor and forwards batch_size to fetchmany().
            conn.log.clear()
            conn.fetch_sizes.clear()
            with db.cursor("users.list", batch_size=1) as rows:
                self.assertEqual(next(rows), {"id": 1, "name": "Ada"})
            self.assertEqual(conn.log[0][0], "SSCursor")
            self.assertEqual(conn.fetch_sizes, [1])

            # Caller-owned transaction (autocommit=False) uses SAVEPOINT only.
            caller_conn = Connection(autocommit=False)
            caller_db = Database(caller_conn, self.catalog)
            caller_db.execute("users.create", name="Grace")
            caller_ops = [entry[1] for entry in caller_conn.log]
            self.assertNotIn("BEGIN", caller_ops)
            self.assertNotIn("COMMIT", caller_ops)
            self.assertTrue(any(op.startswith("SAVEPOINT folio_") for op in caller_ops))

            # Driver errors keep error code only and never leak bound values.
            conn.fail_on = "INSERT"
            with self.assertRaises(ExecutionError) as caught:
                db.execute("users.create", name="secret-value")
            self.assertEqual(caught.exception.code, 1062)
            self.assertEqual(caught.exception.statement, "users.create")
            self.assertEqual(caught.exception.driver_error, "Error")
            self.assertFalse(caught.exception.operational)
            self.assertNotIn("secret-value", str(caught.exception))

            # OperationalError with no code is still identifiable for reconnect/retry logic.
            conn.fail_operational = True
            with self.assertRaises(ExecutionError) as caught_op:
                db.execute("users.create", name="secret-value")
            self.assertIsNone(caught_op.exception.code)
            self.assertEqual(caught_op.exception.driver_error, "OperationalError")
            self.assertTrue(caught_op.exception.operational)
            self.assertNotIn("server has gone away", str(caught_op.exception))

    def test_mysql_connector_adapter_drains_streams_and_handles_transactions(self):
        modules, CMySQLConnection = _fake_mysql_connector()
        with patch.dict(sys.modules, modules):
            conn = CMySQLConnection(autocommit=True)
            db = Database(conn, self.catalog)
            self.assertEqual(db.catalog.dialect, "mysql")

            # Early exit from streaming drains unread rows so the connection stays usable.
            with db.cursor("users.list") as rows:
                self.assertEqual(next(rows), {"id": 1, "name": "user-1"})
                self.assertTrue(conn.unread_result)
            self.assertFalse(conn.unread_result)
            self.assertEqual(len(db.run("users.list").rows), 300)
            self.assertEqual(conn.log[0][0], "stream")
            self.assertFalse(conn.log[0][1])
            self.assertEqual(conn.log[1][0], "buffered")

            # Outermost write uses start_transaction/commit, nested uses SAVEPOINT.
            conn.log.clear()
            with db.transaction():
                created = db.execute("users.create", name="Ada")
                self.assertEqual(created, WriteResult(1, 99))
                upserted = db.execute("users.upsert", name="Ada")
                self.assertEqual(upserted, WriteResult(1, None))
            ops = [entry[2] for entry in conn.log]
            self.assertEqual(ops[0], "START TRANSACTION")
            self.assertTrue(any(op.startswith("SAVEPOINT folio_") for op in ops))
            self.assertEqual(ops[-1], "COMMIT")

            # Caller-owned transaction (autocommit=False) never commits outer scope.
            caller_conn = CMySQLConnection(autocommit=False)
            caller_db = Database(caller_conn, self.catalog)
            caller_db.execute("users.create", name="Lin")
            caller_ops = [entry[2] for entry in caller_conn.log]
            self.assertNotIn("START TRANSACTION", caller_ops)
            self.assertNotIn("COMMIT", caller_ops)
            self.assertTrue(any(op.startswith("SAVEPOINT folio_") for op in caller_ops))

            # Driver errors keep sqlstate/errno and never leak bound values.
            conn.fail_on = "INSERT"
            with self.assertRaises(ExecutionError) as caught:
                db.execute("users.create", name="secret-value")
            self.assertEqual(caught.exception.code, "23000")
            self.assertEqual(caught.exception.statement, "users.create")
            self.assertNotIn("secret-value", str(caught.exception))
