"""Move data with optional dataclass or Pydantic DTOs via QuerySpec.transform().

Run with `uv run examples/dtos.py` from the checkout.
"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from folio import UNSET, Catalog, Database, Page, QuerySpec, Result, Row, Sort, Unset


# 1. Standard-library dataclass DTOs (zero extra dependencies)
@dataclass(frozen=True)
class OrderDTO:
    id: int
    customer_id: int
    total_cents: int

    @property
    def total_dollars(self) -> float:
        return self.total_cents / 100


@dataclass(frozen=True)
class FindOrder(QuerySpec[OrderDTO | None]):
    statement = "store.orders.find"
    scope = ("tenant_id",)

    tenant_id: int
    id: int

    def transform(self, result: Row | None, db: Database) -> OrderDTO | None:
        return OrderDTO(**result) if result is not None else None


@dataclass(frozen=True)
class SearchOrdersDTO(QuerySpec[Result[OrderDTO]]):
    statement = "store.orders.search"
    scope = ("tenant_id",)

    tenant_id: int
    minimum: int | Unset = UNSET

    def validate(self) -> None:
        if self.minimum is not UNSET and self.minimum < 0:
            raise ValueError("minimum must be nonnegative")

    def transform(self, result: Result[Row], db: Database) -> Result[OrderDTO]:
        return Result(
            rows=[OrderDTO(**row) for row in result.rows],
            total=result.total,
        )


def _run_pydantic_demo(db: Database) -> None:
    """Optional Pydantic v2 DTO pattern when pydantic is installed in your app."""
    try:
        from pydantic import BaseModel, ConfigDict  # ty: ignore[import-not-found]
    except ImportError:
        print(
            "Pydantic not installed (optional): install pydantic to run the BaseModel DTO demo."
        )
        return

    class OrderModel(BaseModel):
        model_config = ConfigDict(frozen=True)

        id: int
        customer_id: int
        total_cents: int

    @dataclass(frozen=True)
    class FindOrderModel(QuerySpec[OrderModel | None]):
        statement = "store.orders.find"
        scope = ("tenant_id",)

        tenant_id: int
        id: int

        def transform(self, result: Any, db: Database) -> OrderModel | None:
            return OrderModel.model_validate(result) if result is not None else None

    model = db.run(FindOrderModel(tenant_id=7, id=2))
    print("Pydantic DTO:", model)


def main() -> None:
    here = Path(__file__).parent
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((here / "store.sql").read_text())
        db = Database(connection, Catalog(here / "queries"), read_only=True)

        # Static type checkers infer `OrderDTO | None` and `Result[OrderDTO]`.
        order = db.run(FindOrder(tenant_id=7, id=2))
        print("Dataclass DTO:", order, f"(${order.total_dollars:.2f})" if order else "")

        page = db.run(
            SearchOrdersDTO(tenant_id=7, minimum=1000),
            sort=Sort.desc("total"),
            page=Page(number=1, size=10, with_total=True),
        )
        print("Typed page:", page.rows, "of", page.total)

        _run_pydantic_demo(db)


if __name__ == "__main__":
    main()
