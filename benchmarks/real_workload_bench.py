#!/usr/bin/env python3
"""Realistic mixed OLTP + analytics workload benchmark: Sqlite++ vs SQLite3.

Schema: accounts (CHECK balance >= 0, UNIQUE name), products (UNIQUE sku,
CHECK price>0, CHECK stock>=0), orders (PK id, index on account_id, product_id).
Default dataset: 5,000 accounts, 1,000 products, 5,000 seeded orders (override
with --accounts/--products/--seed-orders). Each worker process runs a
deterministic mix of point lookups, joins, correlated aggregates and explicit
order transactions (read account/product, update both, insert order, commit)
with conflict/retry handling. Parent verifies balance and stock invariants and
reports throughput + read/write latency split.

Measurement methodology:
  * Workers run a warmup phase (4 read shapes + a full order transaction rolled
    back) before a ready/go barrier; warmup uses a separate RNG so the measured
    request sequence is identical regardless of --warmup.
  * The measured clock starts immediately after the parent releases the go
    barrier and stops right after the measured loop, excluding Python startup,
    imports, connection setup, warmup and result serialization.
  * Throughput uses max(end_ns) - min(start_ns) across workers (inclusive of
    coordinator skew but exclusive of process startup/shutdown).

Usage:
  # fixed request count (default dataset 5,000 accounts / 1,000 products / 5,000 orders)
  PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
    python3 benchmarks/real_workload_bench.py --workers 4 --requests 5000 \
      --warmup 20 --dir /tmp --json-out /tmp/bench.json

  # exact 60-second measurement window per worker
  PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
    python3 benchmarks/real_workload_bench.py --workers 12 --duration 60 \
      --accounts 5000 --products 1000 --seed-orders 5000 \
      --warmup 20 --seed 42 --dir /path/on/NVMe --json-out /tmp/bench.json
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
SEED_ACCOUNTS = 5000
SEED_PRODUCTS = 1000
SEED_ORDERS = 5000

READ_QUERIES = (
    (
        "SELECT a.name, a.balance, (SELECT COALESCE(SUM(o.total), 0) FROM orders o WHERE o.account_id = a.id) AS spent FROM accounts a WHERE a.id = ?",
        lambda r: (r.randrange(1, SEED_ACCOUNTS + 1),),
    ),
    (
        "SELECT sku, name, price, stock FROM products WHERE sku = ?",
        lambda r: (f"SKU-{r.randrange(1, SEED_PRODUCTS + 1):04d}",),
    ),
    (
        "SELECT o.id, o.qty, o.total, p.name FROM orders o JOIN products p ON p.id = o.product_id WHERE o.account_id = ? ORDER BY o.id DESC LIMIT 5",
        lambda r: (r.randrange(1, SEED_ACCOUNTS + 1),),
    ),
    (
        "SELECT product_id, SUM(qty) AS units, SUM(total) AS revenue, COUNT(*) AS n FROM orders WHERE created_at >= 0 GROUP BY product_id ORDER BY revenue DESC LIMIT 5",
        lambda r: (),
    ),
)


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


def run_warmup(args, exec_sql, begin, commit, rollback):
    """Prepare statement caches without changing data or consuming the measured RNG."""
    warm_rng = random.Random(args.seed * 7919 + args.worker_id + 10_000_000)
    for sql, params_fn in READ_QUERIES:
        exec_sql(sql, params_fn(warm_rng))
    aid = 1
    pid = 1
    qty = 1
    order_id = SEED_ORDERS + 1 + args.worker_id * (args.requests + 10) + args.requests + 1
    begin()
    try:
        bal_row = exec_sql("SELECT balance FROM accounts WHERE id = ?", (aid,))
        prod_row = exec_sql("SELECT price, stock FROM products WHERE id = ?", (pid,))
        price, stock = int(prod_row[0][0]), int(prod_row[0][1])
        total = price * qty
        if not bal_row or int(bal_row[0][0]) < total or stock < qty:
            raise RuntimeError("warmup order parameters invalid")
        exec_sql("UPDATE accounts SET balance = balance - ? WHERE id = ?", (total, aid))
        exec_sql("UPDATE products SET stock = stock - ? WHERE id = ?", (qty, pid))
        exec_sql(
            "INSERT INTO orders (id, account_id, product_id, qty, total, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, aid, pid, qty, total, 0),
        )
    finally:
        rollback()
    del commit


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
    read_latencies = []
    write_latencies = []
    failures = 0
    start_ns = 0
    end_ns = 0
    try:
        for _ in range(max(0, args.warmup)):
            run_warmup(args, exec_sql, begin, commit, rollback)
        if args.ready:
            with open(args.ready, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        if args.go:
            deadline = time.monotonic() + 30.0
            while not os.path.exists(args.go):
                if time.monotonic() > deadline:
                    raise TimeoutError("timed out waiting for go barrier")
                time.sleep(0.002)
        start_ns = time.perf_counter_ns()
        deadline_ns = start_ns + int(args.duration * 1_000_000_000) if args.duration > 0 else 0
        id_stride = 1_000_000 if args.duration > 0 else args.requests + 10
        req = 0
        while True:
            if args.duration > 0:
                if req > 0 and time.perf_counter_ns() >= deadline_ns:
                    break
            elif req >= args.requests:
                break
            req += 1
            op_r = rng.random()
            t0 = time.perf_counter_ns()
            if op_r < 0.55:
                # Read-only analytics / point / join / correlated-subquery mix.
                kind = rng.randrange(4)
                sql, params_fn = READ_QUERIES[kind]
                exec_sql(sql, params_fn(rng))
                reads += 1
            else:
                # Explicit optimistic order transaction: read, update account+product, insert order.
                aid = rng.randrange(1, SEED_ACCOUNTS + 1)
                pid = rng.randrange(1, SEED_PRODUCTS + 1)
                qty = rng.randint(1, 3)
                order_id = SEED_ORDERS + 1 + args.worker_id * id_stride + req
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
            if op_r < 0.55:
                read_latencies.append(t1 - t0)
            else:
                write_latencies.append(t1 - t0)
        end_ns = time.perf_counter_ns()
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
        "read_latencies_ns": read_latencies,
        "write_latencies_ns": write_latencies,
        "start_ns": start_ns,
        "end_ns": end_ns,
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


def percentile_ns(sorted_vals, fraction):
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * fraction))
    return sorted_vals[idx]


def latency_stats(vals):
    s = sorted(vals)
    return {
        "p50_ms": percentile_ns(s, 0.50) / 1_000_000,
        "p95_ms": percentile_ns(s, 0.95) / 1_000_000,
        "max_ms": (s[-1] / 1_000_000) if s else 0.0,
    }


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
    ready_files = []
    procs = []
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(ROOT, "python") + os.pathsep + env.get("PYTHONPATH", "")
    go_path = os.path.join(tmpdir, f"go.{engine}")
    commands = []
    for wid in range(args.workers):
        result_path = os.path.join(tmpdir, f"result.{engine}.{wid}.json")
        ready_path = os.path.join(tmpdir, f"ready.{engine}.{wid}")
        result_files.append(result_path)
        ready_files.append(ready_path)
        commands.append([
            sys.executable, os.path.abspath(__file__), "--worker",
            "--engine", engine, "--db", db_path,
            "--worker-id", str(wid), "--workers", str(args.workers),
            "--accounts", str(args.accounts), "--products", str(args.products),
            "--seed-orders", str(args.seed_orders),
            "--requests", str(args.requests), "--duration", str(args.duration),
            "--seed", str(args.seed), "--warmup", str(args.warmup),
            "--result", result_path, "--ready", ready_path, "--go", go_path,
        ])
    t0 = time.perf_counter_ns()
    for cmd in commands:
        procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True))
    failures = 0
    stderr_parts = []
    ready_deadline = time.monotonic() + 60.0
    barrier_failed = False
    while True:
        ready_count = sum(1 for path in ready_files if os.path.exists(path))
        if ready_count == len(ready_files):
            break
        if any(p.poll() is not None for p in procs):
            barrier_failed = True
            stderr_parts.append(f"{engine}: a worker exited before readiness ({ready_count}/{len(ready_files)} ready)\n")
            break
        if time.monotonic() > ready_deadline:
            barrier_failed = True
            stderr_parts.append(f"{engine}: timed out waiting for {ready_count}/{len(ready_files)} workers to become ready\n")
            break
        time.sleep(0.005)
    # Always release the barrier so ready workers cannot block for their full
    # wait timeout if a peer failed; then terminate/kill them on barrier failure.
    try:
        with open(go_path, "w", encoding="utf-8") as f:
            f.write("go")
    except OSError:
        pass
    if barrier_failed:
        for p in procs:
            if p.poll() is None:
                p.terminate()
    # On a failed barrier, fail fast; on a healthy run, allow plenty of time for
    # the steady-state workload and only kill a genuinely hung worker.
    wait_timeout = 5 if barrier_failed else max(300, int(args.duration) + 120)
    for p in procs:
        try:
            _, err = p.communicate(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            _, err = p.communicate()
            stderr_parts.append(f"{engine}: worker pid={p.pid} exceeded {wait_timeout}s wait and was killed\n")
            failures += 1
        if err:
            stderr_parts.append(err)
        if p.returncode != 0:
            failures += 1
    wall_ns = time.perf_counter_ns() - t0
    if stderr_parts:
        sys.stderr.write("".join(stderr_parts))
    reads = writes = skipped = retries = kept_fail = 0
    latencies = []
    read_latencies = []
    write_latencies = []
    starts = []
    ends = []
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
            read_latencies.extend(r.get("read_latencies_ns", []))
            write_latencies.extend(r.get("write_latencies_ns", []))
            if r.get("start_ns") and r.get("end_ns"):
                starts.append(int(r["start_ns"]))
                ends.append(int(r["end_ns"]))
    failures += kept_fail
    elapsed = (max(ends) - min(starts)) if (starts and ends and max(ends) > min(starts)) else wall_ns
    wall_source = "worker_timestamps" if (starts and ends and max(ends) > min(starts)) else "parent_fallback"
    ok, detail = verify_engine(engine, db_path, baseline_bal, baseline_stock, writes)
    combined = latency_stats(latencies)
    read_stats = latency_stats(read_latencies)
    write_stats = latency_stats(write_latencies)
    reqs = reads + writes + skipped
    rate = reqs * 1_000_000_000 // elapsed if elapsed else 0
    return {
        "engine": engine,
        "ok": ok and failures == 0,
        "failures": failures,
        "elapsed_ns": elapsed,
        "wall_source": wall_source,
        "requests": reqs,
        "reads": reads,
        "writes": writes,
        "skipped": skipped,
        "retries": retries,
        "rate": rate,
        "p50_ms": combined["p50_ms"],
        "p95_ms": combined["p95_ms"],
        "max_ms": combined["max_ms"],
        "read_p50_ms": read_stats["p50_ms"],
        "read_p95_ms": read_stats["p95_ms"],
        "read_max_ms": read_stats["max_ms"],
        "write_p50_ms": write_stats["p50_ms"],
        "write_p95_ms": write_stats["p95_ms"],
        "write_max_ms": write_stats["max_ms"],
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
    cross_ok = True
    cross_why = "not checked"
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
                        f"read p50={r['read_p50_ms']:.2f}ms p95={r['read_p95_ms']:.2f}ms "
                        f"write p50={r['write_p50_ms']:.2f}ms p95={r['write_p95_ms']:.2f}ms "
                        f"retries={r['retries']} invariant={'OK' if r['ok'] else 'FAIL'}"
                    )
            if args.duration > 0:
                # Duration-based runs execute a different number of requests per
                # engine; verify each engine's internal balance/stock/order
                # invariants instead of comparing final rows.
                cross_ok, cross_why = True, "duration mode: per-engine invariants verified"
            else:
                same, why = compare_engines(tmpdir)
                if not same:
                    cross_ok, cross_why = False, why
                    print(f"  CROSS-ENGINE MISMATCH: {why}")
                    return 1
        if args.duration <= 0:
            cross_ok, cross_why = compare_engines(tmpdirs[-1])
        else:
            cross_ok, cross_why = True, "duration mode: per-engine invariants verified"
        summary = {}
        for engine in ("sqlpp", "sqlite"):
            runs = collected[engine]
            summary[engine] = {
                "rate": int(median([r["rate"] for r in runs])),
                "p50_ms": median([r["p50_ms"] for r in runs]),
                "p95_ms": median([r["p95_ms"] for r in runs]),
                "max_ms": median([r["max_ms"] for r in runs]),
                "read_p50_ms": median([r["read_p50_ms"] for r in runs]),
                "read_p95_ms": median([r["read_p95_ms"] for r in runs]),
                "read_max_ms": median([r["read_max_ms"] for r in runs]),
                "write_p50_ms": median([r["write_p50_ms"] for r in runs]),
                "write_p95_ms": median([r["write_p95_ms"] for r in runs]),
                "write_max_ms": median([r["write_max_ms"] for r in runs]),
                "elapsed_ns": int(median([r["elapsed_ns"] for r in runs])),
                "wall_source": "worker_timestamps" if all(r["wall_source"] == "worker_timestamps" for r in runs) else "parent_fallback",
                "requests_per_run": runs[0]["requests"],
                "reads": runs[0]["reads"],
                "writes": runs[0]["writes"],
                "skipped": runs[0]["skipped"],
                "retries": int(median([r["retries"] for r in runs])),
                "failures": max(r["failures"] for r in runs),
                "ok": all(r["ok"] for r in runs),
                "detail": runs[0]["detail"],
            }
        mode_desc = f"duration={args.duration}s" if args.duration > 0 else f"requests/worker={args.requests} total_requests={args.workers * args.requests}"
        print(f"real_workload: workers={args.workers} {mode_desc} warmup={args.warmup} repeat={repeat} seed={args.seed}")
        for e in ("sqlpp", "sqlite"):
            r = summary[e]
            print(
                f"  {e:6}: req/s={r['rate']} reads={r['reads']} writes={r['writes']} skipped={r['skipped']} "
                f"retries/conflicts={r['retries']} failures={r['failures']} "
                f"p50={r['p50_ms']:.2f}ms p95={r['p95_ms']:.2f}ms max={r['max_ms']:.2f}ms "
                f"invariant={'OK' if r['ok'] else 'FAIL'} {r['detail']}"
            )
            print(
                f"         read p50={r['read_p50_ms']:.2f}ms p95={r['read_p95_ms']:.2f}ms "
                f"max={r['read_max_ms']:.2f}ms | write p50={r['write_p50_ms']:.2f}ms "
                f"p95={r['write_p95_ms']:.2f}ms max={r['write_max_ms']:.2f}ms "
                f"(measured wall={r['elapsed_ns'] / 1_000_000:.1f}ms via {r['wall_source']})"
            )
        ratio = (summary["sqlpp"]["rate"] / summary["sqlite"]["rate"]) if summary["sqlite"]["rate"] else 0.0
        print(f"  cross-engine final data: {'OK' if cross_ok else 'FAIL'} ({cross_why})")
        print(f"  comparison: sqlpp/sqlite throughput = {ratio:.2f}x (median of {repeat})")
        total_failures = max(summary["sqlpp"]["failures"], summary["sqlite"]["failures"])
        if args.json_out:
            out = {
                "engines": ["sqlpp", "sqlite"],
                "methodology": {
                    "startup_excluded": True,
                    "readiness_barrier": True,
                    "warmup_per_worker": args.warmup,
                    "warmup_rolled_back": True,
                    "separate_warmup_rng": True,
                    "wall_clock_source": "max(end_ns) - min(start_ns) across workers",
                    "dir": base_dir,
                    "timestamp_source": summary["sqlpp"]["wall_source"],
                },
                "options": {
                    "workers": args.workers,
                    "accounts": args.accounts,
                    "products": args.products,
                    "seed_orders": args.seed_orders,
                    "requests": args.requests,
                    "duration": args.duration,
                    "warmup": args.warmup,
                    "seed": args.seed,
                    "repeat": repeat,
                    "order": args.order,
                },
                "sqlpp": summary["sqlpp"],
                "sqlite": summary["sqlite"],
                "ratio": ratio,
                "failures": total_failures,
                "cross_engine": {"ok": cross_ok, "detail": cross_why},
            }
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(out, f, indent=2)
        if not summary["sqlpp"]["ok"] or not summary["sqlite"]["ok"] or not cross_ok:
            return 1
        return 0
    finally:
        for d in tmpdirs:
            shutil.rmtree(d, ignore_errors=True)


def main():
    global SEED_ACCOUNTS, SEED_PRODUCTS, SEED_ORDERS
    ap = argparse.ArgumentParser(description="Realistic mixed OLTP + analytics benchmark with startup-excluded timing")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--accounts", type=int, default=SEED_ACCOUNTS)
    ap.add_argument("--products", type=int, default=SEED_PRODUCTS)
    ap.add_argument("--seed-orders", type=int, default=SEED_ORDERS)
    ap.add_argument("--requests", type=int, default=5000)
    ap.add_argument("--duration", type=float, default=0.0, help="run each worker for this many seconds instead of --requests")
    ap.add_argument("--warmup", type=int, default=20)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--order", choices=["sqlpp-first", "sqlite-first", "alternate"], default="sqlpp-first")
    ap.add_argument("--dir", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--engine", choices=["sqlpp", "sqlite"], default="sqlpp")
    ap.add_argument("--db", default="")
    ap.add_argument("--worker-id", type=int, default=0)
    ap.add_argument("--result", default="")
    ap.add_argument("--ready", default="")
    ap.add_argument("--go", default="")
    args = ap.parse_args()
    SEED_ACCOUNTS = args.accounts
    SEED_PRODUCTS = args.products
    SEED_ORDERS = args.seed_orders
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
