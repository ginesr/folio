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
    Page,
    Result,
    ResultError,
    Sort,
)


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE items (id INTEGER PRIMARY KEY, owner, name, price, tag);
            INSERT INTO items VALUES
              (1, 7, 'apple', 20, NULL),
              (2, 7, 'berry', 10, 'b'),
              (3, 7, 'cherry', 20, 'b'),
              (4, 7, '', 0, 'c'),
              (5, 8, 'date', 90, 'b');
        """)
        self.queries = []
        self.conn.set_trace_callback(self.queries.append)
        (self.root / "_predicates.yml").write_text(
            "owned: '{alias}.owner = :owner'\npriced: '{alias}.price = :price'"
        )
        self.listing = {
            "with": "WITH mine AS (SELECT * FROM items i WHERE {{use:owned(i)}})",
            "sql": """SELECT i.id, i.name FROM mine i WHERE i.id >= :low
                {{filters}}
                AND i.id <= :high
                {{order}}
                {{page}}""",
            "count": """SELECT COUNT(*) FROM mine i WHERE i.id <= :high
                {{filters}}
                AND i.id >= :low""",
            "filters": {
                "tag": "AND i.tag IS :tag",
                "selection": "AND i.id IN (:ids[])",
                "name": "AND (i.name = :name OR i.tag = :name)",
                "price": "AND {{use:priced(i)}}",
                "range": "AND i.price BETWEEN :minimum AND :maximum",
            },
            "sort": {"id": "i.id", "name": "lower(i.name)", "price": "i.price"},
            "default_sort": ["price DESC", "id ASC"],
        }
        self.params = {"owner": 7, "low": 1, "high": 9}
        self.db = self.database(search=self.listing)

    def database(self, **statements):
        (self.root / "items.yml").write_text(yaml.safe_dump(statements))
        return Database(self.conn, Catalog(self.root))

    def test_default_order_then_requested_order_with_stable_ties(self):
        result = self.db.run("items.search", **self.params, page=Page(1, 2))
        self.assertEqual(
            result, Result([{"id": 1, "name": "apple"}, {"id": 3, "name": "cherry"}])
        )
        self.assertEqual(len(self.queries), 1)
        result = self.db.run(
            "items.search",
            **self.params,
            page=Page(1, 2, base=0),
            sort=Sort.asc("price"),
        )
        self.assertEqual([r["id"] for r in result.rows], [1, 3])
        result = self.db.run(
            "items.search",
            **self.params,
            page=Page(1, 2),
            sort=Sort.by(price="DESC", id="DESC"),
        )
        self.assertEqual([r["id"] for r in result.rows], [3, 1])

    def test_total_even_on_empty_page_and_count_only(self):
        params = dict(self.params, ids=[1, 2, 3, 5], minimum=15, maximum=30)
        result = self.db.run("items.search", **params, page=Page(2, 2, with_total=True))
        self.assertEqual(result, Result([], 2))
        self.assertEqual(len(self.queries), 2)
        self.assertEqual(self.db.count("items.search", **params), 2)
        self.assertEqual(len(self.queries), 3)
        self.assertNotIn("ORDER BY", self.queries[-1])
        self.assertNotIn("LIMIT", self.queries[-1])

    def test_compile_keeps_each_bind_in_sql_order(self):
        params = dict(self.params, ids=[1, 3], name="b")
        query = self.db.catalog.compile(
            "items.search", **params, page=Page(2, 1, True), sort=Sort.desc("name")
        )
        self.assertEqual(query.params, (7, 1, "b", "b", 1, 3, 9, 1, 1))
        self.assertEqual(query.count.params, (7, 9, "b", "b", 1, 3, 1))
        self.assertEqual(
            query.count, self.db.catalog.compile_count("items.search", **params)
        )
        self.assertIn("ORDER BY lower(i.name) DESC, i.price DESC, i.id ASC", query.sql)
        self.assertEqual(self.queries, [])

    def test_filter_activation_depends_on_presence(self):
        for values, ids in [
            ({"tag": None}, [1]),
            ({"price": 0}, [4]),
            ({"name": ""}, [4]),
            ({"name": "b"}, [3, 2]),
            ({}, [1, 3, 2, 4]),
            ({"name": "' OR 1=1 --"}, []),
        ]:
            with self.subTest(values=values):
                result = self.db.run(
                    "items.search", **self.params, **values, page=Page(1, 10, True)
                )
                self.assertEqual([r["id"] for r in result.rows], ids)
                self.assertEqual(result.total, len(ids))

    def test_fixed_order_and_explicit_count_of_groups(self):
        db = self.database(
            grouped={
                "sql": """SELECT price, COUNT(*) AS n FROM items WHERE owner = :owner
                     {{filters}}
                     GROUP BY price ORDER BY price
                     {{page}}""",
                "filters": {"price": "AND price > :minimum"},
                "count": """SELECT COUNT(DISTINCT price) FROM items WHERE owner = :owner
                     {{filters}}""",
            }
        )
        result = db.run("items.grouped", owner=7, minimum=0, page=Page(2, 1, True))
        self.assertEqual(result, Result([{"price": 20, "n": 2}], 2))

    def test_slots_ignore_literals_and_nested_queries(self):
        db = self.database(
            simple={
                "sql": """SELECT '{{page}}' AS label, id FROM items i
                          WHERE i.owner = :owner /* {{order}} */
                          {{filters}}
                          {{order}}""",
                "filters": {
                    "has_peer": """AND EXISTS (
                        SELECT 1 FROM items p WHERE p.id != i.id
                        AND p.price = i.price AND p.owner = :peer_owner
                    )"""
                },
                "sort": {"id": "i.id"},
                "default_sort": ["id ASC"],
            }
        )
        result = db.run("items.simple", owner=7, peer_owner=7, sort=Sort.desc("id"))
        self.assertEqual(
            result.rows,
            [{"label": "{{page}}", "id": 3}, {"label": "{{page}}", "id": 1}],
        )

    def test_window_order_does_not_stabilize_a_page(self):
        db = self.database(
            bad={"sql": "SELECT row_number() OVER (ORDER BY id) FROM items\n{{page}}"}
        )
        with self.assertRaisesRegex(CatalogError, "paging requires ordering"):
            db.catalog.validate()

    def test_invalid_inputs_do_not_execute_a_partial_read(self):
        for values in (
            {},
            {"page": 1},
            {"page": Page(1, 5), "minimum": 1},
            {"page": Page(1, 5), "sort": "id DESC"},
            {"page": Page(1, 5), "sort": Sort.desc("id; DROP TABLE items")},
            {"page": Page(1, 5), "sort": Sort.by(id="bogus")},
            {"page": Page(1, 5), "sort": Sort.asc("id", "id")},
            {"page": Page(1, 5), "ids": []},
        ):
            with self.subTest(values=values), self.assertRaises(BindError):
                self.db.run("items.search", **self.params, **values)
        for values in ({"page": Page(1, 5)}, {"sort": Sort.asc("id")}, {"maximum": 2}):
            with self.subTest(values=values), self.assertRaises(BindError):
                self.db.count("items.search", **self.params, **values)
        db = self.database(fixed={"sql": "SELECT id FROM items ORDER BY id\n{{page}}"})
        for values in (
            {"page": Page(1, 1, True)},
            {"page": Page(1, 1), "sort": Sort.asc("id")},
        ):
            with self.assertRaises(BindError):
                db.run("items.fixed", **values)
        with self.assertRaises(BindError):
            db.count("items.fixed")
        self.assertEqual(self.queries, [])

    def test_page_bounds(self):
        for args in (
            (0, 1),
            (1, 0),
            (1, 101),
            (True, 2),
            (1, 2.5),
            (1, 1, 1),
            (1, 1, False, 2),
            (2**63 + 1, 1),
        ):
            with self.subTest(args=args), self.assertRaises(BindError):
                Page(*args)
        self.assertEqual(Page(0, 100, base=0).offset, 0)

    def test_singular_results_and_plain_control_names(self):
        db = self.database(
            find={"sql": "SELECT id, name FROM items WHERE id = :id", "result": "row"},
            tag={"sql": "SELECT tag FROM items WHERE id = :id", "result": "value"},
            plain={"sql": "SELECT :page AS p, :sort AS s", "result": "row"},
        )
        self.assertEqual(db.run("items.find", id=1), {"id": 1, "name": "apple"})
        self.assertIsNone(db.run("items.find", id=99))
        self.assertIsNone(db.run("items.tag", id=1))
        self.assertEqual(db.run("items.tag", id=2), "b")
        self.assertEqual(db.run("items.plain", page=1, sort="id"), {"p": 1, "s": "id"})

    def test_reject_ambiguous_columns_and_cardinality(self):
        for result, sql in (
            ("rows", "SELECT 1 AS a, 2 AS a WHERE 0"),
            ("row", "SELECT id FROM items"),
            ("value", "SELECT id FROM items"),
            ("value", "SELECT 1, 2"),
            ("value", "SELECT 1 WHERE 0"),
        ):
            with self.subTest(sql=sql), self.assertRaises(ResultError):
                self.database(bad={"sql": sql, "result": result}).run("items.bad")
        for expr in ("NULL", "-1", "'3'", "1.5"):
            with self.subTest(expr=expr), self.assertRaises(ResultError):
                self.database(
                    bad={
                        "sql": "SELECT 1 ORDER BY 1\n{{page}}",
                        "count": f"SELECT {expr}",
                    }
                ).count("items.bad")

    def test_caller_owns_connection_and_transaction_after_success_or_failure(self):
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("DELETE FROM items WHERE id = 1")
        db = self.database(
            search=self.listing, bad={"sql": "SELECT :term FROM missing"}
        )
        self.assertEqual(db.count("items.search", **self.params), 3)
        with self.assertRaisesRegex(ExecutionError, "items.bad") as caught:
            db.run("items.bad", term="secret")
        self.assertNotIn("secret", str(caught.exception))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(db.count("items.search", **self.params), 4)
        self.assertIs(self.conn.row_factory, sqlite3.Row)

    def test_reject_invalid_catalog_before_execution(self):
        for override in (
            {"result": "unknown"},
            {"result": "row"},
            {"filters": {}},
            {"filters": {"one": "AND id = :owner"}},
            {"filters": {"one": "AND id = :a", "two": "AND tag = :a"}},
            {"filters": {"one": "AND price > 0"}},
            {"filters": {"one": "AND price = :p OR tag = :tag"}},
            {"filters": {"one": "AND price = :p ORDER BY id"}},
            {"filters": {"one": "OR tag = :x"}},
            {"count": "SELECT 1"},
            {"count": self.listing["count"] + " LIMIT 1"},
            {"count": self.listing["count"].replace("{{filters}}", "")},
            {"default_sort": ["missing ASC"]},
            {"default_sort": ["id ASC", "id DESC"]},
            {"sort": {"id": ":value"}},
            {"sort": {"id": "id; DROP TABLE items"}},
            {"sort": {"id": "price DESC"}},
            {"sql": self.listing["sql"].replace("{{order}}", "")},
            {"sql": self.listing["sql"].replace("{{filters}}", "-- {{filters}}")},
            {"sql": self.listing["sql"] + "\n{{page}}"},
            {"sql": self.listing["sql"] + "\nLIMIT 1"},
            {"sql": self.listing["sql"].replace("{{page}}", "")},
        ):
            with self.subTest(override=override), self.assertRaises(CatalogError):
                self.database(search=self.listing | override).catalog.validate()
        self.assertEqual(self.queries, [])
