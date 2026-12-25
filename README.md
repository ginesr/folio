# Folio

Keep SQL in YAML and call it by name from Python. Folio binds parameters,
expands shared predicates and runs reads and writes on your existing SQLite,
PostgreSQL or MySQL connection. You can also compile queries offline.

[Quickstart](#quickstart) · [Validation](#validate-a-catalog) · [Drivers](#choose-a-driver) · [Predicates](#shared-predicates) · [Listings](#filter-sort-and-page-a-listing) · [Specs and streaming](#typed-specs-and-streaming) · [Writes](#writes-and-transactions) · [Examples](#run-from-a-checkout)

## Install

Use Python 3.11 or newer. The base install includes PyYAML and works with
Python's built-in SQLite driver. From an application next to a Folio checkout,
choose one command.

```sh
uv add ../folio
uv add '../folio[postgres]'
uv add '../folio[mysql]'
```

For local development use `uv add --editable ../folio`. With pip, install
the same path into your active environment, for example
`python -m pip install '../folio[postgres]'`. To install the version on
GitHub, run `uv add git+https://github.com/ginesr/folio.git`.

The distribution is `folio-sql`. The Python import and command are both
`folio`. The `folio` distribution on PyPI belongs to a different project.

### Vendor Folio without a build-time install

If your build cannot fetch or install packages, copy Folio into your application
on your development machine. From the Folio checkout, run the following with
Bash and `rsync` available.

```sh
./scripts/vendor.sh ../myproject/folio
```

Pass the **package directory** named `folio` beside your `app.py`, or use
`../myproject/src/folio` if the application imports from `src/`. The parent
directory must already exist. The [script](scripts/vendor.sh) copies only
`src/folio/`. Your runtime still needs Python 3.11+, PyYAML 6.0.1 or newer,
and any [database driver](#choose-a-driver) you use. SQLite is built into Python.

Commit the copied directory in your application, including `FOLIO_REVISION`.
It records the checkout's commit with a `-dirty` suffix for local package
changes, or `unknown` when Git metadata is unavailable. Use the usual
`from folio import Catalog, Database` imports and run `python -m folio validate`
from the application directory to check your queries.

To update, rerun the same command from the desired Folio checkout, review the
diff, and commit it in your application. **The script overwrites local edits
and removes obsolete files** in the copy. It refuses a nonempty destination
without `FOLIO_REVISION`. Keep your application code and queries outside it.

## Quickstart

Create `queries/customers.yml` in your application.

```yaml
find:
  result: row
  sql: |
    SELECT c.id, c.name
    FROM customers AS c
    WHERE c.id = :id
```

Save the following as `app.py` and run `uv run python app.py` from the same
directory as `queries/`. The database lives in memory.

```python
import sqlite3
from contextlib import closing
from folio import Catalog, Database

catalog = Catalog("queries")
with closing(sqlite3.connect(":memory:")) as connection:
    connection.execute(
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, tenant_id INTEGER, deleted_at TEXT)"
    )
    connection.execute("INSERT INTO customers VALUES (42, 'Ada', 7, NULL)")
    db = Database(connection, catalog)
    print(db.run("customers.find", id=42))  # {'id': 42, 'name': 'Ada'}
```

The path relative to the catalog root and the entry key form the dotted name.
For example, `queries/store/orders.yml` with a `latest` entry becomes
`store.orders.latest`. If the catalog lives next to your script, resolve its
path relative to the script so it works from any directory.

```python
from pathlib import Path

catalog = Catalog(Path(__file__).parent / "queries")
```

To inspect a statement without running SQL, compile it directly.

```python
query = catalog.compile("customers.find", id=42)
assert query.sql.endswith("WHERE c.id = ?")
assert query.params == (42,)
```

The application supplies the connection and controls authorization.
Folio closes its cursors and leaves the connection's row factory unchanged.

| YAML `result` | Return value of `db.run()` |
| --- | --- |
| `rows` (default) | A `Result` with `.rows` as a list of dictionaries and `.total` as an optional integer |
| `row` | One dictionary or `None` when there is no match |
| `value` | Exactly one cell, including `None` for SQL NULL |

Use unique column names or aliases. Duplicate names and invalid result shapes
raise `ResultError`. Driver failures raise `ExecutionError` with the statement
name and error code.

## Validate a catalog

Run `uv run folio validate` from your application root. The default directory
is `queries/` and the default dialect is SQLite. Both `folio` and
`python -m folio` work after installation.

```sh
uv run folio validate queries/
uv run folio validate queries/ --dialect postgres --list
uv run folio validate queries/ --dialect mysql
```

The command checks all files, including unused predicates. It checks the YAML
structure, names, placeholders, filter and count parameters, ordering, write
guards and known driver restrictions. It needs no database or optional driver.
Run the statements against your database to check SQL syntax, schema and
permissions.

| Exit | Meaning |
| --- | --- |
| `0` | Valid catalog. `--list` prints sorted dotted names in place of a summary. |
| `1` | Missing, empty or invalid catalog. The first error goes to stderr. |
| `2` | Invalid command arguments. |

For example, a delete without an outer `WHERE` produces a diagnostic like this.

```text
folio: /app/queries/orders.yml: orders.remove: delete requires an outer WHERE or allow_all: true
```

## Choose a driver

The PostgreSQL extra provides psycopg 3. This example assumes the `customers`
table already exists on the server.

```python
import os
import psycopg
from folio import Catalog, Database

with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as connection:
    db = Database(connection, Catalog("queries"))
    customer = db.run("customers.find", id=42)
```

For MySQL, pass an existing PyMySQL connection. This example uses environment
variables and lets Folio manage the outermost write transaction.

```python
import os
import pymysql
from folio import Catalog, Database

with pymysql.connect(
    host=os.environ["MYSQL_HOST"],
    user=os.environ["MYSQL_USER"],
    password=os.environ["MYSQL_PASSWORD"],
    database=os.environ["MYSQL_DATABASE"],
    autocommit=True,
) as connection:
    db = Database(connection, Catalog("queries"))
    customer = db.run("customers.find", id=42)
```

Folio detects the driver. Use the SQL dialect of your server in YAML.
Folio translates named binds, including those in CTEs, filters and shared
predicates. It leaves database functions and operators in your SQL.

| Connection | Compile-only dialect | Driver parameters | Generated keys |
| --- | --- | --- | --- |
| `sqlite3` | `sqlite` (default) | `?` | `last_id` or `RETURNING` |
| psycopg 3 | `postgres` | `%s` | `RETURNING id` |
| PyMySQL | `mysql` | `%s` | `last_id` for an auto-increment insert |

For compile-only use, select the dialect explicitly, for example
`Catalog("queries", dialect="postgres")`. When compiling through an existing
`Database`, use `db.catalog.compile(...)`. Pass the resulting SQL and parameter
tuple together to the driver, including an empty tuple. Write ordinary percent
signs in YAML. Folio escapes literal percent signs for the two `%s` drivers.

## Shared predicates

Define a recurring condition once in `queries/_predicates.yml`.

```yaml
visible: |
  {alias}.tenant_id = :tenant_id
  AND {alias}.deleted_at IS NULL
```

Add another entry to `queries/customers.yml`. Reload the catalog after editing it.

```yaml
selected:
  sql: |
    SELECT c.id, c.name
    FROM customers AS c
    WHERE {{use:visible(c)}}
      AND c.id IN (:ids[])
    ORDER BY c.id
```

```python
catalog = Catalog("queries")
query = catalog.compile("customers.selected", tenant_id=7, ids=[2, 4])
assert query.params == (7, 2, 4)
```

Folio expands each predicate in parentheses, so an `OR` inside it stays grouped.
The alias must be a single identifier written in the catalog. Each predicate
must reference `{alias}` and cannot include another predicate. Supply the tenant
from your application's authorized context.

For a complete example, see [latest orders](examples/queries/store/orders.yml).
It reuses the same predicate in a CTE and an outer query, then uses a window
function to pick the latest visible order per customer.

## Filter, sort and page a listing

In `queries/store/orders.yml`, reuse the `visible` predicate above.

```yaml
search:
  sql: |
    SELECT o.id, o.customer_id, o.total_cents
    FROM orders AS o
    WHERE {{use:visible(o)}}
      {{filters}}
    {{order}}
    {{page}}
  count: |
    SELECT COUNT(*) FROM orders AS o
    WHERE {{use:visible(o)}}
      {{filters}}
  filters:
    minimum: AND o.total_cents >= :minimum
    customers: AND o.customer_id IN (:customer_ids[])
    period: AND o.created_at BETWEEN :start AND :end
  sort:
    date: o.created_at
    total: o.total_cents
    id: o.id
  default_sort:
    - date DESC
    - id DESC
```

```python
from folio import Page, Sort

db = Database(connection, Catalog("queries"))
criteria = {"tenant_id": 7, "minimum": 1000}
result = db.run(
    "store.orders.search",
    **criteria,
    sort=Sort.desc("total"),
    page=Page(number=1, size=25, with_total=True),
)
print(result.rows, result.total)

# When only the total is needed
matches = db.count("store.orders.search", **criteria)
```

Put each slot on its own line. Each is optional.

- **Filters** go after a fixed `WHERE` condition. Start each filter with `AND`
  and parenthesize alternatives. Folio applies blocks in alphabetical key order.
  Supplying any parameter in a block activates the whole block, even for `0`,
  `""` or `None`. For example, `start` requires `end`. Keep each block's
  parameter names distinct from other blocks and fixed SQL.
- **Ordering** uses keys from `sort`. Choose `Sort.asc("date")`,
  `Sort.desc("total")` or `Sort.by(total="DESC", id="ASC")`. Unrequested
  default keys follow the selected keys. End the defaults with a unique
  tie-breaker. For fixed ordering, write `ORDER BY` directly and omit
  `{{order}}`, `sort` and `default_sort`.
- **Pagination** requires ordering and a `Page`. Put `{{page}}` last.
  Page numbers start at 1 unless you set `base=0`. Sizes range from 1 to 100.
  Folio binds both the limit and offset as integers.

A page normally runs one query and leaves `total` as `None`. Setting
`with_total=True` runs the explicit `count` once, even for an empty page.
Write it to count the same logical rows, including any grouping. It shares the
`with` block, static parameter names and active filters. Omit ordering and
pagination from the count. Use an application transaction if both reads need
the same snapshot.

For SQL only, `catalog.compile()` accepts the same controls and returns the
optional count query in `query.count`. Use `catalog.compile_count()` or
`db.count()` with just the filter and fixed parameters.

## Typed specs and streaming

Use a dataclass when a query needs application validation or derived inputs.
This example uses the `store.orders.search` listing above.

```python
from dataclasses import dataclass
from folio import UNSET, Page, QuerySpec, Unset

@dataclass(frozen=True)
class SearchOrders(QuerySpec):
    statement = "store.orders.search"
    scope = ("tenant_id",)

    tenant_id: int
    minimum: int | Unset = UNSET

    def validate(self):
        if self.minimum is not UNSET and self.minimum < 0:
            raise ValueError("minimum must be nonnegative")

criteria = SearchOrders(tenant_id=7, minimum=1000)
page = db.run(criteria, page=Page(1, 25))
total = db.count(criteria)

with db.cursor(criteria, page=Page(1, 25)) as rows:
    for order in rows:
        print(order["id"])
```

Annotations support static type checking. Put runtime rules in `validate()`.
`UNSET` omits an input, while an explicit `None` binds SQL NULL. Pass
`page` and `sort` separately. The spec supplies all other parameters.

- `prepare_binds(self, values)` returns a mapping of SQL parameters. Required
  `scope` fields must be present, non-null and unchanged.
- `transform(self, result, db)` runs on the materialized result of `run` or
  `execute`. Inside it, `self.read(db, "store.orders.revenue")` forwards the
  same tenant scope to a related read. The application supplies trusted scope.
- Counts and streams skip transformation. `execute_many` accepts the statement
  name and an iterable of mappings.

Streaming works for `rows` reads without totals. For an unpaged export use
a query without `{{page}}` and omit the `Page` argument. Folio fetches up to
256 rows at a time with a SQLite cursor, a PostgreSQL named cursor inside a
transaction or a PyMySQL unbuffered cursor. Keep the connection dedicated to
the stream until the `with` block exits. Even an early exit closes the cursor.

## Writes and transactions

This example targets SQLite. Declare `operation` on each write. It defaults
to `select` and must match the SQL verb. Put these statements in
`queries/store/management.yml` and keep the shared `visible` predicate in
`queries/_predicates.yml`.

```yaml
create:
  operation: insert
  sql: |
    INSERT INTO orders (tenant_id, customer_id, total_cents)
    VALUES (:tenant_id, :customer_id, :total_cents)

add_item:
  operation: insert
  sql: |
    INSERT INTO order_items (order_id, product_id, quantity)
    VALUES (:order_id, :product_id, :quantity)

revise_total:
  operation: update
  result: row
  sql: |
    UPDATE orders AS o SET total_cents = :total_cents
    WHERE {{use:visible(o)}} AND o.id = :id
    RETURNING id, total_cents

remove:
  operation: delete
  sql: |
    DELETE FROM orders AS o
    WHERE {{use:visible(o)}} AND o.id = :id
```

```python
db = Database(connection, Catalog("queries"))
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

updated = db.execute(
    "store.management.revise_total", tenant_id=7, id=order.last_id, total_cents=3500
)
print(items.rowcount, updated)
```

- **Plain writes** return a `WriteResult` with the affected `rowcount`. For
  MySQL auto-increment inserts, `last_id` holds the generated ID. For a
  successful SQLite insert, `last_id` holds the last rowid when Folio
  can verify the target using SQLite 3.37+ table metadata. It is `None` for
  ambiguous targets, `WITHOUT ROWID` tables, skipped inserts, `DO UPDATE`
  upserts, other operations and batches.
- **RETURNING** uses the same `rows`, `row` and `value` shapes as reads on
  PostgreSQL and SQLite 3.35+. Folio rejects `RETURNING` for MySQL before
  execution. Use `RETURNING id` and `result: value` for an explicit key on
  supported drivers. A shape error rolls back the write.
- **Batches** accept an iterable of mappings. Folio binds every item before
  executing the batch and returns the combined row count. Empty batches affect
  zero rows. Use individual `execute` calls inside a transaction when you need
  `RETURNING` results.
- **Transactions** commit on success and roll back on exceptions. Each
  standalone write or batch is atomic. If the connection already has an
  active transaction, Folio uses a savepoint and leaves the outer commit to
  its owner. Nested blocks work the same way. Avoid SQLite's `OR ROLLBACK`
  conflict policy when you need to preserve an outer transaction.

For PostgreSQL, Folio uses psycopg's transaction context. An existing
transaction, including one started by a prior read, remains caller-owned.
For MySQL, use transactional tables such as InnoDB. With PyMySQL autocommit
disabled, the caller commits or rolls back. With autocommit enabled, Folio
manages the outermost transaction unless the application started one.

Updates and deletes require an outer `WHERE`. Only add `allow_all: true` to a
definition when a full-table change is intentional. This check verifies the
presence of the clause. Your application must still provide the correct scope.
Listing controls are for reads only.

Use `Database(connection, catalog, read_only=True)` to disable both write
methods on that instance. For compile-only use, `catalog.compile()` returns
the SQL, parameters and declared operation without executing the statement.

## Catalog rules

- Put trusted SQL in UTF-8 `.yml` files. Use lowercase snake case for file and
  directory names, entries, aliases and parameters. Start each name with a letter.
- Start `sql` with `SELECT` or the declared write verb. Put an optional `WITH` clause in
  a separate `with` block. Omit the final semicolon.
- Use `:name` for scalar values. Repeated names reuse the same input in SQL
  order. `None` binds SQL NULL. Missing and extra arguments raise `BindError`.
- Use `:ids[]` for a nonempty list or tuple of scalars. Each item gets its own
  placeholder. Write the parentheses yourself, as in `IN (:ids[])`.
- Placeholders inside SQLite quoted strings, quoted identifiers, `--` comments
  and `/* ... */` comments are left alone.
- Files load on first use. A `Catalog` caches compiled definitions for its
  lifetime. Create a new instance after editing a file.
- Call `catalog.validate()` to load every definition and return sorted names.
  Invalid definitions and unknown statements raise `CatalogError`. All Folio
  errors inherit from `FolioError`.

Validation checks the catalog format and placeholder syntax. Only the database
can check the full SQL against your schema. Keep SQL and statement selection
under application control and use database permissions to restrict access.

## Run from a checkout

Run these commands from the Folio repository. All four scripts use in-memory
SQLite databases and the [sample catalog](examples/queries). The write example
uses SQLite 3.37+.

| Command | What to look for |
| --- | --- |
| [`uv run examples/quickstart.py`](examples/quickstart.py) | A named lookup returns Ada as a dictionary. |
| [`uv run examples/latest.py`](examples/latest.py) | A window function skips a deleted order. A typed spec pages, counts and streams the matching orders. |
| [`uv run examples/report.py`](examples/report.py) | `prepare_binds` converts a date range into two parameters. `transform` gets customer names in one scoped read per nonempty page. |
| [`uv run examples/writes.py`](examples/writes.py) | An invalid item quantity rolls back a price change. The order still costs 3,200 cents. |

```sh
uv run folio validate examples/queries --list
uv run python -m unittest discover -s tests
```

The sample writes include SQLite `RETURNING`. Validating that catalog with
`--dialect mysql` demonstrates the unsupported operation diagnostic.

The default run skips integration tests without their connection settings.
For a full run, set `FOLIO_POSTGRES_DSN` to a psycopg connection string and
`FOLIO_MYSQL_URL` to a `mysql://user:password@host:port/database` URL for
dedicated test databases. The tests use connection-local temporary tables.

```sh
uv run --all-extras python -m unittest discover -s tests
```
