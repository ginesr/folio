import ast
import tempfile
import unittest
from pathlib import Path

from folio import Catalog, CatalogError


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = Catalog(self.root)

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(text, encoding="utf-8")

    def test_lookup_is_lazy_and_caches_definitions_only(self):
        self.write("bad.yml", "broken: {}")
        self.write("store/orders.yml", "find: {sql: 'SELECT :name'}")
        first = self.catalog.compile("store.orders.find", name="Ada")
        self.write("store/orders.yml", "find: {sql: 'SELECT 1'}")
        second = self.catalog.compile("store.orders.find", name="Grace")
        self.assertEqual(first.params, ("Ada",))
        self.assertEqual(second.params, ("Grace",))
        with self.assertRaisesRegex(CatalogError, "bad.broken"):
            self.catalog.validate()
        self.write("bad.yml", "fixed: {sql: 'SELECT 2'}")
        self.assertEqual(self.catalog.validate(), ["bad.fixed", "store.orders.find"])
        self.assertEqual(
            Catalog(self.root).compile("store.orders.find").sql, "SELECT 1"
        )

    def test_broken_sibling_does_not_leave_a_partial_cache(self):
        self.write("a.yml", "one: {sql: SELECT 1}\ntwo: {sql: 'SELECT ?'}")
        with self.assertRaisesRegex(CatalogError, "a.two"):
            self.catalog.compile("a.one")
        self.write("a.yml", "one: {sql: SELECT 3}")
        self.assertEqual(self.catalog.compile("a.one").sql, "SELECT 3")

    def test_duplicate_keys_cannot_overwrite_sql(self):
        for text in ["one: {}\none: {}", "one: {sql: SELECT 1, sql: SELECT 2}"]:
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(CatalogError, "duplicate key"),
            ):
                self.write("a.yml", text)
                self.catalog.validate()

    def test_bad_yaml_and_unsupported_fields_fail_early(self):
        for text in (
            "",
            "[]",
            "a: {",
            "a: !!python/tuple []",
            "a: {}\n---\nb: {}",
            "Bad: {}",
            "a: {sql: 1}",
            "a: {sql: SELECT 1, typo: true}",
            "a: {with: SELECT 1, sql: SELECT 2}",
            "a: SELECT 1",
        ):
            with self.subTest(text=text), self.assertRaises(CatalogError):
                self.write("a.yml", text)
                self.catalog.validate()

    def test_lookup_rejects_bad_names_and_unknown_queries(self):
        self.write("a.yml", "one: {sql: SELECT 1}")
        for name in (
            "",
            "a",
            "a..one",
            "_predicates.one",
            "../a.one",
            "x/y.one",
            "a.One",
            "missing.one",
            "a.other",
        ):
            with self.subTest(name=name), self.assertRaises(CatalogError):
                self.catalog.compile(name)

    def test_catalog_has_one_canonical_path_per_name(self):
        for path in ["a.b.yml", "a.yaml", "A.yml", "a-b.yml"]:
            with self.subTest(path=path), self.assertRaises(CatalogError):
                self.write(path, "one: {sql: SELECT 1}")
                self.catalog.validate()
            (self.root / path).unlink()

    def test_symlinks_cannot_redirect_a_lookup(self):
        self.write("store/a.yml", "one: {sql: SELECT 1}")
        (self.root / "b.yml").symlink_to(self.root / "store/a.yml")
        (self.root / "shop").symlink_to(self.root / "store")
        for name in ("b.one", "shop.a.one"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(CatalogError, "symlink"),
            ):
                self.catalog.compile(name)

    def test_validate_checks_unused_predicates(self):
        self.write("_predicates.yml", "active: active = 1")
        with self.assertRaisesRegex(CatalogError, "_predicates.active"):
            self.catalog.validate()

    def test_descriptions_check_all_errors_describe_and_stub(self):
        self.write(
            "_predicates.yml",
            "active:\n  description: Active rows only\n  sql: '{alias}.active = 1'\n",
        )
        self.write(
            "store/orders.yml",
            """
search:
  description: Search active orders
  sql: |
    SELECT o.id FROM orders AS o
    WHERE {{use:active(o)}} AND o.owner = :owner
      {{filters}}
    {{order}}
    {{page}}
  count: |
    SELECT COUNT(*) FROM orders AS o
    WHERE {{use:active(o)}} AND o.owner = :owner
      {{filters}}
  filters:
    ids: AND o.id IN (:ids[])
    minimum: AND o.total >= :minimum
  sort:
    id: o.id
  default_sort: [id DESC]
  max_page_size: 200
reserved:
  sql: SELECT :self, :from
""",
        )
        catalog = Catalog(self.root)
        info = catalog.describe("store.orders.search")
        self.assertEqual(info.description, "Search active orders")
        self.assertEqual(info.path, "store/orders.yml")
        self.assertEqual(info.params, {"owner": "scalar"})
        self.assertEqual(
            info.filters,
            {"ids": {"ids": "list"}, "minimum": {"minimum": "scalar"}},
        )
        self.assertEqual(info.sort, ("id",))
        self.assertEqual(info.default_sort, ("id DESC",))
        self.assertTrue(info.paged)
        self.assertEqual(info.max_page_size, 200)
        self.assertTrue(info.has_count)
        self.assertEqual(len(catalog.describe()), 2)

        source = catalog.stub()
        ast.parse(source)
        compile(source, "<folio-stub>", "exec")
        self.assertIn("class TypedDatabase(Protocol):", source)
        self.assertIn("Literal['store.orders.search']", source)
        self.assertIn("ids: list[Any] | tuple[Any, ...] = ...", source)
        self.assertIn("**params: Any", source)

        self.write("broken_a.yml", "bad: {operation: delete, sql: 'DELETE FROM x'}")
        self.write("broken_b.yml", "bad: {description: '', sql: 'SELECT 1'}")
        names, errors = Catalog(self.root).check()
        self.assertEqual(names, ["store.orders.reserved", "store.orders.search"])
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("broken_a.bad" in err for err in errors))
        self.assertTrue(any("broken_b.bad" in err for err in errors))

    def test_directory_scoped_predicates_inherit_isolate_and_forbid_shadowing(self):
        self.write("_predicates.yml", "visible: '{alias}.tenant_id = :tenant_id'")
        self.write("store/_predicates.yml", "active: '{alias}.status = 1'")
        self.write("billing/_predicates.yml", "active: '{alias}.paid = 1'")
        self.write("store/reports/_predicates.yml", "recent: '{alias}.year >= :year'")
        self.write(
            "store/reports/monthly.yml",
            """
summary:
  sql: |
    SELECT o.id FROM orders o
    WHERE {{use:visible(o)}} AND {{use:active(o)}} AND {{use:recent(o)}}
""",
        )
        self.write(
            "billing/invoices.yml",
            """
open:
  sql: |
    SELECT i.id FROM invoices i
    WHERE {{use:visible(i)}} AND {{use:active(i)}}
""",
        )
        catalog = Catalog(self.root)
        self.assertEqual(
            catalog.validate(),
            ["billing.invoices.open", "store.reports.monthly.summary"],
        )
        monthly = catalog.compile(
            "store.reports.monthly.summary", tenant_id=7, year=2026
        )
        self.assertIn("o.status = 1", monthly.sql)
        self.assertIn("o.year >= ?", monthly.sql)
        invoice = catalog.compile("billing.invoices.open", tenant_id=7)
        self.assertIn("i.paid = 1", invoice.sql)

        # Sibling directory predicates are isolated.
        self.write(
            "billing/bad.yml",
            "leak: {sql: 'SELECT i.id FROM invoices i WHERE {{use:recent(i)}}'}",
        )
        with self.assertRaisesRegex(CatalogError, "unknown predicate 'recent'"):
            Catalog(self.root).compile("billing.bad.leak")
        (self.root / "billing/bad.yml").unlink()

        # Subdirectories cannot shadow ancestor predicates, even after check().
        self.write("store/_predicates.yml", "visible: '{alias}.owner = :owner'")
        shadowed = Catalog(self.root)
        _, shadow_errors = shadowed.check()
        self.assertTrue(
            any("shadows an ancestor predicate" in err for err in shadow_errors)
        )
        with self.assertRaisesRegex(CatalogError, "shadows an ancestor predicate"):
            shadowed.compile("store.reports.monthly.summary", tenant_id=7, year=2026)
        with self.assertRaisesRegex(CatalogError, "shadows an ancestor predicate"):
            Catalog(self.root).compile(
                "store.reports.monthly.summary", owner=1, year=2026
            )
        with self.assertRaisesRegex(CatalogError, "shadows an ancestor predicate"):
            Catalog(self.root).validate()

    def test_broken_predicate_does_not_suppress_statement_diagnostics(self):
        self.write(
            "_predicates.yml",
            "broken: '1 = 1'\nalso_broken: 'WHERE {alias}.id = 1'\ngood: '{alias}.ok = 1'",
        )
        self.write(
            "orders.yml",
            """
uses_broken:
  sql: SELECT o.id FROM orders o WHERE {{use:broken(o)}}
uses_missing:
  sql: SELECT o.id FROM orders o WHERE {{use:nope(o)}}
bad_delete:
  operation: delete
  sql: DELETE FROM orders
""",
        )
        names, errors = Catalog(self.root).check()
        self.assertEqual(names, [])
        self.assertTrue(any("_predicates.broken" in err for err in errors))
        self.assertTrue(any("_predicates.also_broken" in err for err in errors))
        self.assertTrue(any("orders.uses_missing" in err for err in errors))
        self.assertTrue(any("orders.bad_delete" in err for err in errors))
        self.assertFalse(any("unknown predicate 'broken'" in err for err in errors))

    def test_stub_never_emits_single_overload_for_readonly_or_writeonly_catalogs(self):
        def assert_valid_overloads(source: str) -> None:
            tree = ast.parse(source)
            compile(source, "<folio-stub>", "exec")
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                counts: dict[str, int] = {}
                for item in node.body:
                    if isinstance(item, ast.FunctionDef):
                        has_overload = any(
                            isinstance(dec, ast.Name) and dec.id == "overload"
                            for dec in item.decorator_list
                        )
                        if has_overload:
                            counts[item.name] = counts.get(item.name, 0) + 1
                for method, count in counts.items():
                    self.assertGreaterEqual(
                        count,
                        2,
                        f"{node.name}.{method} emitted a single @overload",
                    )

        for label, yaml_text in (
            ("read_only", "find: {result: row, sql: 'SELECT :id'}"),
            (
                "write_only",
                "add: {operation: insert, sql: 'INSERT INTO t(x) VALUES (:x)'}",
            ),
            (
                "read_rows",
                "all_rows: {sql: 'SELECT id FROM t ORDER BY id'}",
            ),
        ):
            with self.subTest(label=label):
                sub = self.root / label
                sub.mkdir()
                (sub / "items.yml").write_text(yaml_text, encoding="utf-8")
                assert_valid_overloads(Catalog(sub).stub())
