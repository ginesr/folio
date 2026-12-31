# Folio

Keep SQL in YAML and call it by name from Python. Folio binds parameters,
expands shared predicates and runs reads and writes on your existing SQLite,
PostgreSQL or MySQL connection. You can also compile queries offline.

[Quickstart](#quickstart) · [CLI & Typing](#validate-inspect-compile-and-stub-a-catalog) · [Drivers](#choose-a-driver) · [Predicates](#shared-predicates) · [Listings](#filter-sort-and-page-a-listing) · [Specs, DTOs and streaming](#typed-specs-dtos-and-streaming) · [Writes](#writes-and-transactions) · [Examples](#run-from-a-checkout) · [Roadmap](FEATURES.md) · [Agent Skill](skills/folio/SKILL.md)

## Install

Use Python 3.12 or newer. The base install includes PyYAML and works with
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
`src/folio/`. Your runtime still needs Python 3.12+, PyYAML 6.0.1 or newer,
and any [database driver](#choose-a-driver) you use. SQLite is built into Python.

Commit the copied directory in your application, including `FOLIO_REVISION`.
It records the checkout's commit (or `unknown` when Git metadata is
unavailable). By default the script refuses uncommitted changes in `src/folio`
(pass `--allow-dirty` for local testing, which stamps a `-dirty` suffix). Use
the usual `from folio import Catalog, Database` imports and run
`python -m folio validate` from the application directory to check your
queries.

To verify a vendored copy matches the checkout without modifying files, run:

```sh
./scripts/vendor.sh --check ../myproject/folio
```

To update, commit upstream changes in Folio first, rerun the vendor command,
review the diff, and commit it in your application. The script refuses to
overwrite local edits in an existing vendored copy (relative to its recorded
`FOLIO_REVISION`) unless you pass `--force`, and refuses a nonempty destination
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
name (`exc.statement`), error code (`exc.code`), DB-API exception class name
(`exc.driver_error`) and `exc.operational` (`True` for driver
`OperationalError`), without leaking raw driver messages or bound data.

## Validate, inspect, compile and stub a catalog

Run Folio's offline CLI commands from your application root. The default
directory is `queries/` and the default dialect is SQLite. Both `folio` and
`python -m folio` work after installation, with no database connection needed.

```sh
# Validate every file and report all errors (add --json for machine-readable output)
uv run folio validate queries/
uv run folio validate queries/ --dialect postgres --list
uv run folio validate queries/ --dialect mysql --json

# Inspect statements, descriptions, params, filters, sorting and paging
uv run folio inspect -d queries/
uv run folio inspect store.orders.search -d queries/ --json

# Compile one statement offline with sample params and controls
uv run folio compile store.orders.search -d queries/ --dialect postgres \
  -p tenant_id=7 -p minimum=1000 --sort "total DESC" --page 1:25 --with-total

# Generate PEP 484 TypedDatabase / TypedCatalog protocols for type checkers
uv run folio stub -d queries/ --dialect postgres -o app/query_types.py
```

`validate` checks all files, including unused predicates: YAML structure,
names, placeholders, filter and count parameters, ordering, write guards and
known driver restrictions. Run the statements against your database to check
SQL syntax, schema and permissions.

| Exit | Meaning |
| --- | --- |
| `0` | Command succeeded. `validate --list` prints sorted dotted names. |
| `1` | Missing, empty or invalid catalog, or bind/dialect failure. Errors go to stderr (or JSON stdout with `--json`). |
| `2` | Invalid command arguments. |

For example, a delete without an outer `WHERE` produces a diagnostic like this.

```text
folio: /app/queries/orders.yml: orders.remove: delete requires an outer WHERE or allow_all: true
```

To use generated stubs with `ty` (or any PEP 484 type checker), cast
your `Database` instance to the generated `TypedDatabase` protocol:

```python
from typing import cast
from app.query_types import TypedDatabase

typed_db = cast(TypedDatabase, Database(connection, catalog))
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

### Plug an existing MySQL connection into Folio

Folio natively supports all three synchronous MySQL drivers: **`PyMySQL`**,
**`mysqlclient` (`MySQLdb`)**, and **`mysql-connector-python`** (both pure
Python and C-extension connections).

If your application already has one of those MySQL drivers installed, you only
need the base `folio-sql` install (or a vendored `folio/` copy) — no `[mysql]`
extra is required. Keep one `Catalog` at startup so compiled statements stay
cached in memory, and wrap each checked-out connection with `Database(conn, CATALOG)`.

Create `queries/users.yml` and validate it offline for MySQL (`uv run folio validate queries/ --dialect mysql`):

```yaml
find:
  description: Fetch one active user by id.
  result: row
  sql: |
    SELECT id, email, name
    FROM users
    WHERE id = :id AND deleted_at IS NULL

create:
  description: Insert a user and return auto-increment last_id.
  operation: insert
  sql: |
    INSERT INTO users (email, name)
    VALUES (:email, :name)

rename:
  operation: update
  sql: |
    UPDATE users
    SET name = :name
    WHERE id = :id
```

Then plug your existing connection factory into Folio:

```python
import os
from pathlib import Path
import pymysql
from folio import Catalog, Database

# Load once at app startup (lazy per-file, cached in memory).
CATALOG = Catalog(Path(__file__).parent / "queries", dialect="mysql")


# Your existing app's connection factory / pool checkout.
def get_mysql_connection():
    return pymysql.connect(
        host=os.environ["MYSQL_HOST"],
        user=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"],
        database=os.environ["MYSQL_DATABASE"],
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,  # Folio leaves this untouched
    )


def create_and_fetch_user(email: str, name: str) -> dict | None:
    with get_mysql_connection() as conn:
        # Plug existing connection into Folio (cheap wrapper, no I/O)
        db = Database(conn, CATALOG)

        with db.transaction():
            created = db.execute("users.create", email=email, name=name)
            user_id = created.last_id  # MySQL auto-increment ID
            db.execute("users.rename", id=user_id, name=name.strip())

        return db.run("users.find", id=user_id)
```

With `autocommit=True`, Folio manages `BEGIN` / `COMMIT` / `ROLLBACK` around
writes and `with db.transaction():`. If your existing connection uses
`autocommit=False` or already has an open transaction (`conn.begin()` or
`conn.start_transaction()`), Folio uses `SAVEPOINT`s and leaves the outer
commit or rollback to your application.

The exact same `Database(conn, CATALOG)` pattern works with `MySQLdb.connect(...)`
(`mysqlclient`) and `mysql.connector.connect(...)` (`mysql-connector-python`).

| Connection | Compile-only dialect | Driver parameters | Generated keys |
| --- | --- | --- | --- |
| `sqlite3` | `sqlite` (default) | `?` | `last_id` or `RETURNING` |
| psycopg 3 | `postgres` | `%s` | `RETURNING id` |
| PyMySQL / `mysqlclient` / `mysql-connector-python` | `mysql` | `%s` | `last_id` for an auto-increment insert |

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

For medium and large catalogs, you can also add directory-scoped
`_predicates.yml` files (for example `queries/billing/_predicates.yml`). A
query inherits predicates from the root down through its ancestor directories;
sibling directories stay isolated, and a child directory cannot shadow an
ancestor predicate name.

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
  `Sort.desc("total")`, `Sort.desc("date", nulls="last")` or
  `Sort.by(total="DESC NULLS LAST", id="ASC")`. Unrequested default keys follow
  the selected keys. End the defaults with a unique tie-breaker. `NULLS FIRST`
  and `NULLS LAST` work on SQLite and PostgreSQL and are rejected on MySQL. For
  fixed ordering, write `ORDER BY` directly and omit `{{order}}`, `sort` and
  `default_sort`.
- **Pagination** requires ordering and a `Page`. Put `{{page}}` last.
  Page numbers start at 1 unless you set `base=0`. Sizes range from 1 to 100 by
  default; raise the cap for a specific listing with `max_page_size:` in YAML
  and pass a matching `Page(..., max_size=...)`. Folio binds both the limit and
  offset as integers.

A page normally runs one query and leaves `total` as `None`. Setting
`with_total=True` runs the explicit `count` once, even for an empty page.
Write it to count the same logical rows, including any grouping. It shares the
`with` block, static parameter names and active filters. Omit ordering and
pagination from the count. Use an application transaction if both reads need
the same snapshot.

For SQL only, `catalog.compile()` accepts the same controls and returns the
optional count query in `query.count`. Use `catalog.compile_count()` or
`db.count()` with just the filter and fixed parameters.

## Typed specs, DTOs and streaming

Use a dataclass when a query needs application validation, derived inputs, or
typed DTO mapping. `QuerySpec[R]` and `Result[T]` are generic so static type
checkers infer the return type of `db.run(spec)` and `db.execute(spec)` without
forcing table models. This example uses the `store.orders.search` listing above.

```python
from dataclasses import dataclass
from folio import UNSET, Page, QuerySpec, Result, Row, Unset

@dataclass(frozen=True)
class OrderDTO:
    id: int
    customer_id: int
    total_cents: int

@dataclass(frozen=True)
class SearchOrders(QuerySpec[Result[OrderDTO]]):
    statement = "store.orders.search"
    scope = ("tenant_id",)

    tenant_id: int
    minimum: int | Unset = UNSET

    def validate(self):
        if self.minimum is not UNSET and self.minimum < 0:
            raise ValueError("minimum must be nonnegative")

    def transform(self, result: Result[Row], db) -> Result[OrderDTO]:
        return Result([OrderDTO(**row) for row in result.rows], result.total)

criteria = SearchOrders(tenant_id=7, minimum=1000)
page = db.run(criteria, page=Page(1, 25))  # Result[OrderDTO]
total = db.count(criteria)

with db.cursor(criteria, page=Page(1, 25)) as rows:
    for order in rows:
        print(order["id"])
```

See [examples/dtos.py](examples/dtos.py) for both stdlib `@dataclass` and
optional Pydantic `BaseModel` DTO examples.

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
256 rows at a time by default (override with `db.cursor(..., batch_size=N)`)
with a SQLite cursor, a PostgreSQL named cursor inside a transaction or a
PyMySQL unbuffered cursor. Keep the connection dedicated to the stream until
the `with` block exits. Even an early exit closes the cursor.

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
methods on that instance. Pass an optional `on_query` callback to
`Database(connection, catalog, on_query=handler)` to observe completed or failed
queries via `QueryEvent` (`statement`, `operation`, `dialect`, `duration_ms`,
`rowcount`, `batch_size`, `streaming`, parameterized `sql`, and `error` code —
never bound values or raw driver text). Exceptions raised by `on_query` are
isolated so telemetry failures cannot roll back writes or mask database errors. For compile-only use, `catalog.compile()`
returns the SQL, parameters and declared operation without executing the
statement.

## Catalog rules

- Put trusted SQL in UTF-8 `.yml` files. Use lowercase snake case for file and
  directory names, entries, aliases and parameters. Start each name with a letter.
- Add an optional `description:` field to statements (and predicates) so
  humans and agents can read query intent via `folio inspect`.
- Start `sql` with `SELECT` or the declared write verb (`insert`, `update`,
  `delete`, or PostgreSQL `merge`). Top-level row locking (`SELECT ... FOR
  UPDATE` / `FOR SHARE` on PostgreSQL and MySQL; `FOR NO KEY UPDATE` / `FOR KEY
  SHARE` on PostgreSQL) is checked against the target dialect and rejected on
  SQLite. Put an optional `WITH` clause in a separate `with` block (PostgreSQL
  write statements may include data-modifying CTEs such as `WITH archived AS
  (INSERT ...)`). Omit the final semicolon.
- Use `:name` for scalar values. Repeated names reuse the same input in SQL
  order. `None` binds SQL NULL. Missing and extra arguments raise `BindError`.
- Use `:ids[]` for a nonempty list or tuple of scalars. Each item gets its own
  placeholder. Write the parentheses yourself, as in `IN (:ids[])`.
- Use `Array([...])` (imported from `folio`) to bind native PostgreSQL arrays
  (such as `WHERE id = ANY(:ids)` or `TEXT[]` inserts). Empty arrays are
  allowed; non-PostgreSQL dialects reject `Array` before execution.
- Placeholders inside SQLite quoted strings, quoted identifiers, `--` comments
  and `/* ... */` comments are left alone. PostgreSQL operators including `::`,
  `?`, `@>`, `<@`, `@@` (full-text search) and `@?` (JSONPath) are supported.
- Files load on first use. A `Catalog` caches compiled definitions for its
  lifetime. Create a new instance after editing a file.
- Call `catalog.validate()` to load every definition and return sorted names,
  or `catalog.check()` to collect all errors at once. Invalid definitions and
  unknown statements raise `CatalogError`. All Folio errors inherit from
  `FolioError`.

Validation checks the catalog format and placeholder syntax. Only the database
can check the full SQL against your schema. Keep SQL and statement selection
under application control and use database permissions to restrict access.

## Agent skill

To teach coding agents in any consuming application how to inspect, validate,
compile, and write Folio catalogs, copy [skills/folio/SKILL.md](skills/folio/SKILL.md)
into your project (for example `.agents/skills/folio/SKILL.md`).

See [FEATURES.md](FEATURES.md) for planned future additions and explicit
non-goals.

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
| [`uv run examples/dtos.py`](examples/dtos.py) | Optional `@dataclass` (and Pydantic) DTO mapping through generic `QuerySpec[R].transform()`. |

```sh
uv run folio validate examples/queries --list
uv run python -m unittest discover -s tests
uv run ty check
uv run ruff check src tests examples
```

The test suite also runs `ty check` (including generated stubs) and `ruff`
checks automatically when the `dev` dependency group is installed.

The sample writes include SQLite `RETURNING`. Validating that catalog with
`--dialect mysql` demonstrates the unsupported operation diagnostic.

The default run skips integration tests without their connection settings.
For a full run, set `FOLIO_POSTGRES_DSN` to a psycopg connection string and
`FOLIO_MYSQL_URL` to a `mysql://user:password@host:port/database` URL for
dedicated test databases. The tests use connection-local temporary tables.

```sh
uv run --all-extras python -m unittest discover -s tests
```
