CREATE TABLE accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  tier TEXT NOT NULL DEFAULT 'basic' CHECK (tier IN ('basic', 'gold')),
  balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0)
);
CREATE TABLE products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sku TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  price INTEGER NOT NULL CHECK (price > 0),
  stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0)
);
CREATE TABLE orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'paid', 'shipped')),
  total INTEGER NOT NULL DEFAULT 0 CHECK (total >= 0)
);
CREATE TABLE order_items (
  order_id INTEGER NOT NULL REFERENCES orders(id),
  product_id INTEGER NOT NULL REFERENCES products(id),
  qty INTEGER NOT NULL CHECK (qty > 0),
  unit_price INTEGER NOT NULL CHECK (unit_price > 0)
);
CREATE INDEX idx_orders_account ON orders (account_id);
CREATE INDEX idx_items_order ON order_items (order_id);
CREATE INDEX idx_items_product ON order_items (product_id);
CREATE TABLE featured (product_id INTEGER PRIMARY KEY, note TEXT NOT NULL);

INSERT INTO accounts (id, email, name, tier, balance) VALUES
  (1, 'alice@example.com', 'Alice', 'basic', 100000),
  (2, 'bob@example.com', 'Bob', 'basic', 100000),
  (3, 'cara@example.com', 'Cara', 'gold', 150000),
  (4, 'dan@example.com', 'Dan', 'basic', 100000),
  (5, 'grace@example.com', 'Grace', 'basic', 100000);
INSERT INTO products (id, sku, name, price, stock) VALUES
  (1, 'SKU-BOOK', 'Notebook', 20, 120),
  (2, 'SKU-PEN', 'Pen', 5, 300),
  (3, 'SKU-DESK', 'Desk', 120, 20),
  (4, 'SKU-LAMP', 'Lamp', 45, 35),
  (5, 'SKU-MUG', 'Mug', 12, 80);
INSERT INTO featured VALUES (1, 'editor pick'), (4, 'staff pick'), (99, 'discontinued');
INSERT INTO orders (id, account_id, created_at, status, total) VALUES
  (1, 1, '2026-01-01', 'paid', 45),
  (2, 1, '2026-01-02', 'paid', 50),
  (3, 2, '2026-01-02', 'paid', 120),
  (4, 2, '2026-01-03', 'new', 12),
  (5, 3, '2026-01-03', 'shipped', 65);
INSERT INTO order_items (order_id, product_id, qty, unit_price) VALUES
  (1, 4, 1, 45),
  (2, 1, 2, 20),
  (2, 2, 2, 5),
  (3, 3, 1, 120),
  (4, 5, 1, 12),
  (5, 1, 1, 20),
  (5, 4, 1, 45);

CREATE VIEW order_summary AS
SELECT o.id AS order_id, a.name AS customer, o.status, o.total,
       COUNT(oi.product_id) AS lines,
       SUM(oi.qty) AS units
FROM orders o
JOIN accounts a ON a.id = o.account_id
JOIN order_items oi ON oi.order_id = o.id
GROUP BY o.id, a.name, o.status, o.total;

INSERT INTO accounts (id, email, name, tier, balance)
VALUES (4, 'dan@example.com', 'Dan', 'gold', 250000)
ON CONFLICT(id) DO UPDATE SET tier = excluded.tier, balance = balance + 5000;
INSERT INTO products (id, sku, name, price, stock)
VALUES (6, 'SKU-CABLE', 'Cable', 8, 500)
ON CONFLICT(sku) DO UPDATE SET stock = stock + excluded.stock;

BEGIN;
UPDATE accounts SET balance = balance - 20 WHERE id = 1;
UPDATE products SET stock = stock - 1 WHERE id = 1;
INSERT INTO orders (id, account_id, created_at, status, total) VALUES (6, 1, '2026-01-03', 'paid', 20);
INSERT INTO order_items (order_id, product_id, qty, unit_price) VALUES (6, 1, 1, 20);
COMMIT;

SELECT a.id, a.name, a.tier,
       CASE a.tier WHEN 'gold' THEN 'vip' ELSE 'standard' END AS segment,
       a.balance,
       (SELECT COALESCE(SUM(o.total), 0) FROM orders o WHERE o.account_id = a.id) AS lifetime
FROM accounts a
ORDER BY lifetime DESC, a.id;

SELECT order_id, customer, status, total, lines, units
FROM order_summary
ORDER BY order_id;

WITH per_account AS (
  SELECT account_id, COUNT(*) AS orders, COALESCE(SUM(total), 0) AS spent
  FROM orders
  GROUP BY account_id
)
SELECT a.name, p.orders, p.spent + 10 AS boosted_spent
FROM accounts a JOIN per_account p ON p.account_id = a.id
ORDER BY p.spent DESC, a.name;

SELECT COALESCE(p.sku, 'missing') AS sku, p.name, f.note
FROM products p FULL JOIN featured f ON p.id = f.product_id
ORDER BY sku;

SELECT p.sku, p.name, p.price * 2 AS double_price, p.stock
FROM products p
WHERE lower(p.name) LIKE '%e%' AND p.price BETWEEN 5 AND 120
ORDER BY p.stock DESC, p.sku
LIMIT 5;

SELECT a.name, COUNT(o.id) AS orders, SUM(o.total) + 1 AS total_plus_one
FROM accounts a LEFT JOIN orders o ON a.id = o.account_id
GROUP BY a.name
HAVING COUNT(o.id) > 0
ORDER BY SUM(o.total) DESC, a.name;

SELECT sku FROM products WHERE price >= 45
EXCEPT
SELECT p.sku FROM products p JOIN order_items oi ON oi.product_id = p.id WHERE oi.qty > 1
ORDER BY 1;

UPDATE products SET stock = stock + 10 WHERE sku = 'SKU-BOOK';
VACUUM;
SELECT COUNT(*) AS summary_rows FROM order_summary;
