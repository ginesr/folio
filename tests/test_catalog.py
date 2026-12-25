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
