# AGENTS.md

Guidance for coding agents working on Folio itself or on applications that use a Folio SQL catalog.

## What Folio Is

Folio keeps raw SQL in a single directory of UTF-8 YAML files and calls statements by dotted name from synchronous Python (`sqlite3`, `psycopg` 3, `PyMySQL`, `mysqlclient`/`MySQLdb`, `mysql-connector-python`). It exists to avoid both scattered inline SQL and Python ORMs while keeping full access to native SQL features.

## Non-Negotiable Design Rules

- **Synchronous only — no `async`/`await`.** Do not add async adapters, `AsyncDatabase`, or event-loop dependencies.
- **No Jinja or string interpolation in SQL.** Dynamic behavior uses only Folio's bounded slots (`{{filters}}`, `{{order}}`, `{{page}}`), shared predicates (`{{use:name(alias)}}`), and typed parameter binding.
- **No ORM, table models, or migration runner.** Folio executes SQL and returns plain `dict` rows by default. Structured DTOs (`dataclass`, Pydantic) belong in optional application `QuerySpec.transform()` layers (see `examples/dtos.py`).
- **Never leak bound data or raw driver messages.** Keep bound values out of `ExecutionError`, `BindError`, and `repr(Query)`. Use `ExecutionError.code`, `ExecutionError.statement`, `ExecutionError.driver_error`, and `ExecutionError.operational` for structured error handling.
- **Fail closed at load/bind time.** Reject duplicate YAML keys, symlinks, unknown fields, missing/extra parameters, unguarded `UPDATE`/`DELETE` without outer `WHERE` (unless `allow_all: true`), and dialect-unsupported features offline.
- **Minimal dependencies.** Core runtime depends only on Python 3.12+ and `PyYAML`.

## Repository Map

- `src/folio/compiler.py` — Dialect lexers (`sqlite`, `postgres`, `mysql`), `Array`, `Bind`, `Fragment`, `Query`, `Slot`, predicate expansion.
- `src/folio/statement.py` — Statement validation, `Filter`, `StatementInfo`, `Statement.bind()`, `Statement.describe()`, dialect checks.
- `src/folio/catalog.py` — Lazy per-file YAML loading, duplicate-key rejection, `Catalog.check()`, `Catalog.validate()`, `Catalog.describe()`, `Catalog.stub()`.
- `src/folio/pagination.py` — `Page` (with `max_size`), `Sort` (including `NULLS FIRST`/`NULLS LAST`), `parse_sort_term`.
- `src/folio/spec.py` — Generic `QuerySpec[R]`, `UNSET`, scope enforcement.
- `src/folio/database.py` — Synchronous `Database`, `QueryEvent`, `on_query` observer hook, generic `Result[T]`, `Row`, `WriteResult`, streaming `cursor()`, transactions/savepoints.
- `src/folio/adapters.py` — Sync driver adapters for `sqlite3`, `psycopg` 3, `PyMySQL`, `mysqlclient` (`MySQLdb`), and `mysql-connector-python`.
- `skills/folio/SKILL.md` — Reusable Agent Skill for consuming applications.
- `FEATURES.md` — Roadmap and explicit non-goals.
- `src/folio/stub.py` — PEP 484 `TypedCatalog` / `TypedDatabase` protocol generator.
- `src/folio/__main__.py` — CLI (`validate`, `inspect`, `compile`, `stub`).
- `src/folio/errors.py` — `FolioError`, `CatalogError`, `BindError`, `ExecutionError` (`.statement`, `.code`), `ResultError`.

## Agent Workflow for Applications Using Folio

Always inspect and validate catalogs through the CLI instead of guessing statement names or parameters:

```sh
# 1. Discover every statement, its params, filters, sort keys, and pagination rules
uv run folio inspect -d queries --json

# 2. Inspect one statement in detail
uv run folio inspect store.orders.search -d queries --json

# 3. Validate the entire catalog (reports all errors at once)
uv run folio validate queries --dialect postgres --json

# 4. Dry-run compile a statement offline to verify SQL & bind order
uv run folio compile store.orders.search -d queries --dialect postgres \
  -p tenant_id=7 -p minimum=1000 --sort "total DESC" --page 1:25 --with-total --json

# 5. Regenerate typed Python protocols after editing YAML
uv run folio stub -d queries --dialect postgres -o app/query_types.py
```

## Catalog YAML Rules Cheat Sheet

- **Paths & names**: lowercase `snake_case` starting with a letter (`[a-z][a-z0-9_]*`), `.yml` extension only, no symlinks. `queries/store/orders.yml` key `search` -> `store.orders.search`.
- **Allowed keys**:
  - Reads (`operation: select`, default): `sql`, `with`, `result` (`rows` | `row` | `value`), `description`, `count`, `filters`, `sort`, `default_sort`, `max_page_size`.
  - Writes (`operation: insert | update | delete | merge`): `sql`, `with`, `result` (only with outer `RETURNING`), `description`, plus `allow_all` (`bool`, only for `update` | `delete`).
- **SQL structure**:
  - Put `WITH ...` in the separate `with:` field; start `sql:` with `SELECT`, `INSERT`, `UPDATE`, `DELETE`, or `MERGE`. Data-modifying CTEs inside `with:` (`INSERT`/`UPDATE`/`DELETE`) are supported on `postgres` write statements only (rejected on `select`, `sqlite`, and `mysql`).
  - Omit the trailing semicolon.
  - `SELECT ... FOR UPDATE` / `FOR SHARE` row locking is allowed on `postgres` and `mysql` (`FOR NO KEY UPDATE` / `FOR KEY SHARE` on `postgres` only; rejected on `sqlite`).
  - `MERGE` is supported on `postgres` only.
  - `RETURNING` is supported on `sqlite` and `postgres` (rejected on `mysql`).
  - Dialect checks are enforced consistently in `validate()`, `check()`, `compile()`, and execution.
- **Parameters**:
  - `:name` binds a scalar value (`None` -> SQL NULL). Raw `list`/`tuple`/`set`/`dict` are rejected.
  - `:ids[]` expands a nonempty `list` or `tuple` of scalars into `?, ?, ?` / `%s, %s, %s` (write parentheses yourself: `IN (:ids[])`).
  - `Array([...])` (from `folio`) binds a native PostgreSQL array (`WHERE id = ANY(:ids)` or `TEXT[]` inserts); allows empty arrays and is rejected on `sqlite`/`mysql`.
- **Predicates (`_predicates.yml`, root and directory-scoped)**:
  - Queries inherit `_predicates.yml` from the catalog root down through each ancestor directory (e.g. `queries/_predicates.yml` + `queries/store/_predicates.yml` for `queries/store/orders.yml`).
  - Sibling directories are isolated; a subdirectory cannot shadow a predicate defined in an ancestor `_predicates.yml`.
  - Each predicate must reference `{alias}`, cannot nest another predicate, and cannot contain outer clauses (`WHERE`, `ORDER`, etc.).
  - Expanded in parentheses via `{{use:name(alias)}}`.
- **Listings**:
  - Put `{{filters}}`, `{{order}}`, and `{{page}}` on their own lines. `{{order}}` and `{{page}}` must come last.
  - Filter blocks must start with `AND`, parenthesize any `OR`/`XOR`, and use parameter names distinct from fixed SQL and other filters.
  - `sort` expressions must be static (no binds/comments/`ASC`/`DESC`). `default_sort` accepts `key ASC|DESC [NULLS FIRST|LAST]` (`NULLS FIRST/LAST` is rejected on `mysql`).
  - `{{page}}` requires ordering (`ORDER BY` or `{{order}}`). Default max page size is `100`; raise per statement with `max_page_size:` and pass matching `Page(..., max_size=...)`.

## DTO Pattern (Optional, Not Forced)

Keep SQL results as plain `dict` rows by default. When an endpoint or service benefits from structured objects, parameterize `QuerySpec[R]` and convert rows in `transform()` using stdlib `@dataclass` or Pydantic `BaseModel` (see `examples/dtos.py`).

## Verification Commands

```sh
uv run python -m unittest discover -s tests   # includes ty + ruff checks
uv run ty check
uv run ruff check src tests examples
uv run ruff format --check src tests examples
uv run folio validate examples/queries --list
uv run examples/quickstart.py
uv run examples/latest.py
uv run examples/report.py
uv run examples/writes.py
uv run examples/dtos.py
```
