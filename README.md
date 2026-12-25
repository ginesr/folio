# Folio

Write SQL in YAML and call it by name from Python. Folio compiles a query into
SQL with `?` placeholders and a separate tuple of values. You pass both to your
database connection.

The first version covers `SELECT` statements, CTEs and shared predicates. The
examples use Python's built-in `sqlite3`. Execution helpers, pagination, writes
and other database adapters are planned.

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
  sql: |
    SELECT c.id, c.name
    FROM customers AS c
    WHERE c.id = :id
```

The directory path, filename and entry form the dotted statement name.
For example, `queries/store/orders.yml` with an entry named `latest` becomes
`store.orders.latest`.

```python
from folio import Catalog

catalog = Catalog("queries")
query = catalog.compile("customers.find", id=42)

# With an existing SQLite connection and customers table
customer = connection.execute(query.sql, query.params).fetchone()
```

`query.sql` ends in `WHERE c.id = ?` and `query.params` is `(42,)`.
The application owns the connection, authorization and transactions.

## Shared predicates

Define a recurring condition once in `queries/_predicates.yml`.

```yaml
visible: |
  {alias}.tenant_id = :tenant_id
  AND {alias}.deleted_at IS NULL
```

Add another entry to `queries/customers.yml`.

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
  Invalid definitions and unknown statements raise `CatalogError`. Both error
  classes inherit from `FolioError`.

Validation checks the catalog format and placeholder syntax. Only the database
can check the full SQL against your schema. Keep SQL and statement selection
under application control and use database permissions to restrict access.

## Run from a checkout

```sh
uv run examples/latest.py
uv run python -m unittest discover -s tests
```

The [example](examples/latest.py) builds an in-memory SQLite database and prints
`(2, 'Ada', 3200)`. No external service is required.
