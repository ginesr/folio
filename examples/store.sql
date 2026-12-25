CREATE TABLE customers (id INTEGER PRIMARY KEY, tenant_id, name, deleted_at);
INSERT INTO customers VALUES
  (1, 7, 'Ada', NULL), (2, 7, 'Grace', NULL), (3, 8, 'Lin', NULL);

CREATE TABLE orders (
  id INTEGER PRIMARY KEY, tenant_id, customer_id, total_cents, created_at, deleted_at
);
INSERT INTO orders VALUES
  (1, 7, 1, 2500, '2026-01-01', NULL),
  (2, 7, 1, 3200, '2026-01-02', NULL),
  (3, 7, 2,  900, '2026-01-03', NULL),
  (4, 8, 3, 5000, '2026-01-04', NULL),
  (5, 7, 1, 4100, '2026-01-05', '2026-01-06');
