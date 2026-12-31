import sqlite3
import tempfile
import unittest
from pathlib import Path

import yaml

from folio import (
    BindError,
    Catalog,
    CatalogError,
    Database,
    ExecutionError,
    Result,
    ResultError,
    WriteResult,
)


class WriteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE items (
                id INTEGER PRIMARY KEY, owner INTEGER, name TEXT UNIQUE
            );
            CREATE TABLE children (
                parent INTEGER REFERENCES items(id) DEFERRABLE INITIALLY DEFERRED
            );
        """)
        (self.root / "_predicates.yml").write_text("owned: '{alias}.owner = :owner'")
        self.create = {
            "operation": "insert",
            "sql": "INSERT INTO items(owner, name) VALUES (:owner, :name)",
        }
        self.db = self.database(
            create=self.create,
            rename={
                "operation": "update",
                "sql": "UPDATE items AS i SET name = :name WHERE {{use:owned(i)}} AND i.id = :id",
            },
            remove={
                "operation": "delete",
                "sql": "DELETE FROM items AS i WHERE {{use:owned(i)}} AND i.id IN (:ids[])",
            },
            names={"sql": "SELECT name FROM items ORDER BY id"},
        )

    def database(self, **entries):
        (self.root / "items.yml").write_text(yaml.safe_dump(entries))
        return Database(self.conn, Catalog(self.root))

    def names(self):
        return [
            row[0] for row in self.conn.execute("SELECT name FROM items ORDER BY id")
        ]

    def test_scoped_writes_and_generated_id(self):
        text = "O'Brien -- :owner"
        result = self.db.execute("items.create", owner=7, name=text)
        self.assertEqual(result, WriteResult(1, 1))
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.db.run("items.names"), Result([{"name": text}]))
        self.assertEqual(
            self.db.execute("items.rename", id=1, owner=8, name="other"), WriteResult(0)
        )
        self.assertEqual(
            self.db.execute("items.rename", id=1, owner=7, name="new"), WriteResult(1)
        )
        self.db.execute("items.create", owner=8, name="keep")
        self.assertEqual(self.names(), ["new", "keep"])
        self.assertEqual(
            self.db.execute("items.remove", owner=7, ids=[1, 2]), WriteResult(1)
        )
        self.assertEqual(self.names(), ["keep"])

    def test_insert_metadata_ignores_stale_ids_and_drains_count_changes(self):
        self.conn.executescript("""
            CREATE TABLE "by name" (name TEXT PRIMARY KEY) WITHOUT ROWID;
            PRAGMA count_changes = ON;
        """)
        db = self.database(
            create=self.create,
            named={
                "operation": "insert",
                "sql": 'INSERT /* INTO ignored */ INTO main."by name" VALUES (:name)',
            },
        )
        self.assertEqual(
            db.execute("items.create", owner=1, name="first"), WriteResult(1, 1)
        )
        self.assertEqual(db.execute("items.named", name="next"), WriteResult(1))

    def test_ignored_inserts_and_upserts_do_not_report_stale_ids(self):
        db = self.database(
            create=self.create,
            ignore={
                "operation": "insert",
                "sql": self.create["sql"].replace("INSERT", "INSERT OR IGNORE"),
            },
            upsert={
                "operation": "insert",
                "sql": self.create["sql"]
                + " ON CONFLICT(name) DO UPDATE SET owner = excluded.owner",
            },
        )
        db.execute("items.create", owner=7, name="first")
        db.execute("items.create", owner=9, name="second")
        self.assertEqual(
            db.execute("items.ignore", owner=8, name="first"), WriteResult(0)
        )
        self.assertEqual(
            db.execute("items.upsert", owner=8, name="first"), WriteResult(1)
        )

    def test_returning_shapes_and_no_match(self):
        db = self.database(
            create=self.create
            | {"sql": self.create["sql"] + " RETURNING id", "result": "value"},
            rename={
                "operation": "update",
                "sql": "UPDATE items SET name = :name WHERE id = :id RETURNING id, name",
                "result": "row",
            },
            remove={
                "operation": "delete",
                "sql": "DELETE FROM items WHERE owner = :owner RETURNING name",
            },
        )
        self.assertEqual(db.execute("items.create", owner=7, name="first"), 1)
        self.assertIsNone(db.execute("items.rename", id=2, name="other"))
        self.assertEqual(
            db.execute("items.rename", id=1, name="new"), {"id": 1, "name": "new"}
        )
        self.assertEqual(db.execute("items.remove", owner=7), Result([{"name": "new"}]))

    def test_returning_validation_rolls_back_before_leaving_the_call(self):
        self.conn.executescript("INSERT INTO items(name) VALUES ('first'), ('second');")
        for clause, shape in [("id", "row"), ("id, name", "value"), ("id, id", "rows")]:
            db = self.database(
                remove={
                    "operation": "delete",
                    "result": shape,
                    "sql": f"DELETE FROM items WHERE id > 0 RETURNING {clause}",
                }
            )
            with self.subTest(shape=shape), self.assertRaises(ResultError):
                db.execute("items.remove")
            self.assertEqual(self.names(), ["first", "second"])

    def test_cte_write_uses_sqlite_change_count(self):
        db = self.database(
            create=self.create,
            change={
                "operation": "update",
                "with": "WITH mine AS (SELECT i.id FROM items i WHERE {{use:owned(i)}})",
                "sql": "UPDATE items SET owner = :new_owner WHERE id IN (SELECT id FROM mine)",
            },
        )
        db.execute_many(
            "items.create", [{"name": name, "owner": 7} for name in ("a", "b")]
        )
        self.assertEqual(
            db.execute("items.change", owner=7, new_owner=8), WriteResult(2)
        )
        self.assertEqual(
            db.execute("items.change", owner=7, new_owner=8), WriteResult(0)
        )

    def test_compile_only_and_method_boundaries(self):
        query = self.db.catalog.compile("items.rename", id=1, owner=7, name="first")
        self.assertEqual(query.operation, "update")
        self.assertEqual(query.params, ("first", 7, 1))
        traces = []
        self.conn.set_trace_callback(traces.append)
        with self.assertRaises(BindError):
            self.db.run("items.create", owner=7, name="first")
        with self.assertRaises(BindError):
            self.db.count("items.create", owner=7, name="first")
        with self.assertRaises(BindError):
            self.db.execute("items.names")
        with self.assertRaises(BindError):
            self.db.execute_many("items.names", [])
        readonly = Database(self.conn, self.db.catalog, read_only=True)
        with self.assertRaises(ExecutionError):
            readonly.execute("items.create", owner=7, name="first")
        with self.assertRaises(ExecutionError):
            readonly.execute_many("items.create", [{"owner": 7, "name": "first"}])
        self.assertEqual(traces, [])
        self.assertEqual(readonly.run("items.names"), Result([]))

    def test_entire_batch_is_validated_before_sql(self):
        traces = []
        self.conn.set_trace_callback(traces.append)
        self.assertEqual(self.db.execute_many("items.create", []), WriteResult(0))
        for invalid in ({"owner": 8}, {"name": "x", "owner": 7, "extra": 1}, "x"):
            with self.subTest(invalid=invalid), self.assertRaises(BindError):
                self.db.execute_many(
                    "items.create", [{"owner": 7, "name": "abc"}, invalid]
                )
        db = self.database(
            create=self.create | {"sql": self.create["sql"] + " RETURNING id"}
        )
        with self.assertRaises(BindError):
            db.execute_many("items.create", [{"owner": 7, "name": "abc"}])
        self.assertEqual(traces, [])

    def test_batch_aggregates_rowcounts_with_different_list_lengths(self):
        rows = ({"name": name, "owner": 7} for name in ("a", "b", "c"))
        self.assertEqual(self.db.execute_many("items.create", rows), WriteResult(3))
        result = self.db.execute_many(
            "items.remove", [{"owner": 7, "ids": [3]}, {"owner": 7, "ids": [1, 2]}]
        )
        self.assertEqual(result, WriteResult(3))
        self.assertEqual(self.names(), [])

    def test_failed_batch_preserves_outer_work(self):
        self.conn.execute("INSERT INTO items(name) VALUES ('caller')")
        with self.assertRaises(ExecutionError) as caught:
            self.db.execute_many("items.create", [{"owner": 7, "name": "secret"}] * 2)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(caught.exception.driver_error, "IntegrityError")
        self.assertFalse(caught.exception.operational)
        self.assertEqual(self.names(), ["caller"])
        self.assertTrue(self.conn.in_transaction)
        with self.db.transaction():
            self.db.execute("items.create", owner=8, name="inner")
        self.conn.rollback()
        self.assertEqual(self.names(), [])

    def test_nested_failure_can_be_caught_and_outer_block_committed(self):
        with self.db.transaction() as db:
            db.execute("items.create", owner=7, name="first")
            with self.assertRaisesRegex(ValueError, "abort"), db.transaction():
                db.execute("items.create", owner=7, name="second")
                raise ValueError("abort")
            db.execute("items.create", owner=7, name="third")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.names(), ["first", "third"])

    def test_outer_rollback_also_undoes_successful_inner_calls(self):
        self.conn.isolation_level = None
        with self.assertRaises(ExecutionError), self.db.transaction():
            self.db.execute("items.create", owner=7, name="first")
            self.db.execute_many("items.create", [{"owner": 7, "name": "second"}])
            self.db.execute("items.create", owner=7, name="first")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.names(), [])

    def test_deferred_constraint_failure_rolls_back_at_commit(self):
        db = self.database(
            child={
                "operation": "insert",
                "sql": "INSERT INTO children VALUES (:parent)",
            }
        )
        with self.assertRaises(ExecutionError), db.transaction():
            db.execute("items.child", parent=99)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM children").fetchone()[0], 0
        )

    def test_writes_require_explicit_operation_and_outer_where(self):
        for entry in (
            {"sql": "INSERT INTO items(name) VALUES ('a')"},
            {"operation": "insert", "sql": "DELETE FROM items WHERE id = 1"},
            {
                "operation": "update",
                "sql": "UPDATE items SET name = 'WHERE' /* WHERE */",
            },
            {
                "operation": "update",
                "sql": "UPDATE items SET name = (SELECT name FROM items WHERE id = 1)",
            },
            {
                "operation": "delete",
                "sql": "DELETE FROM items",
                "with": "WITH x AS (SELECT id FROM items WHERE id = 1)",
            },
            {"operation": "delete", "sql": "DELETE FROM items -- WHERE id = 1"},
            {"operation": "delete", "sql": "DELETE FROM items", "allow_all": "true"},
            {
                "operation": "delete",
                "sql": "DELETE FROM items WHERE id = 1; DELETE FROM items",
            },
            {
                "operation": "delete",
                "sql": "DELETE FROM items WHERE id = 1",
                "result": "row",
            },
            {
                "operation": "delete",
                "sql": "DELETE FROM items WHERE id = 1",
                "filters": {},
            },
            {"operation": "select", "sql": "SELECT 1", "allow_all": True},
            self.create | {"allow_all": True},
        ):
            with self.subTest(entry=entry), self.assertRaises(CatalogError):
                self.database(bad=entry).catalog.validate()

    def test_bulk_write_is_opt_in_per_definition(self):
        self.conn.executescript("INSERT INTO items(name) VALUES ('first'), ('second');")
        db = self.database(
            clear={"operation": "delete", "sql": "DELETE FROM items", "allow_all": True}
        )
        self.assertEqual(db.execute("items.clear"), WriteResult(2))
        self.assertEqual(self.names(), [])
