"""Build a customer report with one lookup per page, even for repeated buyers."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from folio import Catalog, Database, Page, QuerySpec, Result, Sort


@dataclass(frozen=True)
class OrderReport(QuerySpec):
    statement = "store.orders.search"
    scope = ("tenant_id",)

    tenant_id: int
    period: tuple[date, date]

    def validate(self):
        start, end = self.period
        if start > end:
            raise ValueError("The report period ends before it starts")

    def prepare_binds(self, values):
        start, end = values.pop("period")
        return {**values, "start": start.isoformat(), "end": end.isoformat()}

    def transform(self, result: Result, db: Database) -> Result:
        # An empty page has no IDs to bind, but can still have a nonzero total.
        if not result.rows:
            return result
        ids = list(dict.fromkeys(row["customer_id"] for row in result.rows))
        customers = self.read(db, "customers.selected", ids=ids)
        names = {row["id"]: row["name"] for row in customers.rows}
        return Result(
            [dict(row, customer=names.get(row["customer_id"])) for row in result.rows],
            result.total,
        )


def main():
    here = Path(__file__).parent
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((here / "store.sql").read_text())
        db = Database(connection, Catalog(here / "queries"), read_only=True)
        report = OrderReport(tenant_id=7, period=(date(2026, 1, 1), date(2026, 1, 31)))
        result = db.run(
            report, page=Page(1, 2, with_total=True), sort=Sort.desc("total")
        )
        for order in result.rows:
            print(order["id"], order["customer"], order["total_cents"])
        print("Matching orders", result.total)


if __name__ == "__main__":
    main()
