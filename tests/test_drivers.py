"""Opt-in integration tests. Only temporary tables on test connections are used."""

import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

from folio import BindError, Catalog, Database, ExecutionError, Page, Sort


class DriverChecks:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.conn = self.connect()
        self.addCleanup(self.conn.close)
        with self.conn.cursor() as cursor:
            cursor.execute(f"""CREATE TEMPORARY TABLE folio_items (
                id INTEGER {self.identity} PRIMARY KEY, owner INTEGER,
                label VARCHAR(80) UNIQUE NOT NULL
            )""")
        (root / "_predicates.yml").write_text("owned: '{alias}.owner = :owner'")
        sql = "INSERT INTO folio_items (owner, label) VALUES (:owner, :label)"
        (root / "items.yml").write_text(
            yaml.safe_dump(
                {
                    "add": {"operation": "insert", "sql": sql},
                    "key": {
                        "operation": "insert",
                        "sql": sql + " RETURNING id",
                        "result": "value",
                    },
                    "rename": {
                        "operation": "update",
                        "sql": "UPDATE folio_items SET label=:label WHERE id = :id",
                    },
                    "remove": {
                        "operation": "delete",
                        "sql": "DELETE FROM folio_items WHERE id IN (:ids[])",
                    },
                    "all_items": {
                        "sql": "SELECT id, label FROM folio_items ORDER BY id"
                    },
                    "size": {
                        "sql": "SELECT COUNT(*) FROM folio_items",
                        "result": "value",
                    },
                    "special": {"sql": self.special, "result": "row"},
                    "search": {
                        "with": "WITH mine AS (SELECT id, label FROM folio_items i WHERE {{use:owned(i)}})",
                        "sql": "SELECT label FROM mine WHERE label LIKE 'a%'\n{{filters}}\n{{order}}\n{{page}}",
                        "count": "SELECT COUNT(*) FROM mine WHERE label LIKE 'a%'\n{{filters}}",
                        "filters": {"selection": "AND id IN (:ids[])"},
                        "sort": {"label": "label", "id": "id"},
                        "default_sort": ["id ASC"],
                    },
                }
            )
        )
        self.db = Database(self.conn, Catalog(root))

    def add(self, *labels):
        return self.db.execute_many(
            "items.add", ({"owner": 1, "label": s} for s in labels)
        )

    def test_driver_sql_and_parameters(self):
        text = "a%_ ' :ignored ? %s"
        row = self.db.run("items.special", text=text)
        self.assertEqual(row["label"], text)
        self.assertEqual(row["literal"], "100% ? :not_a_bind")
        self.assertEqual(row["remainder"], 1)
        self.assertEqual(self.add("alpha", "beta", "apple").rowcount, 3)
        self.db.execute("items.add", owner=2, label="another")
        page = self.db.run(
            "items.search",
            owner=1,
            ids=[1, 2, 3, 4],
            page=Page(1, 1, True),
            sort=Sort.desc("label"),
        )
        self.assertEqual(page.rows, [{"label": "apple"}])
        self.assertEqual(page.total, 2)
        self.assertEqual(self.db.count("items.search", owner=1, ids=[3]), 1)

    def test_stream_with_filters_and_page(self):
        self.add("alpha", "apple", "beta")
        with self.db.cursor(
            "items.search", owner=1, ids=[1, 2, 3], page=Page(2, 1)
        ) as rows:
            self.assertEqual(list(rows), [{"label": "apple"}])

    def test_write_metadata(self):
        result = self.db.execute("items.add", owner=1, label="first")
        self.assertEqual(result.rowcount, 1)
        if self.db.catalog.dialect == "mysql":
            self.assertEqual(result.last_id, 1)
            with self.assertRaises(BindError):
                self.db.execute("items.key", owner=1, label="second")
        else:
            self.assertIsNone(result.last_id)
            self.assertEqual(self.db.execute("items.key", owner=1, label="second"), 2)
        self.assertEqual(
            self.db.execute("items.rename", id=1, label="updated").rowcount, 1
        )
        self.assertEqual(self.db.execute("items.remove", ids=[1, 3]).rowcount, 1)

    def test_rollback_and_nested_batch(self):
        with self.db.transaction():
            self.add("keep")
            with self.assertRaises(ExecutionError) as error:
                self.add("secret", "secret")
            self.assertNotIn("secret", str(error.exception))
            self.assertEqual(self.db.run("items.size"), 1)
        with self.assertRaises(ValueError), self.db.transaction():
            self.add("rollback")
            raise ValueError("abort")
        self.assertEqual(self.db.run("items.size"), 1)

    def test_stream_stops_early_and_connection_remains_usable(self):
        self.add(*(str(i) for i in range(530)))
        with self.db.cursor("items.all_items") as records:
            self.assertEqual(next(records), {"id": 1, "label": "0"})
            with self.assertRaises(ExecutionError):
                self.db.run("items.size")
        self.assertEqual(list(records), [])
        self.assertEqual(self.db.run("items.size"), 530)
        with self.db.cursor("items.all_items") as records:
            self.assertEqual(sum(1 for _ in records), 530)


@unittest.skipUnless(os.getenv("FOLIO_POSTGRES_DSN"), "set FOLIO_POSTGRES_DSN")
class PostgresTest(DriverChecks, unittest.TestCase):
    identity = "GENERATED ALWAYS AS IDENTITY"
    special = """SELECT :text::text AS label, $q$100% ? :not_a_bind$q$ AS literal,
                 7 % 3 AS remainder, '{"x":1}'::jsonb ? 'x' AS present"""

    def connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(
            os.environ["FOLIO_POSTGRES_DSN"], autocommit=True, row_factory=dict_row
        )

    def test_caller_owns_transaction(self):
        with self.conn.transaction(force_rollback=True):
            self.add("temp")
            self.assertEqual(self.db.run("items.size"), 1)
        self.assertEqual(self.db.run("items.size"), 0)


@unittest.skipUnless(os.getenv("FOLIO_MYSQL_URL"), "set FOLIO_MYSQL_URL")
class MySQLTest(DriverChecks, unittest.TestCase):
    identity = "AUTO_INCREMENT"
    special = """SELECT :text AS label, '100% ? :not_a_bind' AS `literal`,
                 7 % 3 AS remainder # :not_a_bind"""

    def connect(self):
        import pymysql

        url = urlsplit(os.environ["FOLIO_MYSQL_URL"])
        return pymysql.connect(
            host=url.hostname,
            port=url.port or 3306,
            user=unquote(url.username),
            password=unquote(url.password or ""),
            database=url.path[1:],
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
        )

    def test_caller_owns_transaction(self):
        self.conn.begin()
        self.add("temp")
        self.conn.rollback()
        self.assertEqual(self.db.run("items.size"), 0)
        self.conn.autocommit(False)
        self.add("another")
        self.conn.rollback()
        self.assertEqual(self.db.run("items.size"), 0)
