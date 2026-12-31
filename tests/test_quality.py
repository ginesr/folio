"""Project quality checks (ty type checking and ruff linting/formatting)."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from folio import Catalog

ROOT = Path(__file__).resolve().parents[1]


def _tool(name: str) -> str | None:
    bundled = Path(sys.executable).with_name(name)
    if bundled.is_file():
        return str(bundled)
    return shutil.which(name)


TY = _tool("ty")
RUFF = _tool("ruff")


class QualityTest(unittest.TestCase):
    @unittest.skipUnless(TY, "ty is not installed")
    def test_ty_checks_project_sources_and_examples(self):
        assert TY is not None
        result = subprocess.run(
            [TY, "check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(TY, "ty is not installed")
    def test_ty_validates_generated_stubs_and_catches_bad_calls(self):
        assert TY is not None
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, yaml_text in (
                ("readonly", "find: {result: row, sql: 'SELECT :id'}\n"),
                (
                    "writeonly",
                    "add: {operation: insert, sql: 'INSERT INTO t(x) VALUES (:x)'}\n",
                ),
                (
                    "mixed",
                    "find: {result: row, sql: 'SELECT :id'}\n"
                    "add: {operation: insert, sql: 'INSERT INTO t(x) VALUES (:x)'}\n"
                    "chunked: {sql: 'SELECT :batch_size AS n'}\n",
                ),
            ):
                queries = root / label
                queries.mkdir()
                (queries / "items.yml").write_text(yaml_text, encoding="utf-8")
                stub = root / f"{label}_types.py"
                stub.write_text(Catalog(queries).stub(), encoding="utf-8")
                with self.subTest(label=label):
                    result = subprocess.run(
                        [
                            TY,
                            "check",
                            "--extra-search-path",
                            str(ROOT / "src"),
                            str(stub),
                        ],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode, 0, result.stdout + result.stderr
                    )

            examples_stub = root / "query_types.py"
            examples_stub.write_text(
                Catalog(ROOT / "examples/queries").stub(), encoding="utf-8"
            )
            good_app = root / "good_app.py"
            good_app.write_text(
                "from typing import cast\n"
                "from folio import Database, Page, Sort\n"
                "from query_types import TypedDatabase\n"
                "def run_queries(raw: Database) -> None:\n"
                "    db = cast(TypedDatabase, raw)\n"
                "    db.run('customers.find', id=1)\n"
                "    db.run('customers.selected', tenant_id=7, ids=[1, 2])\n"
                "    db.run('store.orders.search', tenant_id=7, page=Page(1, 25), sort=Sort.desc('total'))\n"
                "    with db.cursor('store.orders.search', tenant_id=7, page=Page(1, 25), batch_size=8) as rows:\n"
                "        list(rows)\n"
                "    db.execute('store.management.create', tenant_id=7, customer_id=1, total_cents=100)\n",
                encoding="utf-8",
            )
            ok = subprocess.run(
                [
                    TY,
                    "check",
                    "--extra-search-path",
                    str(ROOT / "src"),
                    "--extra-search-path",
                    str(root),
                    str(examples_stub),
                    str(good_app),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

            for label, bad_line in (
                ("unknown_statement", "    db.run('customers.unknown', id=1)\n"),
                (
                    "string_for_list_param",
                    "    db.run('customers.selected', tenant_id=7, ids='123')\n",
                ),
                (
                    "missing_page",
                    "    db.run('store.orders.search', tenant_id=7)\n",
                ),
                (
                    "bad_batch_size",
                    "    with db.cursor('store.orders.search', tenant_id=7, page=Page(1, 25), batch_size='8'): pass\n",
                ),
            ):
                bad_app = root / f"bad_{label}.py"
                bad_app.write_text(
                    "from typing import cast\n"
                    "from folio import Database\n"
                    "from query_types import TypedDatabase\n"
                    "def run_bad(raw: Database) -> None:\n"
                    "    db = cast(TypedDatabase, raw)\n" + bad_line,
                    encoding="utf-8",
                )
                with self.subTest(bad=label):
                    fail = subprocess.run(
                        [
                            TY,
                            "check",
                            "--extra-search-path",
                            str(ROOT / "src"),
                            "--extra-search-path",
                            str(root),
                            str(bad_app),
                        ],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(
                        fail.returncode, 0, f"expected ty error for {label}"
                    )

    @unittest.skipUnless(RUFF, "ruff is not installed")
    def test_ruff_lint_and_format(self):
        assert RUFF is not None
        lint = subprocess.run(
            [RUFF, "check", "src", "tests", "examples"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        fmt = subprocess.run(
            [RUFF, "format", "--check", "src", "tests", "examples"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(fmt.returncode, 0, fmt.stdout + fmt.stderr)
