#!/usr/bin/env python3
"""Differential SQL test: run identical schema/data/queries against Sqlite++
and SQLite3 and compare result rows.

Usage: python3 tools/differential_test.py [--seed N] [--sqlpp /tmp/sqlpp]
"""
import argparse
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile


def render(v):
    if v is None:
        return "NULL"
    return str(v)


def sqlpp_query(sqlpp, db_path, query):
    proc = subprocess.run([sqlpp, db_path, query], text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"sqlpp failed for [{query}]: {proc.stderr.strip()}")
    lines = [line for line in proc.stdout.splitlines() if line != ""]
    if not lines:
        return []
    # first line is TSV header
    rows = []
    for line in lines[1:]:
        rows.append(tuple(line.split("\t")))
    return rows


def sqlite_query(conn, query):
    cur = conn.execute(query)
    rows = cur.fetchall()
    return [tuple(render(v) for v in row) for row in rows]


def build_expr(rng, max_depth=2):
    if max_depth <= 0 or rng.random() < 0.25:
        kind = rng.randrange(11)
        if kind == 0:
            op = rng.choice(["=", "!=", "<", "<=", ">", ">="])
            return f"id {op} {rng.randint(1, 60)}"
        if kind == 1:
            op = rng.choice(["=", "!=", "<", "<=", ">", ">="])
            return f"grp {op} {rng.randint(0, 4)}"
        if kind == 2:
            op = rng.choice(["=", "!=", "<", "<=", ">", ">="])
            return f"val {op} {rng.randint(0, 100)}"
        if kind == 3:
            return rng.choice(["val IS NULL", "val IS NOT NULL", "name IS NULL", "name IS NOT NULL"])
        if kind == 4:
            vals = ", ".join(str(rng.randint(0, 4)) for _ in range(rng.randint(1, 3)))
            return f"grp {'NOT ' if rng.random() < 0.3 else ''}IN ({vals})"
        if kind == 5:
            lo, hi = rng.randint(0, 50), rng.randint(51, 100)
            return f"val {'NOT ' if rng.random() < 0.3 else ''}BETWEEN {lo} AND {hi}"
        if kind == 6:
            pat = rng.choice(["a%", "%b%", "_x%", "item_%", "%9"])
            return f"name {'NOT ' if rng.random() < 0.3 else ''}LIKE '{pat}'"
        if kind == 7:
            pat = rng.choice(["a%", "%b%", "%e%", "%t%"])
            return f"lower(name) {'NOT ' if rng.random() < 0.3 else ''}LIKE '{pat}'"
        if kind == 8:
            op = rng.choice([">=", "<=", ">", "<"])
            return f"(val * 2 + grp) {op} {rng.randint(0, 150)}"
        if kind == 9:
            return f"(id + grp * 3) % 7 = {rng.randint(0, 6)}"
        if kind == 10:
            op = rng.choice(["=", "!=", "<", "<=", ">", ">="])
            return f"CASE grp WHEN 0 THEN val WHEN 1 THEN id ELSE 0 END {op} {rng.randint(0, 60)}"
        # fallback column-column comparison
        op = rng.choice(["<", "<=", ">", ">=", "=", "!="])
        return f"grp {op} id"
    left = build_expr(rng, max_depth - 1)
    right = build_expr(rng, max_depth - 1)
    r = rng.random()
    if r < 0.4:
        return f"({left}) AND ({right})"
    if r < 0.75:
        return f"({left}) OR ({right})"
    return f"NOT ({left})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--sqlpp", default="/tmp/sqlpp")
    args = ap.parse_args()
    rng = random.Random(args.seed)
    tmpdir = tempfile.mkdtemp(prefix="sqlpp-diff-")
    try:
        sp_db = os.path.join(tmpdir, "sqlpp.db")
        sq_db = os.path.join(tmpdir, "sqlite.db")
        rows = []
        names = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "Iota", "Kappa"]
        for i in range(1, 61):
            grp = rng.randint(0, 4)
            name = f"{names[rng.randrange(len(names))]}_{i % 7}"
            val = None if i % 11 == 0 else rng.randint(0, 100)
            rows.append((i, grp, name, val))
        setup = "CREATE TABLE t (id INTEGER PRIMARY KEY, grp INTEGER, name TEXT, val INTEGER);\n"
        inserts = []
        for r in rows:
            n = "NULL" if r[3] is None else str(r[3])
            ins = f"INSERT INTO t VALUES ({r[0]}, {r[1]}, '{r[2]}', {n})"
            inserts.append(ins)
        setup += ";\n".join(inserts) + ";\n"
        setup += "CREATE TABLE u (id INTEGER PRIMARY KEY, v TEXT UNIQUE, n INTEGER DEFAULT 5);\n"
        setup += "INSERT INTO u (id, v) VALUES (1, 'a'), (2, 'b');\n"
        setup += "CREATE VIEW tv AS SELECT id, val FROM t WHERE val IS NOT NULL;\n"
        setup += "CREATE TABLE items (id INTEGER PRIMARY KEY, a INTEGER NOT NULL, b INTEGER NOT NULL, c TEXT NOT NULL);\n"
        item_ins = []
        for i in range(1, 41):
            item_ins.append(f"INSERT INTO items VALUES ({i}, {(i - 1) % 4 + 1}, {i * 7}, 'k{i % 5}')")
        setup += ";\n".join(item_ins) + ";\n"
        setup += "CREATE INDEX ix_items_ab ON items (a, b);\n"
        setup += "CREATE TABLE np (a INTEGER, b TEXT);\n"
        setup += "INSERT INTO np VALUES (10, 'p'), (20, 'q'), (30, 'r');\n"
        setup += "CREATE TABLE ad (id INTEGER PRIMARY KEY, a INTEGER, b TEXT);\n"
        setup += "INSERT INTO ad VALUES (1, 7, 'beta'), (2, 8, 'gamma');\n"

        p = subprocess.run([args.sqlpp, sp_db, setup], text=True, capture_output=True)
        if p.returncode != 0:
            sys.stderr.write(f"sqlpp setup failed: {p.stderr}\n")
            return 1
        conn = sqlite3.connect(sq_db)
        conn.executescript(setup)

        queries = [
            "SELECT id, name, val FROM t ORDER BY id LIMIT 10 OFFSET 5",
            "SELECT id, val FROM t WHERE val IS NULL ORDER BY id",
            "SELECT grp, COUNT(*) AS n, SUM(val) AS total, MIN(val) AS mn, MAX(val) AS mx FROM t GROUP BY grp HAVING COUNT(*) >= 5 ORDER BY grp",
            "SELECT name, val FROM t WHERE name LIKE 'alpha%' ORDER BY id",
            "SELECT id FROM t WHERE id IN (SELECT id FROM t WHERE val >= 90) ORDER BY id",
            "SELECT a.id, b.id FROM t AS a LEFT JOIN t AS b ON a.val = b.val AND a.id < b.id WHERE a.id <= 8 ORDER BY a.id, b.id",
            "SELECT d.grp, d.n FROM (SELECT grp, COUNT(*) AS n FROM t GROUP BY grp) AS d WHERE d.n > 3 ORDER BY d.grp",
            "SELECT id FROM t WHERE (val * 2 + 1) > 120 AND lower(name) LIKE 'a%' ORDER BY id",
            "SELECT id, CASE grp WHEN 0 THEN 'zero' WHEN 1 THEN 'one' ELSE 'other' END AS label FROM t ORDER BY id LIMIT 12",
            "SELECT id FROM t WHERE (val + 0) BETWEEN 20 AND 60 OR id * 2 = 10 ORDER BY id",
            "SELECT grp, COUNT(*) + 1 AS n, SUM(val) + 10 AS s FROM t GROUP BY grp HAVING SUM(val) + 10 > 500 ORDER BY SUM(val) + 10 DESC, grp",
            "SELECT lower(name) AS lname, COUNT(*) AS n FROM t GROUP BY lower(name) ORDER BY lname LIMIT 10",
            "SELECT id FROM t ORDER BY CASE WHEN val IS NULL THEN -1 ELSE val * -1 END DESC, id LIMIT 15",
            "SELECT id FROM t WHERE CASE grp WHEN 0 THEN 1 WHEN 2 THEN 1 ELSE 0 END = 1 AND id <= 20 ORDER BY id",
            "WITH c AS (SELECT grp, COUNT(*) AS n FROM t GROUP BY grp) SELECT grp, n FROM c WHERE n >= 5 ORDER BY grp",
            "SELECT id FROM t WHERE id <= 10 UNION SELECT id FROM t WHERE val >= 90 ORDER BY id",
            "SELECT id FROM t WHERE id <= 15 EXCEPT SELECT id FROM t WHERE grp = 0 ORDER BY id",
            "SELECT id FROM t WHERE grp = 1 INTERSECT SELECT id FROM t WHERE val > 50 ORDER BY id",
            "SELECT id FROM tv WHERE id <= 5 ORDER BY id",
            "SELECT a.id, (SELECT COUNT(*) FROM t b WHERE b.grp = a.grp AND b.id <= a.id) AS cnt FROM t a WHERE a.id <= 8 ORDER BY a.id",
            "INSERT INTO u (id, v) VALUES (3, 'c') ON CONFLICT(v) DO UPDATE SET n = excluded.n + 10",
            "INSERT INTO u (id, v, n) VALUES (4, 'c', 20) ON CONFLICT(v) DO UPDATE SET n = excluded.n",
            "INSERT INTO u (id, v, n) VALUES (2, 'b', 99) ON CONFLICT DO NOTHING",
            "SELECT id, v, n FROM u ORDER BY id",
            "SELECT id, b FROM items WHERE a = 2 ORDER BY b DESC LIMIT 5",
            "SELECT id, b FROM items WHERE a = 2 ORDER BY b DESC LIMIT 5 OFFSET 2",
            "SELECT id FROM items WHERE a >= 1 AND a <= 3 ORDER BY id",
            "SELECT id FROM items WHERE a = 2 AND b >= 30 AND b <= 70 ORDER BY id",
            "SELECT id, a, b FROM items ORDER BY a DESC, b DESC LIMIT 8",
            "SELECT id, b FROM items WHERE a >= 2 AND a < 4 ORDER BY b LIMIT 4",
            "SELECT id FROM items WHERE a = 1 AND b BETWEEN 10 AND 80 ORDER BY id DESC",
            "UPDATE items SET a = 3, b = 999 WHERE id = 1",
            "SELECT id, a, b FROM items WHERE a = 3 ORDER BY b DESC, id",
            "DELETE FROM items WHERE a = 4 AND b > 200",
            "SELECT id, a, b FROM items ORDER BY a, b, id",
            "SELECT rowid, id FROM t WHERE id <= 5 ORDER BY rowid",
            "SELECT oid, _rowid_, name FROM t WHERE rowid = 7",
            "SELECT rowid FROM t ORDER BY rowid DESC LIMIT 5",
            "SELECT id, rowid + val FROM t WHERE rowid BETWEEN 2 AND 6 ORDER BY rowid",
            "SELECT rowid, a, b FROM np WHERE rowid >= 2 ORDER BY _rowid_ DESC",
            "SELECT grp, SUM(val + 1), COUNT(CASE WHEN val > 50 THEN 1 END) FROM t GROUP BY grp ORDER BY grp",
            "INSERT OR IGNORE INTO u (id, v) VALUES (1, 'dup-a'), (7, 'g')",
            "INSERT OR REPLACE INTO u (id, v) VALUES (8, 'a'), (9, 'h')",
            "INSERT INTO u (id, v) SELECT id + 100, 'sel' || id FROM t WHERE id IN (1, 2) RETURNING id, v",
            "SELECT id, v FROM u ORDER BY id",
            "UPDATE items SET b = b + 1 WHERE id = 2 RETURNING id, b",
            "ALTER TABLE ad DROP COLUMN b",
            "SELECT * FROM ad ORDER BY id",
            # Extended conformance coverage (Pass 19): functions, joins,
            # CTE/compound/aggregate variants, rowid/ORDER BY ordinals and DDL.
            "SELECT id, COALESCE(val, -1), NULLIF(grp, 2) FROM t WHERE id <= 12 ORDER BY id",
            "SELECT id, length(name), upper(name), substr(name, 1, 3), trim(name) FROM t WHERE id <= 8 ORDER BY id",
            "SELECT id, abs(val - 50), round(val / 3.0, 2) FROM t WHERE id <= 8 ORDER BY id",
            "SELECT id, CAST(val AS TEXT) FROM t WHERE id <= 6 ORDER BY id",
            "SELECT a.id, b.id FROM t AS a CROSS JOIN t AS b WHERE a.id <= 3 AND b.id <= 3 ORDER BY a.id, b.id",
            "SELECT a.id, b.id FROM t AS a RIGHT JOIN t AS b ON a.id = b.id WHERE b.id <= 5 ORDER BY b.id",
            "SELECT a.id, b.id FROM t AS a FULL JOIN t AS b ON a.id = b.id WHERE a.id IS NULL OR b.id IS NULL ORDER BY a.id, b.id",
            "SELECT id, name FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.id = t.id) ORDER BY id",
            "SELECT id FROM t WHERE val IN (SELECT n FROM u) ORDER BY id",
            "WITH c1 AS (SELECT grp, COUNT(*) AS n FROM t GROUP BY grp), c2 AS (SELECT grp, SUM(val) AS s FROM t GROUP BY grp) SELECT c1.grp, c1.n, c2.s FROM c1 JOIN c2 ON c1.grp = c2.grp ORDER BY c1.grp",
            "WITH c(x, y) AS (SELECT id, name FROM t WHERE id <= 4) SELECT x, y FROM c ORDER BY x",
            "SELECT grp, COUNT(DISTINCT val), SUM(DISTINCT grp) FROM t GROUP BY grp ORDER BY grp",
            "SELECT id, val FROM t ORDER BY 2 DESC, 1 LIMIT 10",
            "SELECT grp, COUNT(*) AS n FROM t GROUP BY grp ORDER BY 2 DESC, 1",
            "SELECT grp, SUM(val) AS s FROM t GROUP BY grp HAVING COUNT(*) >= 2 ORDER BY 2 ASC, 1 DESC",
            "SELECT id FROM t WHERE id <= 5 UNION ALL SELECT id FROM t WHERE id BETWEEN 4 AND 8 ORDER BY id",
            "SELECT id, val FROM t WHERE val IS NOT NULL ORDER BY CASE WHEN val >= 50 THEN 0 ELSE 1 END, val DESC, id LIMIT 12",
            "SELECT a.id, b.id FROM t AS a INNER JOIN t AS b USING (grp) WHERE a.id <= 4 AND b.id <= 6 ORDER BY a.id, b.id",
            "SELECT id, a, b FROM items WHERE NOT (a = 1 AND b < 50) ORDER BY id LIMIT 10",
            "CREATE TABLE dml_fuzz (id INTEGER PRIMARY KEY, a INTEGER, b TEXT)",
            "INSERT INTO dml_fuzz VALUES (1, 7, 'beta'), (2, 8, 'gamma'), (3, 9, NULL)",
            "UPDATE dml_fuzz SET b = COALESCE(b, 'null') || '-x' WHERE id = 3",
            "DELETE FROM dml_fuzz WHERE id = 2 RETURNING id, a, b",
            "CREATE TABLE ddl_fuzz (id INTEGER PRIMARY KEY, x INTEGER CHECK (x >= 0), y TEXT DEFAULT 'd')",
            "INSERT INTO ddl_fuzz (id, x) VALUES (1, 5), (2, 10)",
            "CREATE INDEX ix_ddl_fuzz_x ON ddl_fuzz(x)",
            "SELECT id, x, y FROM ddl_fuzz WHERE x >= 5 ORDER BY x DESC",
            "ALTER TABLE ddl_fuzz ADD COLUMN z INTEGER",
            "SELECT id, x, y, z FROM ddl_fuzz ORDER BY id",
            "DROP INDEX ix_ddl_fuzz_x",
            "DROP TABLE ddl_fuzz",
        ]
        for _ in range(40):
            queries.append(f"SELECT id, grp, name, val FROM t WHERE {build_expr(rng, 2)} ORDER BY id")

        # Random UPDATE/DELETE sequence; compare final table.
        for k in range(6):
            if k % 3 == 2:
                stmt = f"DELETE FROM t WHERE {build_expr(rng, 1)}"
            else:
                stmt = f"UPDATE t SET val = {rng.randint(0, 100)} WHERE {build_expr(rng, 1)}"
            queries.append(stmt)
        queries.append("SELECT id, grp, name, val FROM t ORDER BY id")

        passed = 0
        mismatches = 0
        for q in queries:
            sq_rows = sqlite_query(conn, q)
            try:
                sp_rows = sqlpp_query(args.sqlpp, sp_db, q)
            except RuntimeError as exc:
                print(f"MISMATCH for {q}\n  sqlpp error={exc}\n  sqlite={sq_rows}")
                mismatches += 1
                continue
            if sp_rows != sq_rows:
                print(f"MISMATCH for {q}\n  sqlpp ={sp_rows}\n  sqlite={sq_rows}")
                mismatches += 1
                continue
            passed += 1
        conn.close()
        if mismatches:
            print(f"differential FAIL: seed={args.seed}, {mismatches} mismatches, {passed} matched")
            return 1
        print(f"differential ok: seed={args.seed}, {passed} statements matched")
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
