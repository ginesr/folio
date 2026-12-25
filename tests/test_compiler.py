import sqlite3
import tempfile
import unittest
from pathlib import Path

import yaml

from folio import BindError, Catalog, CatalogError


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
