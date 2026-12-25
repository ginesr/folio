"""Run with uv run examples/quickstart.py from the checkout."""

import sqlite3
from contextlib import closing
from pathlib import Path

from folio import Catalog, Database

catalog = Catalog(Path(__file__).parent / "queries")

with closing(sqlite3.connect(":memory:")) as connection:
    connection.execute(
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, tenant_id INTEGER, deleted_at TEXT)"
    )
    connection.execute("INSERT INTO customers VALUES (42, 'Ada', 7, NULL)")
    db = Database(connection, catalog)
    print(db.run("customers.find", id=42))
