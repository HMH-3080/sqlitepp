#!/usr/bin/env python3
"""Realistic mixed OLTP + analytics workload benchmark: Sqlite++ vs SQLite3.

Schema: accounts (CHECK balance >= 0, UNIQUE name), products (UNIQUE sku,
CHECK price>0, CHECK stock>=0), orders (PK id, index on account_id, product_id).
Each worker process runs a deterministic mix of point lookups, joins, correlated
aggregates and explicit order transactions (read account/product, update both,
insert order, commit) with conflict/retry handling. Parent verifies balance and
stock invariants and reports throughput + p95 latency.

Usage:
  PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
    python3 examples/real_workload_bench.py --workers 8 --requests 150 \
      --dir /tmp
"""
import argparse
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))

try:
    import sqlpp
except Exception:
    sqlpp = None

SCHEMA = (
    "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, balance INTEGER NOT NULL CHECK (balance >= 0));"
    "CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, price INTEGER NOT NULL CHECK (price > 0), stock INTEGER NOT NULL CHECK (stock >= 0));"
    "CREATE TABLE orders (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, product_id INTEGER NOT NULL, qty INTEGER NOT NULL CHECK (qty > 0), total INTEGER NOT NULL CHECK (total > 0), created_at INTEGER NOT NULL);"
    "CREATE INDEX idx_orders_account ON orders (account_id, id);"
    "CREATE INDEX idx_orders_product ON orders (product_id);"
)
SEED_ACCOUNTS = 100
SEED_PRODUCTS = 100
SEED_ORDERS = 500


def seed_values(seed):
    rng = random.Random(seed)
    accounts = [(i, f"acct-{i:03d}", 100_000_000) for i in range(1, SEED_ACCOUNTS + 1)]
    products = [(i, f"SKU-{i:04d}", f"Product {i}", rng.randint(100, 2000), 1_000_000) for i in range(1, SEED_PRODUCTS + 1)]
    orders = []
    for oid in range(1, SEED_ORDERS + 1):
        aid = rng.randrange(1, SEED_ACCOUNTS + 1)
        pid = rng.randrange(1, SEED_PRODUCTS + 1)
        qty = rng.randint(1, 3)
        price = products[pid - 1][3]
        orders.append((oid, aid, pid, qty, price * qty, oid))
    return accounts, products, orders


def setup_sqlpp(db_path, seed):
    accounts, products, orders = seed_values(seed)
    conn = sqlpp.connect(db_path, shared=True)
    try:
        conn.executescript(SCHEMA)
        conn.begin()
        conn.executemany("INSERT INTO accounts VALUES (?, ?, ?)", accounts)
        conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", products)
        conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", orders)
        conn.commit()
    finally:
        conn.close()


def setup_sqlite(db_path, seed):
    accounts, products, orders = seed_values(seed)
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("INSERT INTO accounts VALUES (?, ?, ?)", accounts)
        conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", products)
        conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", orders)
        conn.execute("COMMIT")
    finally:
        conn.close()


def worker_main(args):
    rng = random.Random(args.seed * 1009 + args.worker_id)
    if args.engine == "sqlpp":
        conn = sqlpp.connect(args.db, shared=True)
        begin = lambda: conn.begin()
        commit = lambda: conn.commit()
        rollback = lambda: conn.rollback()
        def exec_sql(sql, params=()):
            return conn.execute(sql, params).fetchall()
        retry_codes = (sqlpp.SQLPP_CONFLICT, sqlpp.SQLPP_BUSY, sqlpp.SQLPP_STALE)
        def is_retry(exc):
            return getattr(exc, "code", 0) in retry_codes
    else:
        conn = sqlite3.connect(args.db, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        begin = lambda: conn.execute("BEGIN IMMEDIATE")
        commit = lambda: conn.execute("COMMIT")
        rollback = lambda: conn.execute("ROLLBACK")
        def exec_sql(sql, params=()):
            return conn.execute(sql, params).fetchall()
        def is_retry(exc):
            return isinstance(exc, sqlite3.OperationalError) and ("busy" in str(exc).lower() or "locked" in str(exc).lower())

    reads = 0
    writes = 0
    skipped = 0
    retries = 0
    latencies = []
    failures = 0
    try:
        req = 0
        while req < args.requests:
            req += 1
            op_r = rng.random()
            t0 = time.perf_counter_ns()
            if op_r < 0.55:
                # Read-only analytics / point / join / correlated-subquery mix.
                kind = rng.randrange(4)
                if kind == 0:
                    aid = rng.randrange(1, SEED_ACCOUNTS + 1)
                    exec_sql(
                        "SELECT a.name, a.balance, (SELECT COALESCE(SUM(o.total), 0) FROM orders o WHERE o.account_id = a.id) AS spent FROM accounts a WHERE a.id = ?",
                        (aid,),
                    )
                elif kind == 1:
                    sku = f"SKU-{rng.randrange(1, SEED_PRODUCTS + 1):04d}"
                    exec_sql("SELECT sku, name, price, stock FROM products WHERE sku = ?", (sku,))
                elif kind == 2:
                    aid = rng.randrange(1, SEED_ACCOUNTS + 1)
                    exec_sql(
                        "SELECT o.id, o.qty, o.total, p.name FROM orders o JOIN products p ON p.id = o.product_id WHERE o.account_id = ? ORDER BY o.id DESC LIMIT 5",
                        (aid,),
                    )
                else:
                    exec_sql(
                        "SELECT product_id, SUM(qty) AS units, SUM(total) AS revenue, COUNT(*) AS n FROM orders WHERE created_at >= 0 GROUP BY product_id ORDER BY revenue DESC LIMIT 5"
                    )
                reads += 1
            else:
                # Explicit optimistic order transaction: read, update account+product, insert order.
                aid = rng.randrange(1, SEED_ACCOUNTS + 1)
                pid = rng.randrange(1, SEED_PRODUCTS + 1)
                qty = rng.randint(1, 3)
                order_id = SEED_ORDERS + 1 + args.worker_id * (args.requests + 10) + req
                done = False
                attempts = 0
                while not done and attempts < 200:
                    attempts += 1
                    try:
                        begin()
                        bal_row = exec_sql("SELECT balance FROM accounts WHERE id = ?", (aid,))
                        prod_row = exec_sql("SELECT price, stock FROM products WHERE id = ?", (pid,))
                        if not bal_row or not prod_row:
                            rollback()
                            skipped += 1
                            done = True
                            break
                        price, stock = int(prod_row[0][0]), int(prod_row[0][1])
                        balance = int(bal_row[0][0])
                        total = price * qty
                        if balance < total or stock < qty:
                            rollback()
                            skipped += 1
                            done = True
                            break
                        exec_sql("UPDATE accounts SET balance = balance - ? WHERE id = ?", (total, aid))
                        exec_sql("UPDATE products SET stock = stock - ? WHERE id = ?", (qty, pid))
                        exec_sql(
                            "INSERT INTO orders (id, account_id, product_id, qty, total, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (order_id, aid, pid, qty, total, req),
                        )
                        commit()
                        writes += 1
                        done = True
                    except Exception as exc:  # noqa: BLE001
                        if is_retry(exc):
                            retries += 1
                            try:
                                rollback()
                            except Exception:
                                pass
                            time.sleep(0.0005)
                            continue
                        failures += 1
                        try:
                            rollback()
                        except Exception:
                            pass
                        sys.stderr.write(f"worker {args.worker_id} unexpected error: {exc}\n")
                        break
                if not done:
                    failures += 1
                    sys.stderr.write(f"worker {args.worker_id} exhausted retries for order\n")
            t1 = time.perf_counter_ns()
            latencies.append(t1 - t0)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    result = {
        "worker": args.worker_id,
        "reads": reads,
        "writes": writes,
        "skipped": skipped,
        "retries": retries,
        "failures": failures,
        "latencies_ns": latencies,
        "pid": os.getpid(),
    }
    with open(args.result, "w", encoding="utf-8") as f:
        json.dump(result, f)


def baseline_counts(engine, db_path):
    if engine == "sqlpp":
        conn = sqlpp.connect(db_path, shared=True)
        def q(sql, params=()):
            return conn.execute(sql, params).fetchone()
    else:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=5000")
        def q(sql, params=()):
            return conn.execute(sql, params).fetchone()
    try:
        bal = int(q("SELECT SUM(balance) FROM accounts")[0])
        stock = int(q("SELECT SUM(stock) FROM products")[0])
        orders = int(q("SELECT COUNT(*) FROM orders")[0])
        return bal, stock, orders
    finally:
        conn.close()


def verify_engine(engine, db_path, baseline_bal, baseline_stock, expected_new_writes):
    if engine == "sqlpp":
        conn = sqlpp.connect(db_path, shared=True)
        def q(sql, params=()):
            return conn.execute(sql, params).fetchone()
    else:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=5000")
        def q(sql, params=()):
            return conn.execute(sql, params).fetchone()
    try:
        bal = int(q("SELECT SUM(balance) FROM accounts")[0])
        stock = int(q("SELECT SUM(stock) FROM products")[0])
        cnt = int(q("SELECT COUNT(*) FROM orders")[0])
        new_total = int(q("SELECT COALESCE(SUM(total), 0) FROM orders WHERE id > ?", (SEED_ORDERS,))[0])
        new_qty = int(q("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE id > ?", (SEED_ORDERS,))[0])
        new_count = int(q("SELECT COUNT(*) FROM orders WHERE id > ?", (SEED_ORDERS,))[0])
        min_bal = int(q("SELECT MIN(balance) FROM accounts")[0])
        min_stock = int(q("SELECT MIN(stock) FROM products")[0])
        bad_total = int(q(
            "SELECT COUNT(*) FROM orders o JOIN products p ON p.id = o.product_id WHERE o.id > ? AND o.total != o.qty * p.price",
            (SEED_ORDERS,),
        )[0])
        ok = (
            cnt == SEED_ORDERS + expected_new_writes
            and new_count == expected_new_writes
            and bal == baseline_bal - new_total
            and stock == baseline_stock - new_qty
            and min_bal >= 0 and min_stock >= 0 and bad_total == 0
        )
        return ok, {
            "orders": cnt, "new_orders": new_count, "new_total": new_total, "new_qty": new_qty,
            "balance_ok": bal == baseline_bal - new_total,
            "stock_ok": stock == baseline_stock - new_qty,
            "min_balance": min_bal, "min_stock": min_stock, "bad_totals": bad_total,
        }
    finally:
        conn.close()


def fetch_rows(engine, db_path, sql):
    if engine == "sqlpp":
        conn = sqlpp.connect(db_path, shared=True)
        try:
            return [tuple(int(v) if isinstance(v, int) else v for v in row) for row in conn.execute(sql).fetchall()]
        finally:
            conn.close()
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        return [tuple(row) for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def compare_engines(tmpdir):
    a = os.path.join(tmpdir, "real.sqlpp.db")
    b = os.path.join(tmpdir, "real.sqlite.db")
    tables = [
        "SELECT id, name, balance FROM accounts ORDER BY id",
        "SELECT id, sku, name, price, stock FROM products ORDER BY id",
        "SELECT id, account_id, product_id, qty, total, created_at FROM orders ORDER BY id",
    ]
    for sql in tables:
        ra = fetch_rows("sqlpp", a, sql)
        rb = fetch_rows("sqlite", b, sql)
        if ra != rb:
            return False, f"final table mismatch for [{sql}]: sqlpp_rows={len(ra)} sqlite_rows={len(rb)}"
    return True, "final tables identical"


def run_engine(args, tmpdir, engine):
    db_path = os.path.join(tmpdir, f"real.{engine}.db")
    for suffix in ("", "-wal", "-shm", "-lock", "-snaps", "-sum", "-idx", "-alloc", "-lanes", "-meta"):
        try:
            os.remove(db_path + suffix)
        except FileNotFoundError:
            pass
    if engine == "sqlpp":
        setup_sqlpp(db_path, args.seed)
    else:
        setup_sqlite(db_path, args.seed)
    baseline_bal, baseline_stock, seed_orders = baseline_counts(engine, db_path)
    result_files = []
    procs = []
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(ROOT, "python") + os.pathsep + env.get("PYTHONPATH", "")
    commands = []
    for wid in range(args.workers):
        result_path = os.path.join(tmpdir, f"result.{engine}.{wid}.json")
        result_files.append(result_path)
        commands.append([
            sys.executable, os.path.abspath(__file__), "--worker",
            "--engine", engine, "--db", db_path,
            "--worker-id", str(wid), "--workers", str(args.workers),
            "--requests", str(args.requests), "--seed", str(args.seed),
            "--result", result_path,
        ])
    t0 = time.perf_counter_ns()
    for cmd in commands:
        procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True))
    failures = 0
    stderr_parts = []
    for p in procs:
        _, err = p.communicate()
        if err:
            stderr_parts.append(err)
        if p.returncode != 0:
            failures += 1
    elapsed = time.perf_counter_ns() - t0
    if stderr_parts:
        sys.stderr.write("".join(stderr_parts))
    reads = writes = skipped = retries = kept_fail = 0
    latencies = []
    for path in result_files:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                r = json.load(f)
            reads += int(r.get("reads", 0))
            writes += int(r.get("writes", 0))
            skipped += int(r.get("skipped", 0))
            retries += int(r.get("retries", 0))
            kept_fail += int(r.get("failures", 0))
            latencies.extend(r.get("latencies_ns", []))
    failures += kept_fail
    ok, detail = verify_engine(engine, db_path, baseline_bal, baseline_stock, writes)
    latencies.sort()
    p50 = latencies[len(latencies) // 2] if latencies else 0
    p95 = latencies[int(len(latencies) * 0.95)] if latencies else 0
    max_lat = max(latencies) if latencies else 0
    reqs = reads + writes + skipped
    rate = reqs * 1_000_000_000 // elapsed if elapsed else 0
    return {
        "engine": engine,
        "ok": ok and failures == 0,
        "failures": failures,
        "elapsed_ns": elapsed,
        "requests": reqs,
        "reads": reads,
        "writes": writes,
        "skipped": skipped,
        "retries": retries,
        "rate": rate,
        "p50_ms": p50 / 1_000_000,
        "p95_ms": p95 / 1_000_000,
        "max_ms": max_lat / 1_000_000,
        "detail": detail,
    }


def median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[len(s) // 2]


def run_all(args):
    base_dir = args.dir if args.dir else tempfile.gettempdir()
    os.makedirs(base_dir, exist_ok=True)
    repeat = max(1, args.repeat)
    collected = {"sqlpp": [], "sqlite": []}
    tmpdirs = []
    try:
        for rep in range(repeat):
            tmpdir = tempfile.mkdtemp(prefix="sqlpp-real-", dir=base_dir)
            tmpdirs.append(tmpdir)
            if args.order == "sqlite-first":
                order = ["sqlite", "sqlpp"]
            elif args.order == "alternate" and rep % 2 == 1:
                order = ["sqlite", "sqlpp"]
            else:
                order = ["sqlpp", "sqlite"]
            for engine in order:
                r = run_engine(args, tmpdir, engine)
                collected[engine].append(r)
                if repeat > 1:
                    print(
                        f"  run {rep + 1}/{repeat} {engine:6}: req/s={r['rate']} "
                        f"p50={r['p50_ms']:.2f}ms p95={r['p95_ms']:.2f}ms max={r['max_ms']:.2f}ms "
                        f"retries={r['retries']} invariant={'OK' if r['ok'] else 'FAIL'}"
                    )
            same, why = compare_engines(tmpdir)
            if not same:
                print(f"  CROSS-ENGINE MISMATCH: {why}")
                return 1
        summary = {}
        for engine in ("sqlpp", "sqlite"):
            runs = collected[engine]
            summary[engine] = {
                "rate": int(median([r["rate"] for r in runs])),
                "p50_ms": median([r["p50_ms"] for r in runs]),
                "p95_ms": median([r["p95_ms"] for r in runs]),
                "max_ms": median([r["max_ms"] for r in runs]),
                "reads": runs[0]["reads"],
                "writes": runs[0]["writes"],
                "skipped": runs[0]["skipped"],
                "retries": int(median([r["retries"] for r in runs])),
                "failures": max(r["failures"] for r in runs),
                "ok": all(r["ok"] for r in runs),
                "detail": runs[0]["detail"],
            }
        print(f"real_workload: workers={args.workers} requests/worker={args.requests} repeat={repeat} total_requests={args.workers * args.requests} seed={args.seed}")
        for e in ("sqlpp", "sqlite"):
            r = summary[e]
            print(
                f"  {e:6}: req/s={r['rate']} reads={r['reads']} writes={r['writes']} skipped={r['skipped']} "
                f"retries/conflicts={r['retries']} failures={r['failures']} "
                f"p50={r['p50_ms']:.2f}ms p95={r['p95_ms']:.2f}ms max={r['max_ms']:.2f}ms "
                f"invariant={'OK' if r['ok'] else 'FAIL'} {r['detail']}"
            )
        ratio = (summary["sqlpp"]["rate"] / summary["sqlite"]["rate"]) if summary["sqlite"]["rate"] else 0.0
        same, why = compare_engines(tmpdirs[-1])
        print(f"  cross-engine final data: {'OK' if same else 'FAIL'} ({why})")
        print(f"  comparison: sqlpp/sqlite throughput = {ratio:.2f}x (median of {repeat})")
        if not summary["sqlpp"]["ok"] or not summary["sqlite"]["ok"]:
            return 1
        return 0
    finally:
        for d in tmpdirs:
            shutil.rmtree(d, ignore_errors=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--requests", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--order", choices=["sqlpp-first", "sqlite-first", "alternate"], default="sqlpp-first")
    ap.add_argument("--dir", default="")
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--engine", choices=["sqlpp", "sqlite"], default="sqlpp")
    ap.add_argument("--db", default="")
    ap.add_argument("--worker-id", type=int, default=0)
    ap.add_argument("--result", default="")
    args = ap.parse_args()
    if args.worker:
        if args.engine == "sqlpp" and sqlpp is None:
            sys.stderr.write("sqlpp Python driver import failed\n")
            return 1
        worker_main(args)
        return 0
    if sqlpp is None:
        sys.stderr.write("sqlpp Python driver import failed (set SQLPP_LIBRARY/PYTHONPATH)\n")
        return 1
    return run_all(args)


if __name__ == "__main__":
    raise SystemExit(main())
