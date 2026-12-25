# Folio

Write SQL in YAML and call it by name from Python. Use Folio to run reads
against an existing SQLite connection or compile SQL and bound parameters for
your own code. Folio supports CTEs, shared predicates, optional filters, sorting
and pagination. Writes and additional database adapters are planned.

## Install

Requires Python 3.11+ and PyYAML. Install from GitHub with uv.

```sh
uv add git+https://github.com/ginesr/folio.git
```

Or install a local checkout into your active environment.

```sh
python -m pip install ./folio
```

The distribution is `folio-sql` and the import is `folio`. Install from the
repository or a local path. The `folio` distribution on PyPI is an unrelated project.

## A first query

Create `queries/customers.yml` in your application.

```yaml
find:
  result: row
  sql: |
    SELECT c.id, c.name
    FROM customers AS c
    WHERE c.id = :id
```

The directory path, filename and entry form the dotted statement name.
For example, `queries/store/orders.yml` with an entry named `latest` becomes
`store.orders.latest`.

```python
from folio import Catalog, Database

catalog = Catalog("queries")
db = Database(connection, catalog)  # Your existing sqlite3 connection
customer = db.run("customers.find", id=42)

# To inspect the SQL without executing it
query = catalog.compile("customers.find", id=42)
```

`query.sql` ends in `WHERE c.id = ?` and `query.params` is `(42,)`.
The application owns the connection, authorization and transactions.
Folio closes its cursors and leaves the connection's row factory unchanged.

| YAML `result` | Return value of `db.run()` |
| --- | --- |
| `rows` (default) | A `Result` with `.rows` as a list of dictionaries and `.total` as an optional integer |
| `row` | One dictionary or `None` when there is no match |
| `value` | Exactly one cell, including `None` for SQL NULL |

Use unique column names or aliases. Duplicate names and invalid result shapes
raise `ResultError`. SQLite failures raise `ExecutionError` with the statement
name and error code.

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

## Catalog rules

- Put trusted SQL in UTF-8 `.yml` files. Use lowercase snake case for file and
  directory names, entries, aliases and parameters. Start each name with a letter.
- Use one `sql` block starting with `SELECT`. Put an optional `WITH` clause in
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

```sh
uv run examples/latest.py
uv run python -m unittest discover -s tests
```

The [example](examples/latest.py) builds an in-memory SQLite database. It prints
Ada's latest order, a page with one of two matching orders, a separate count,
a single order and the tenant's revenue in cents. No external service is required.
