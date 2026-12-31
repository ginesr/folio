import sqlite3
import tempfile
import unittest
from pathlib import Path

import yaml

from folio import Array, BindError, Catalog, CatalogError


class CompilerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def catalog(self, sql, *, rule=None, cte=None):
        entry = {"sql": sql}
        if cte is not None:
            entry["with"] = cte
        (self.root / "items.yml").write_text(yaml.safe_dump({"find": entry}))
        if rule is not None:
            (self.root / "_predicates.yml").write_text(
                yaml.safe_dump({"visible": rule})
            )
        return Catalog(self.root)

    def test_values_stay_out_of_sql_and_repr(self):
        catalog = self.catalog("SELECT :name, :name, :self")
        value = "x' OR 1=1 --"
        query = catalog.compile("items.find", name=value, self=None)
        self.assertEqual(query.sql, "SELECT ?, ?, ?")
        self.assertNotIn(value, repr(query))
        self.assertEqual(
            self.db.execute(query.sql, query.params).fetchone(), (value, value, None)
        )

    def test_literals_comments_and_identifiers_are_opaque(self):
        sql = """SELECT 'a''s :ignored {{use:missing(x)}} ; ?' AS ":name",
                 :real AS `:ignored`, 1 AS [:also_ignored] /* :unused ? {{filters}} */
                 -- :unused {{use:bad(x)}}"""
        query = self.catalog(sql).compile("items.find", real=0)
        self.assertEqual(query.sql, sql.replace(":real", "?"))
        self.assertEqual(query.params, (0,))
        self.assertEqual(self.db.execute(query.sql, query.params).fetchone()[1], 0)

    def test_binding_order_across_cte_predicates_and_lists(self):
        catalog = self.catalog(
            "SELECT :value FROM x AS b WHERE {{use:visible(b)}} AND b.id IN (:ids[])",
            cte="WITH x AS (SELECT * FROM t AS a WHERE {{use:visible(a)}} AND a.id > :low)",
            rule="{alias}.owner = :owner",
        )
        self.db.executescript("CREATE TABLE t(id, owner); INSERT INTO t VALUES (2, 7);")
        for ids in ([2, 4], (2,)):
            query = catalog.compile("items.find", ids=ids, low=1, value="", owner=7)
            self.assertEqual(query.params, (7, 1, "", 7, *ids))
            self.assertEqual(
                self.db.execute(query.sql, query.params).fetchall(), [("",)]
            )

    def test_predicate_cannot_change_surrounding_and_precedence(self):
        catalog = self.catalog(
            "SELECT t.id FROM t WHERE t.tenant = :tenant AND {{use:visible(t)}} AND t.active",
            rule="{alias}.owner = :owner OR {alias}.public -- {alias} :unused",
        )
        self.db.executescript("""
            CREATE TABLE t(id, tenant, owner, public, active);
            INSERT INTO t VALUES (1, 1, 8, 1, 1), (2, 2, 8, 1, 1), (3, 1, 7, 0, 0);
        """)
        query = catalog.compile("items.find", owner=7, tenant=1)
        self.assertIn("-- {alias} :unused", query.sql)
        self.assertEqual(self.db.execute(query.sql, query.params).fetchall(), [(1,)])

    def test_missing_extra_and_misshapen_binds(self):
        catalog = self.catalog("SELECT :id WHERE :id IN (:ids[])")
        for values in (
            {"id": 1},
            {"ids": [1]},
            {"ids": [], "id": 1},
            {"ids": "1", "id": 1},
            {"ids": [[1]], "id": 1},
            {"ids": [1], "id": [1]},
            {"ids": [1], "id": 1, "other": "secret"},
        ):
            with self.subTest(values=values), self.assertRaises(BindError) as caught:
                catalog.compile("items.find", **values)
            self.assertNotIn("secret", str(caught.exception))

    def test_cte_cannot_change_a_read_into_a_write(self):
        for verb in ("INSERT", "REPLACE"):
            cte = f"WITH x AS (SELECT 1) {verb} INTO t"
            with self.subTest(verb=verb), self.assertRaises(CatalogError):
                self.catalog("SELECT 1", cte=cte).validate()

    def test_reject_ambiguous_sql(self):
        for sql in (
            "SELECT :id, :id[]",
            "SELECT ?",
            "SELECT @id",
            "SELECT $id",
            "SELECT :Bad",
            "SELECT 1; SELECT 2",
            "SELECT (1",
            "SELECT 1)",
            "SELECT 'oops",
            "SELECT /*",
            "SELECT 1 /*! extra */",
            "DELETE FROM t",
            "SELECT {{filters}}",
            "SELECT {alias}.id",
            "SELECT {{use:missing(t)}}",
            "SELECT {{use:visible(a.b)}}",
        ):
            with self.subTest(sql=sql), self.assertRaises(CatalogError):
                self.catalog(sql).validate()

    def test_predicates_require_a_visible_alias_and_cannot_nest(self):
        for rule in (
            "'{alias}' = :value",
            "1 = 1 -- {alias}",
            "WHERE {alias}.id = 1",
            "{alias}.id = 1 ORDER BY id",
            "{alias}.id = 1 AND {{use:visible(t)}}",
            "{alias}.id = 1) OR (1 = 1",
            "{alias}.id = :id; DELETE FROM t",
        ):
            with self.subTest(rule=rule), self.assertRaises(CatalogError):
                self.catalog("SELECT 1 WHERE {{use:visible(t)}}", rule=rule).validate()

    def test_select_for_update_locking_is_dialect_checked_and_write_update_blocked(
        self,
    ):
        for sql in (
            "SELECT id FROM t WHERE id = :id FOR UPDATE",
            "SELECT id FROM t WHERE id = :id FOR NO KEY UPDATE SKIP LOCKED",
            "SELECT id FROM t WHERE id = :id FOR SHARE NOWAIT",
            "SELECT id FROM t WHERE id = :id FOR KEY SHARE",
        ):
            with self.subTest(sql=sql):
                self.catalog(sql)
                pg = Catalog(self.root, dialect="postgres")
                self.assertEqual(pg.validate(), ["items.find"])
                self.assertEqual(pg.compile("items.find", id=1).params, (1,))
                sqlite_cat = Catalog(self.root, dialect="sqlite")
                with self.assertRaises(CatalogError):
                    sqlite_cat.validate()
                with self.assertRaises(BindError):
                    sqlite_cat.compile("items.find", id=1)

        self.catalog("SELECT id FROM t WHERE id = :id FOR UPDATE SKIP LOCKED")
        mysql = Catalog(self.root, dialect="mysql")
        self.assertEqual(mysql.validate(), ["items.find"])
        self.assertEqual(mysql.compile("items.find", id=1).params, (1,))

        self.catalog("SELECT id FROM t WHERE id = :id FOR NO KEY UPDATE")
        mysql = Catalog(self.root, dialect="mysql")
        with self.assertRaises(CatalogError):
            mysql.validate()
        with self.assertRaises(BindError):
            mysql.compile("items.find", id=1)

        for bad in (
            "SELECT (UPDATE t SET x = 1)",
            "SELECT id FROM t FOR UPDATE UPDATE t SET x = 1",
        ):
            with self.subTest(bad=bad), self.assertRaises(CatalogError):
                self.catalog(bad).validate()
        with self.assertRaises(CatalogError):
            self.catalog(
                "SELECT id FROM x",
                cte="WITH x AS (UPDATE t SET a = 1 RETURNING id)",
            ).validate()

    def test_postgres_operators_array_binds_and_merge(self):
        (self.root / "pg.yml").write_text(
            yaml.safe_dump(
                {
                    "search": {
                        "sql": (
                            "SELECT id FROM docs "
                            "WHERE tsv @@ plainto_tsquery(:term) "
                            "AND payload @? '$.tags[*] ? (@ == \"sql\")' "
                            "AND id = ANY(:ids)"
                        )
                    },
                    "sync": {
                        "operation": "merge",
                        "result": "rows",
                        "sql": (
                            "MERGE INTO items AS t USING (SELECT :id AS id) AS s "
                            "ON t.id = s.id "
                            "WHEN MATCHED THEN UPDATE SET name = :name "
                            "WHEN NOT MATCHED THEN INSERT (id, name) VALUES (s.id, :name) "
                            "RETURNING t.id"
                        ),
                    },
                }
            )
        )
        pg = Catalog(self.root, dialect="postgres")
        self.assertEqual(pg.validate(), ["pg.search", "pg.sync"])
        query = pg.compile("pg.search", term="folio", ids=Array([1, 2]))
        self.assertEqual(query.params, ("folio", [1, 2]))
        empty = pg.compile("pg.search", term="folio", ids=Array([]))
        self.assertEqual(empty.params, ("folio", []))

        with self.assertRaises(BindError):
            pg.compile("pg.search", term="folio", ids=[1, 2])
        for bad_array in ("abc", [1, [2]], [{"a": 1}], {1, 2}):
            with self.subTest(bad_array=bad_array), self.assertRaises(BindError):
                Array(bad_array)
        with self.assertRaises(BindError):
            self.catalog("SELECT :ids").compile("items.find", ids=Array([1]))
        with self.assertRaises(BindError):
            self.catalog("SELECT 1 WHERE 1 IN (:ids[])").compile(
                "items.find", ids=Array([1])
            )
        (self.root / "sync.yml").write_text(
            yaml.safe_dump(
                {
                    "upsert": {
                        "operation": "merge",
                        "result": "rows",
                        "sql": (
                            "MERGE INTO items AS t USING (SELECT :id AS id) AS s "
                            "ON t.id = s.id "
                            "WHEN MATCHED THEN UPDATE SET name = :name "
                            "WHEN NOT MATCHED THEN INSERT (id, name) VALUES (s.id, :name) "
                            "RETURNING t.id"
                        ),
                    }
                }
            )
        )
        for other in ("sqlite", "mysql"):
            with self.subTest(other=other):
                other_cat = Catalog(self.root, dialect=other)
                with self.assertRaises(CatalogError):
                    other_cat.validate()
                with self.assertRaises(BindError):
                    other_cat.compile("sync.upsert", id=1, name="x")
        with self.assertRaises(CatalogError):
            (self.root / "bad.yml").write_text("x: {sql: 'SELECT @id'}")
            Catalog(self.root, dialect="postgres").validate()

    def test_postgres_data_modifying_ctes_are_dialect_and_write_scoped(self):
        (self.root / "archive.yml").write_text(
            yaml.safe_dump(
                {
                    "replace": {
                        "operation": "insert",
                        "with": (
                            "WITH archived AS ("
                            "INSERT INTO history (id, data) VALUES (:id, :prev) "
                            "ON CONFLICT DO NOTHING"
                            ")"
                        ),
                        "sql": (
                            "INSERT INTO items (id, data) VALUES (:id, :data) "
                            "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data"
                        ),
                    },
                    "retire": {
                        "operation": "delete",
                        "with": (
                            "WITH archived AS ("
                            "INSERT INTO history (id, data) VALUES (:id, :prev) "
                            "ON CONFLICT DO NOTHING"
                            ")"
                        ),
                        "sql": "DELETE FROM items WHERE id = :id",
                    },
                    "move": {
                        "operation": "update",
                        "with": (
                            "WITH popped AS ("
                            "DELETE FROM queue WHERE id = :id RETURNING id"
                            ")"
                        ),
                        "sql": "UPDATE items SET state = :state WHERE id IN (SELECT id FROM popped)",
                    },
                }
            )
        )
        pg = Catalog(self.root, dialect="postgres")
        self.assertEqual(
            pg.validate(), ["archive.move", "archive.replace", "archive.retire"]
        )
        query = pg.compile("archive.replace", id=7, prev="old", data="new")
        self.assertEqual(query.params, (7, "old", 7, "new"))
        self.assertEqual(query.operation, "insert")

        for other in ("sqlite", "mysql"):
            with self.subTest(other=other):
                other_cat = Catalog(self.root, dialect=other)
                with self.assertRaises(CatalogError):
                    other_cat.validate()
                with self.assertRaises(BindError):
                    other_cat.compile("archive.replace", id=7, prev="old", data="new")

        # Data-modifying CTEs remain forbidden on SELECT, outside CTE parens, with MERGE,
        # and cannot bypass the outer WHERE guard on UPDATE/DELETE.
        for label, entry in (
            (
                "select_with_write_cte",
                {
                    "with": "WITH x AS (DELETE FROM items WHERE id = :id RETURNING id)",
                    "sql": "SELECT id FROM x",
                },
            ),
            (
                "dangling_write_in_with",
                {
                    "operation": "insert",
                    "with": "WITH x AS (SELECT 1) DELETE FROM items WHERE id = 1",
                    "sql": "INSERT INTO items (id) VALUES (:id)",
                },
            ),
            (
                "merge_in_cte",
                {
                    "operation": "insert",
                    "with": "WITH x AS (MERGE INTO a USING b ON a.id = b.id WHEN MATCHED THEN DELETE)",
                    "sql": "INSERT INTO items (id) VALUES (:id)",
                },
            ),
            (
                "missing_outer_where",
                {
                    "operation": "delete",
                    "with": "WITH x AS (DELETE FROM queue WHERE id = :id RETURNING id)",
                    "sql": "DELETE FROM items",
                },
            ),
        ):
            with self.subTest(label=label):
                bad_dir = self.root / label
                bad_dir.mkdir()
                (bad_dir / "bad.yml").write_text(yaml.safe_dump({"op": entry}))
                with self.assertRaises(CatalogError):
                    Catalog(bad_dir, dialect="postgres").validate()
