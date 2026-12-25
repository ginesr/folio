"""Run with uv run examples/latest.py from the checkout."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from folio import UNSET, Catalog, Database, Page, QuerySpec, Sort, Unset


@dataclass(frozen=True)
class SearchOrders(QuerySpec):
    statement = "store.orders.search"
    scope = ("tenant_id",)

    tenant_id: int
    minimum: int | Unset = UNSET

    def validate(self):
        if self.minimum is not UNSET and self.minimum < 0:
            raise ValueError("minimum must be nonnegative")


def main():
    catalog = Catalog(Path(__file__).parent / "queries")
    query = catalog.compile(
        "store.orders.latest", tenant_id=7, customer_ids=[1, 2, 3], minimum=1000
    )
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(Path(__file__).with_name("store.sql").read_text())
        for row in connection.execute(query.sql, query.params):
            print(row)

        db = Database(connection, catalog)
        criteria = SearchOrders(tenant_id=7, minimum=1000)
        page = db.run(
            criteria,
            sort=Sort.desc("total"),
            page=Page(number=1, size=1, with_total=True),
        )
        print(page.rows, "of", page.total)
        print("Matching orders", db.count(criteria))
        with db.cursor(criteria, page=Page(number=1, size=25)) as rows:
            for order in rows:
                print("Streaming order", order["id"])
        print("Order", db.run("store.orders.find", tenant_id=7, id=2))
        print("Revenue in cents", db.run("store.orders.revenue", tenant_id=7))


if __name__ == "__main__":
    main()
