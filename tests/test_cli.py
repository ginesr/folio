import ast
import json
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

    def folio(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "folio", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def validate(self, *args):
        return self.folio("validate", *args)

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

    def test_validate_reports_all_errors_and_supports_json(self):
        (self.queries / "a.yml").write_text(
            "bad: {operation: delete, sql: 'DELETE FROM a'}"
        )
        (self.queries / "b.yml").write_text("bad: {sql: 'SELECT ?'}")
        result = self.validate()
        self.assertEqual(result.returncode, 1)
        self.assertIn("a.bad", result.stderr)
        self.assertIn("b.bad", result.stderr)

        as_json = self.validate("--json")
        self.assertEqual(as_json.returncode, 1)
        payload = json.loads(as_json.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(len(payload["errors"]), 2)

    def test_inspect_compile_and_stub_commands(self):
        (self.queries / "orders.yml").write_text("""
search:
  description: Paginated order lookup
  sql: |
    SELECT id, total FROM orders
    WHERE owner = :owner
      {{filters}}
    {{order}}
    {{page}}
  count: |
    SELECT COUNT(*) FROM orders
    WHERE owner = :owner
      {{filters}}
  filters:
    minimum: AND total >= :minimum
    tags: AND tag = ANY(:tags)
  sort:
    total: total
    id: id
  default_sort: [total DESC NULLS LAST, id ASC]
""")
        inspected = self.folio("inspect", "--json")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        manifest = json.loads(inspected.stdout)
        self.assertEqual(len(manifest["statements"]), 1)
        entry = manifest["statements"][0]
        self.assertEqual(entry["name"], "orders.search")
        self.assertEqual(entry["description"], "Paginated order lookup")
        self.assertEqual(entry["params"], {"owner": "scalar"})
        self.assertEqual(entry["sort"], ["id", "total"])

        single = self.folio("inspect", "orders.search")
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertIn("Paginated order lookup", single.stdout)

        compiled = self.folio(
            "compile",
            "orders.search",
            "--dialect",
            "postgres",
            "-p",
            "owner=7",
            "-p",
            "minimum=500",
            "--array-param",
            'tags=["vip", "new"]',
            "--sort",
            "total DESC NULLS LAST",
            "--page",
            "2:10",
            "--with-total",
            "--json",
        )
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        out = json.loads(compiled.stdout)
        self.assertEqual(out["params"], [7, 500, ["vip", "new"], 10, 10])
        self.assertIn("ORDER BY total DESC NULLS LAST, id ASC", out["sql"])
        self.assertIsNotNone(out["count"])
        self.assertEqual(out["count"]["params"], [7, 500, ["vip", "new"]])

        count_only = self.folio(
            "compile", "orders.search", "-p", "owner=7", "--count", "--json"
        )
        self.assertEqual(count_only.returncode, 0, count_only.stderr)
        self.assertEqual(json.loads(count_only.stdout)["params"], [7])

        stub_file = self.root / "typed_queries.py"
        stub = self.folio("stub", "-o", str(stub_file))
        self.assertEqual(stub.returncode, 0, stub.stderr)
        ast.parse(stub_file.read_text(encoding="utf-8"))
        self.assertIn("orders.search", stub_file.read_text(encoding="utf-8"))

    def test_json_errors_are_consistent_and_never_echo_parameter_values(self):
        (self.queries / "orders.yml").write_text("find: {sql: 'SELECT :id'}")

        missing = self.folio("inspect", "orders.missing", "--json")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(missing.stderr, "")
        payload = json.loads(missing.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("unknown statement", payload["error"])

        for bad_args in (
            ["-p", "super_secret_token"],
            ["--params", "{super_secret_token"],
            ["--page", "super_secret_token"],
            ["--sort", "super_secret_token"],
            ["--array-param", "id=[super_secret_token"],
        ):
            with self.subTest(bad_args=bad_args):
                as_json = self.folio("compile", "orders.find", *bad_args, "--json")
                self.assertEqual(as_json.returncode, 1)
                self.assertEqual(as_json.stderr, "")
                out = json.loads(as_json.stdout)
                self.assertFalse(out["ok"])
                self.assertNotIn("super_secret_token", as_json.stdout)

                plain = self.folio("compile", "orders.find", *bad_args)
                self.assertEqual(plain.returncode, 1)
                self.assertNotIn("super_secret_token", plain.stderr)
