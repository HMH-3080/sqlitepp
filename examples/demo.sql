CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT NOT NULL, tier TEXT);
INSERT INTO accounts VALUES
  (1, 'alice@example.com', 'Alice', 'basic'),
  (2, 'bob@example.com', 'Bob', 'basic'),
  (3, 'cara@example.com', 'Cara', 'gold'),
  (4, 'dan@example.com', 'Dan', 'basic');

CREATE TABLE orders (
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL,
  item TEXT NOT NULL,
  amount INTEGER,
  tag TEXT
);
INSERT INTO orders VALUES
  (1, 1, 'book', 20, 'office'),
  (2, 1, 'pen', 5, 'office'),
  (3, 2, 'desk', 80, 'home'),
  (4, 2, 'lamp', 15, 'home'),
  (5, 3, 'cable', 8, 'office'),
  (6, 4, 'mug', 12, 'home');

CREATE INDEX idx_orders_tag ON orders (tag);
CREATE INDEX idx_orders_amount_account ON orders (amount, account_id);
CREATE UNIQUE INDEX uq_orders_item_account ON orders (item, account_id);

BEGIN TRANSACTION;
UPDATE accounts SET id = 20 WHERE id = 2;
UPDATE orders SET account_id = 20 WHERE account_id = 2;
INSERT INTO orders VALUES (11, 20, 'notebook', 12, 'office');
COMMIT;

SELECT a.name, COUNT(o.id) AS orders, SUM(o.amount) AS total
FROM accounts AS a LEFT JOIN orders AS o ON a.id = o.account_id
GROUP BY a.name
ORDER BY total DESC, a.name ASC;

SELECT id, item FROM orders WHERE tag >= 'office' AND tag < 'z' ORDER BY id;

SELECT id, item FROM orders WHERE amount = 12 AND account_id = 20;

SELECT a.name, d.spent
FROM accounts AS a
JOIN (SELECT account_id, SUM(amount) AS spent FROM orders GROUP BY account_id) AS d
  ON a.id = d.account_id
ORDER BY d.spent DESC LIMIT 3;

SELECT name FROM accounts
WHERE id IN (SELECT account_id FROM orders WHERE amount >= 20)
ORDER BY id;

UPDATE accounts SET tier = 'gold' WHERE id = 1;
DELETE FROM orders WHERE amount < 10;
VACUUM;
SELECT id, name, tier FROM accounts ORDER BY id;
