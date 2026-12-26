# Future Features & Roadmap

Folio aims to stay small, synchronous, SQL-first, and easy to plug into existing Python applications. This document tracks planned additions for future versions alongside explicit non-goals.

## Planned for Future Versions

### 1. Connection Pools & Framework Proxies
- First-class support for common synchronous connection pools and framework-managed connections without manual unwrapping:
  - `psycopg_pool.ConnectionPool`
  - `DBUtils` (`PooledDB` / `SteadyDBConnection`)
  - SQLAlchemy `engine.raw_connection()` proxy wrappers
  - Django (`django.db.connection.connection`) and Flask request-scoped patterns
- Lightweight helper or factory ergonomics for per-request `Database` wiring with a shared cached `Catalog`.

### 2. Live Schema Verification (`folio verify`)
- Offline `folio validate` checks YAML structure, placeholders, write guards, and dialect rules without a database.
- Future `folio verify` will optionally check queries against a real schema:
  - `--schema schema.sql` for in-memory SQLite `EXPLAIN QUERY PLAN` checks.
  - `--dsn` for rolled-back `EXPLAIN` / `PREPARE` checks against a PostgreSQL or MySQL dev/test database.
- Catches misspelled columns, invalid joins, and schema drift in CI and agent loops before runtime.

### 3. Call-Site Drift & Dead-Query Checks
- Static catalog audit command (e.g. `folio audit`) to scan Python source files and report:
  - Unknown or renamed statement names in `db.run()` / `db.execute()` / `QuerySpec.statement`
  - Unused statements in the catalog that have no callers

### 4. Additional Synchronous Drivers (As Needed)
- `psycopg2` adapter for legacy synchronous PostgreSQL applications that have not migrated to `psycopg` 3 yet.

### 5. Observability Enhancements
- Optional around/context-manager hook for live tracing spans (OpenTelemetry / Sentry / Datadog) if needed alongside the existing `on_query` post-execution callback.

## Explicit Non-Goals

These are deliberately out of scope to keep Folio sharp and predictable:

- **No `async` / `await`.** Folio is synchronous only.
- **No Jinja or dynamic SQL templating.** Dynamic queries stay bounded to `{{filters}}`, `{{order}}`, `{{page}}`, and `{{use:predicate(alias)}}`.
- **No ORM or table models.** Results stay plain `dict` rows by default; optional DTO mapping (`@dataclass`, Pydantic) belongs in application `QuerySpec.transform()` code.
- **No migration runner.** Schema migrations belong to dedicated tools (Alembic, Atlas, Sqitch, or raw SQL scripts).
- **No bound-value leaks.** Error messages, `repr(Query)`, CLI parse errors, and `QueryEvent` telemetry never expose bound parameter values or raw driver error text.
