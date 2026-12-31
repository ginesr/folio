---
name: folio
description: Write, validate, inspect, compile, and call SQL catalogs with Folio (folio-sql). Use whenever working on a Python app that stores SQL in a YAML catalog (queries/*.yml, _predicates.yml), runs queries via folio.Database / folio.Catalog / QuerySpec, generates typed query protocols with folio stub, or plugs SQLite, PostgreSQL (psycopg 3), or MySQL (PyMySQL, mysqlclient, mysql-connector-python) connections into Folio.
---

# Folio SQL Catalog Skill

Folio keeps raw SQL in UTF-8 `.yml` files and executes statements by dotted name from synchronous Python — no ORM, no Jinja, no async.

## Hard Rules

1. **Always inspect before guessing.** Run `folio inspect` before referencing statement names, parameter names, filter groups, or sort keys.
2. **Always validate after editing YAML.** Run `folio validate <dir> --dialect <dialect> --json` and fix every reported error in one pass.
3. **Synchronous only.** Never introduce `async`/`await` or async drivers around Folio.
4. **No Jinja or string formatting in SQL.** Use only Folio slots (`{{filters}}`, `{{order}}`, `{{page}}`), shared predicates (`{{use:name(alias)}}`), and typed parameter binds.
5. **Never log or surface bound parameter values.** Use `ExecutionError.statement`, `ExecutionError.code`, and `QueryEvent` (which omits params).

## CLI Workflow

```sh
# 1. List every statement, description, params, filters, sort keys, and paging rules
uv run folio inspect -d queries --json

# 2. Inspect one statement in detail
uv run folio inspect store.orders.search -d queries --json

# 3. Validate the whole catalog offline (reports all errors at once)
uv run folio validate queries --dialect mysql --json

# 4. Dry-run compile a statement offline to inspect SQL & parameter order
uv run folio compile store.orders.search -d queries --dialect postgres \
  -p tenant_id=7 -p minimum=1000 --sort "total DESC" --page 1:25 --with-total --json

# 5. Regenerate PEP 484 TypedDatabase / TypedCatalog protocols after YAML edits
uv run folio stub -d queries --dialect postgres -o app/query_types.py
```

## Catalog YAML Rules

- **Paths & names**: Lowercase `snake_case` starting with a letter (`[a-z][a-z0-9_]*`), `.yml` extension only, no symlinks. `queries/store/orders.yml` key `search` becomes `store.orders.search`.
- **Allowed fields**:
  - Reads (`operation: select`, default): `sql`, `with`, `result` (`rows` | `row` | `value`), `description`, `count`, `filters`, `sort`, `default_sort`, `max_page_size`.
  - Writes (`operation: insert | update | delete | merge`): `sql`, `with`, `result` (only with outer `RETURNING`), `description`, plus `allow_all: true` (only for `update` | `delete` without an outer `WHERE`).
- **SQL shape**:
  - Put `WITH ...` in the separate `with:` block; start `sql:` with `SELECT`, `INSERT`, `UPDATE`, `DELETE`, or `MERGE`.
  - Omit trailing semicolons.
  - Use unique output column names or aliases (`ResultError` on duplicates).
- **Parameters**:
  - `:name` binds one scalar (`None` -> SQL `NULL`). Raw `list`/`tuple`/`set`/`dict` are rejected.
  - `:ids[]` expands a nonempty `list` or `tuple` of scalars into placeholders (`IN (:ids[])` — write the parentheses yourself).
  - `Array([...])` (from `folio`) binds native PostgreSQL arrays (`WHERE id = ANY(:ids)` or `TEXT[]` inserts); allows empty arrays and is rejected on `sqlite`/`mysql`.
- **Shared predicates (`_predicates.yml`)**:
  - Root `queries/_predicates.yml` and directory-scoped `queries/<domain>/_predicates.yml` are inherited from root down to each query's directory.
  - Sibling directories are isolated; child directories cannot shadow an ancestor predicate name.
  - Each predicate must contain `{alias}`, cannot nest another predicate, and cannot contain outer SQL clauses. Expand via `{{use:name(alias)}}`.
- **Listings**:
  - Put `{{filters}}`, `{{order}}`, and `{{page}}` on their own lines; `{{order}}` and `{{page}}` must come last.
  - Every filter block must start with `AND`, parenthesize any `OR`/`XOR`, and use parameter names distinct from fixed SQL and other filters.
  - `sort` expressions must be static. `default_sort` accepts `key ASC|DESC [NULLS FIRST|LAST]`.
  - `{{page}}` requires ordering (`ORDER BY` or `{{order}}`). Default max page size is `100`; raise with `max_page_size:` in YAML and `Page(..., max_size=...)` at call time.

## Dialect Matrix

| Feature | `sqlite` | `postgres` | `mysql` |
| --- | --- | --- | --- |
| Supported drivers | `sqlite3` | `psycopg` 3 | `PyMySQL`, `mysqlclient` (`MySQLdb`), `mysql-connector-python` |
| `RETURNING` | Yes (3.35+) | Yes | Rejected |
| `MERGE` | Rejected | Yes | Rejected |
| Data-modifying CTEs (`with:` on writes) | Rejected | Yes | Rejected |
| `Array([...])` | Rejected | Yes | Rejected |
| `NULLS FIRST` / `LAST` | Yes | Yes | Rejected |
| `FOR UPDATE` / `FOR SHARE` | Rejected | Yes | Yes |
| `FOR NO KEY UPDATE` / `FOR KEY SHARE` | Rejected | Yes | Rejected |

## Partial `UPDATE` / `PATCH` Recipe (No Jinja Needed)

For non-nullable optional fields, use `COALESCE`:

```yaml
patch_profile:
  operation: update
  description: Update only non-null profile fields provided by caller.
  sql: |
    UPDATE users
    SET display_name = COALESCE(:display_name, display_name),
        bio = COALESCE(:bio, bio)
    WHERE tenant_id = :tenant_id AND id = :id
```

When a column itself can be explicitly set to `NULL`, pair an explicit boolean flag (`:set_nickname`) with the value (`:nickname`) via `CASE`:

```yaml
patch_nickname:
  operation: update
  description: Update or clear a nullable nickname without touching omitted fields.
  sql: |
    UPDATE users
    SET nickname = CASE WHEN :set_nickname THEN :nickname ELSE nickname END
    WHERE tenant_id = :tenant_id AND id = :id
```

## Optional Typed DTOs & Stubs

- Keep plain `dict` rows by default (`db.run(...)`).
- When structured objects help, subclass `QuerySpec[R]` with `@dataclass(frozen=True)` and map rows in `transform()` to a `@dataclass` or Pydantic `BaseModel`.
- For typed string calls, run `folio stub -d queries -o app/query_types.py` and `cast(TypedDatabase, db)` so `ty` verifies statement names, parameter names, `:ids[]` list types, and return shapes.
- Pass `on_query=handler` to `Database(...)` for slow-query logs or metrics via `QueryEvent` (observer exceptions are isolated and never roll back writes).
