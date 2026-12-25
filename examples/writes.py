"""Run with uv run examples/writes.py from the checkout."""

import sqlite3
from contextlib import closing
from pathlib import Path

from folio import Catalog, Database, ExecutionError


def main():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE orders (
              id INTEGER PRIMARY KEY, tenant_id, customer_id, total_cents, deleted_at
            );
            CREATE TABLE order_items (
              order_id NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
              product_id, quantity CHECK (quantity > 0),
              PRIMARY KEY (order_id, product_id)
            );
        """)
        db = Database(connection, Catalog(Path(__file__).parent / "queries"))
        with db.transaction():
            order = db.execute(
                "store.management.create", tenant_id=7, customer_id=1, total_cents=3200
            )
            items = db.execute_many(
                "store.management.add_item",
                [
                    {"order_id": order.last_id, "product_id": 10, "quantity": 1},
                    {"order_id": order.last_id, "product_id": 20, "quantity": 2},
                ],
            )
        print("Items inserted", items.rowcount)

        scope = {"tenant_id": 7, "id": order.last_id}
        try:
            with db.transaction():
                db.execute("store.management.revise_total", **scope, total_cents=4100)
                # The invalid quantity rolls back the price change too.
                db.execute(
                    "store.management.add_item",
                    order_id=order.last_id,
                    product_id=30,
                    quantity=0,
                )
        except ExecutionError as error:
            print("Rolled back", error)
        print("After rollback", db.run("store.orders.find", **scope))
        print(
            "Updated",
            db.execute("store.management.revise_total", **scope, total_cents=3500),
        )
        print("Deleted", db.execute("store.management.remove", **scope).rowcount)


if __name__ == "__main__":
    main()
