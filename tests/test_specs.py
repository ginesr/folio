import sqlite3
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from folio import (
    UNSET,
    BindError,
    Catalog,
    CatalogError,
    Database,
    ExecutionError,
    Page,
    QuerySpec,
    ResultError,
    Sort,
    Unset,
)


@dataclass(frozen=True)
class Search(QuerySpec):
    statement = "items.search"
    scope = ("owner",)
    owner: int
    tag: str | None | Unset = UNSET
    minimum: int = 0

    def validate(self):
        if self.minimum < 0:
            raise ValueError("negative minimum")

    def prepare_binds(self, values):
        values["cents"] = values.pop("minimum") * 100
        return values

    def transform(self, result, db):
        return result.rows, self.read(db, "items.size")


@dataclass
class Create(QuerySpec):
    statement = "items.create"
    scope = ("owner",)
    owner: int
    price: int


class SpecTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "items.yml").write_text("""
search:
  sql: |
    SELECT id FROM items WHERE owner = :owner AND price >= :cents
    {{filters}}
    {{order}}
    {{page}}
  count: |
    SELECT COUNT(*) FROM items WHERE owner = :owner AND price >= :cents
    {{filters}}
  filters:
    tag: AND tag IS :tag
  sort:
    id: id
  default_sort: [id ASC]
size:
  result: value
  sql: SELECT COUNT(*) FROM items WHERE owner = :owner
create:
  operation: insert
  sql: INSERT INTO items (owner, price) VALUES (:owner, :price)
bad:
  sql: SELECT 1 AS x, 2 AS x
""")
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, owner, price, tag);
            INSERT INTO items VALUES (1, 7, 150, NULL), (2, 7, 400, 'b'), (3, 8, 800, NULL);
        """)
        self.db = Database(self.conn, Catalog(self.root))
        self.executed = []
        self.conn.set_trace_callback(self.executed.append)

    def test_spec_omission_null_and_composed_scope(self):
        self.assertEqual(self.db.count(Search(7)), 2)
        self.assertEqual(self.db.count(Search(7, tag=None)), 1)
        self.assertEqual(
            self.db.run(Search(7, minimum=2), page=Page(1, 5)), ([{"id": 2}], 2)
        )
        self.assertEqual(
            self.db.catalog.compile_count(Search(7, minimum=3)).params, (7, 300)
        )
        self.assertEqual(
            self.db.catalog.compile(Search(7), page=Page(1, 1)).params, (7, 0, 1, 0)
        )

    def test_validation_and_scope_cannot_be_bypassed(self):
        class Override(Search):
            def prepare_binds(self, values):
                return {"owner": 8, "cents": 0}

        with self.assertRaisesRegex(ValueError, "negative"):
            self.db.run(Search(7, minimum=-1), page=Page(1, 1))
        with self.assertRaises(BindError):
            self.db.count(Override(7))
        with self.assertRaises(BindError):
            self.db.run(Search(7), owner=8)
        with self.assertRaises(BindError):
            Search(7).read(self.db, "items.size", owner=8)
        with self.assertRaises(BindError):
            self.db.count(Search(None))
        self.assertEqual(self.executed, [])

    def test_write_transform_failure_rolls_back(self):
        class Rejected(Create):
            def transform(self, result, db):
                raise ValueError("abort")

        with self.assertRaises(ValueError):
            self.db.execute(Rejected(7, 50))
        self.assertEqual(self.db.execute(Create(7, 150)).rowcount, 1)
        self.assertEqual(self.db.count(Search(7)), 3)

    def test_stream_skips_materialized_transform_and_releases_on_exception(self):
        with (
            self.assertRaisesRegex(RuntimeError, "break"),
            self.db.cursor(Search(7), sort=Sort.desc("id"), page=Page(1, 2)) as rows,
        ):
            self.assertEqual(next(rows), {"id": 2})
            with self.assertRaises(ExecutionError):
                self.db.count(Search(7))
            raise RuntimeError("break")
        self.assertEqual(list(rows), [])
        self.assertEqual(self.db.count(Search(7)), 2)

    def test_invalid_stream_controls_never_execute(self):
        with (
            self.assertRaises(BindError),
            self.db.cursor(Search(7), page=Page(1, 1, True)),
        ):
            self.fail()
        with self.assertRaises(BindError), self.db.cursor(Create(7, 50)):
            self.fail()
        with self.assertRaises(BindError), self.db.cursor("items.size", owner=7):
            self.fail()
        self.assertEqual(self.executed, [])
        with self.assertRaises(ResultError), self.db.cursor("items.bad"):
            self.fail()
        self.assertEqual(self.db.count(Search(7)), 2)

    def test_dialects_compile_without_any_driver(self):
        (self.root / "special.yml").write_text("""
test:
  sql: |
    SELECT :x, '100%?%s', :x WHERE 1 IN (:ids[])
    ORDER BY 1
    {{page}}
""")
        for dialect in ("postgres", "mysql", "sqlite"):
            catalog = self.db.catalog.for_dialect(dialect)
            query = catalog.compile(
                "special.test", x="data", ids=[2, 3], page=Page(2, 4)
            )
            self.assertEqual(query.params, ("data", "data", 2, 3, 4, 4))
            if dialect == "sqlite":
                self.assertIn("SELECT ?, '100%?%s', ? WHERE 1 IN (?, ?)", query.sql)
            else:
                self.assertIn(
                    "SELECT %s, '100%%?%%s', %s WHERE 1 IN (%s, %s)", query.sql
                )
                self.assertIn("LIMIT %s OFFSET %s", query.sql)
        with self.assertRaises(CatalogError):
            Catalog(self.root, dialect="unknown")

    def test_generic_query_spec_dto_mapping(self):
        @dataclass(frozen=True)
        class ItemDTO:
            id: int

        @dataclass(frozen=True)
        class SearchDTOs(QuerySpec[list[ItemDTO]]):
            statement = "items.search"
            scope = ("owner",)
            owner: int
            minimum: int = 0

            def prepare_binds(self, values):
                values["cents"] = values.pop("minimum") * 100
                return values

            def transform(self, result, db) -> list[ItemDTO]:
                return [ItemDTO(**row) for row in result.rows]

        items = self.db.run(SearchDTOs(owner=7, minimum=2), page=Page(1, 5))
        self.assertEqual(items, [ItemDTO(id=2)])
