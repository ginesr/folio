import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ValidateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queries = self.root / "queries"
        self.queries.mkdir()

    def validate(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "folio", "validate", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_default_root_and_sorted_names_include_nested_files(self):
        (self.queries / "_predicates.yml").write_text("active: '{alias}.active = 1'")
        (self.queries / "store").mkdir()
        (self.queries / "store/orders.yml").write_text(
            "all_orders: {sql: 'SELECT id FROM orders o WHERE {{use:active(o)}}'}"
        )
        (self.queries / "customers.yml").write_text("find: {sql: 'SELECT :id'}")
        result = self.validate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 statements", result.stdout)
        result = self.validate(self.queries, "--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(), ["customers.find", "store.orders.all_orders"]
        )

    def test_bad_statement_reports_file_and_name_without_partial_output(self):
        (self.queries / "a.yml").write_text("good: {sql: 'SELECT 1'}")
        (self.queries / "b.yml").write_text(
            "bad: {operation: delete, sql: 'DELETE FROM orders'}"
        )
        result = self.validate("--list")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("b.yml", result.stderr)
        self.assertIn("b.bad", result.stderr)
        self.assertIn("WHERE", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_malformed_yaml_reports_the_source_without_a_traceback(self):
        path = self.queries / "invalid.yml"
        for source in ("find: [", "find: {sql: 2026-99-25}", "find: {}\nfind: {}"):
            with self.subTest(source=source):
                path.write_text(source)
                result = self.validate()
                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid.yml", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_missing_empty_and_predicate_only_directories_fail_closed(self):
        self.assertEqual(self.validate("missing").returncode, 1)
        self.assertEqual(self.validate().returncode, 1)
        path = self.queries / "_predicates.yml"
        path.write_text("active: '{alias}.active = 1'")
        self.assertIn("no statements", self.validate().stderr)
        path.write_text("active: 'active = 1'")
        self.assertIn("_predicates.yml", self.validate().stderr)

    def test_dialect_checks_known_driver_limits_without_a_connection(self):
        (self.queries / "orders.yml").write_text(
            "create: {operation: insert, sql: 'INSERT INTO orders DEFAULT VALUES RETURNING id'}"
        )
        pg = self.validate("--dialect", "postgres")
        self.assertEqual(pg.returncode, 0, pg.stderr)
        mysql = self.validate("--dialect", "mysql")
        self.assertEqual(mysql.returncode, 1)
        self.assertIn("orders.create", mysql.stderr)
        self.assertIn("RETURNING", mysql.stderr)
        self.assertEqual(self.validate("--dialect", "other").returncode, 2)
