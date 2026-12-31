#!/usr/bin/env python3
"""Realistic multi-writer read-modify-write app test: Sqlite++ vs SQLite3 WAL.

Workload: N worker processes each own one row in `app_accounts`. Every
transaction:
  1. BEGIN (Sqlite++ snapshot transaction / SQLite3 BEGIN IMMEDIATE)
  2. SELECT balance for the worker's row
  3. simulate application work (time.sleep(think_us))
  4. UPDATE balance = balance+1, note='app'
  5. COMMIT
Each worker verifies it always reads the exact balance produced by its previous
committed transaction (lost updates fail immediately).

SQLite3 uses the standard WAL best practice for write transactions:
BEGIN IMMEDIATE + busy_timeout=5000, synchronous=FULL, wal_autocheckpoint=0.
So SQLite3 serializes the whole transaction including think time, while
Sqlite++ overlaps think/SQL work and merges disjoint-row leaf updates at commit.

Usage:
    python3 benchmarks/compare_real_app.py [--workers N] [--txns T]
        [--think-us U] [--sqlpp /tmp/sqlpp] [--mode immediate|deferred]
"""
import argparse
import multiprocessing as mp
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SQLPP_RE = re.compile(
    r"^bench_app: workers=(?P<workers>\d+) txns=(?P<txns>\d+) think_us=(?P<think>\d+) "
    r"committed=(?P<committed>\d+) conflicts=(?P<conflicts>\d+) attempts=(?P<attempts>\d+) "
    r"in (?P<us>\d+) us \((?P<rate>\d+) tx/s, avg_tx_latency=(?P<avg>\d+) us, "
    r"max_tx_latency=(?P<max>\d+) us\)$"
)


def sqlite_setup(path, workers):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "CREATE TABLE app_accounts (id INTEGER PRIMARY KEY, balance INTEGER NOT NULL, note TEXT NOT NULL)"
    )
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO app_accounts VALUES (?, 0, 'init')",
        ((i,) for i in range(1, workers + 1)),
    )
    conn.execute("COMMIT")
    conn.close()


def sqlite_worker(path, mode, worker_id, txns, think_us, send_conn):
    try:
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA busy_timeout=5000")
        sel_sql = "SELECT balance FROM app_accounts WHERE id = ?"
        upd_sql = "UPDATE app_accounts SET balance = ?, note = ? WHERE id = ?"
        begin_sql = "BEGIN IMMEDIATE" if mode == "immediate" else "BEGIN"
        row_id = worker_id + 1
        done = 0
        conflicts = 0
        attempts = 0
        total_latency_ns = 0
        max_latency_ns = 0
        t0 = time.perf_counter_ns()
        while done < txns:
            tx_start = time.perf_counter_ns()
            committed = False
            while not committed:
                attempts += 1
                try:
                    conn.execute(begin_sql)
                    row = conn.execute(sel_sql, (row_id,)).fetchone()
                    if row is None or row[0] != done:
                        raise RuntimeError(
                            f"worker {worker_id} lost update: expected balance {done}, got {row}"
                        )
                    if think_us > 0:
                        time.sleep(think_us / 1_000_000.0)
                    cur = conn.execute(upd_sql, (done + 1, "app", row_id))
                    if cur.rowcount != 1:
                        raise RuntimeError(f"worker {worker_id} update affected {cur.rowcount}")
                    conn.execute("COMMIT")
                    committed = True
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" in msg or "busy" in msg:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        conflicts += 1
                    else:
                        raise
            latency = time.perf_counter_ns() - tx_start
            total_latency_ns += latency
            if latency > max_latency_ns:
                max_latency_ns = latency
            done += 1
        t1 = time.perf_counter_ns()
        conn.close()
        send_conn.send((txns, conflicts, attempts, t1 - t0, total_latency_ns, max_latency_ns))
    except BaseException as exc:  # noqa: BLE001
        try:
            send_conn.send(("error", repr(exc)))
        except Exception:
            pass
        raise
    finally:
        try:
            send_conn.close()
        except Exception:
            pass


def run_sqlite_phase(path, mode, workers, txns, think_us):
    ctx = mp.get_context("fork")
    recvs = []
    sends = []
    procs = []
    for wid in range(workers):
        recv, send = ctx.Pipe(duplex=False)
        proc = ctx.Process(
            target=sqlite_worker, args=(path, mode, wid, txns, think_us, send)
        )
        recvs.append(recv)
        sends.append(send)
        procs.append(proc)
    t0 = time.perf_counter_ns()
    for proc in procs:
        proc.start()
    for send in sends:
        send.close()
    stats = []
    for recv, proc in zip(recvs, procs):
        try:
            item = recv.recv()
        except EOFError:
            item = ("error", f"worker exited without stats (exit={proc.exitcode})")
        recv.close()
        proc.join()
        if item[0] == "error":
            raise RuntimeError(f"sqlite3 worker failed: {item[1]}")
        if proc.exitcode != 0:
            raise RuntimeError(f"sqlite3 worker exited {proc.exitcode}: {item}")
        stats.append(item)
    t1 = time.perf_counter_ns()
    committed = sum(s[0] for s in stats)
    conflicts = sum(s[1] for s in stats)
    attempts = sum(s[2] for s in stats)
    total_lat = sum(s[4] for s in stats)
    max_lat = max(s[5] for s in stats)
    elapsed_ns = t1 - t0
    return {
        "committed": committed,
        "conflicts": conflicts,
        "attempts": attempts,
        "us": elapsed_ns // 1000,
        "rate": 0 if elapsed_ns == 0 else committed * 1_000_000_000 // elapsed_ns,
        "avg_us": 0 if committed == 0 else total_lat // committed // 1000,
        "max_us": max_lat // 1000,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--txns", type=int, default=50)
    ap.add_argument("--think-us", type=int, default=2000)
    ap.add_argument("--sqlpp", default="/tmp/sqlpp")
    ap.add_argument("--mode", choices=["immediate", "deferred"], default="immediate")
    args = ap.parse_args()
    workers = max(1, min(16, args.workers))
    txns = max(1, args.txns)
    think_us = max(0, args.think_us)

    proc = subprocess.run(
        [args.sqlpp, "--bench-app", str(workers), str(txns), str(think_us)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(f"sqlpp failed ({proc.returncode}):\n{proc.stderr}\n")
        return 1
    line = proc.stdout.strip()
    print(line)
    m = SQLPP_RE.match(line)
    if not m:
        sys.stderr.write(f"could not parse sqlpp output: {line}\n")
        return 1
    sqlpp = {
        "committed": int(m.group("committed")),
        "conflicts": int(m.group("conflicts")),
        "attempts": int(m.group("attempts")),
        "us": int(m.group("us")),
        "rate": int(m.group("rate")),
        "avg_us": int(m.group("avg")),
        "max_us": int(m.group("max")),
    }

    tmpdir = tempfile.mkdtemp(prefix="sqlite3-real-app-")
    try:
        path = os.path.join(tmpdir, "app.db")
        sqlite_setup(path, workers)
        sqlite = run_sqlite_phase(path, args.mode, workers, txns, think_us)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print(
        f"real_app_sqlite3({args.mode}): committed={sqlite['committed']} "
        f"conflicts={sqlite['conflicts']} attempts={sqlite['attempts']} in {sqlite['us']} us "
        f"({sqlite['rate']} tx/s, avg_tx_latency={sqlite['avg_us']} us, "
        f"max_tx_latency={sqlite['max_us']} us)"
    )

    print("\nComparison:")
    print(
        f"{'metric':20} {'Sqlite++':>12} {'SQLite3':>12} {'ratio':>10}"
    )
    print(f"{'tx/s':20} {sqlpp['rate']:12d} {sqlite['rate']:12d} "
          f"{sqlpp['rate'] / sqlite['rate'] if sqlite['rate'] else 0.0:10.2f}x")
    print(f"{'avg latency (us)':20} {sqlpp['avg_us']:12d} {sqlite['avg_us']:12d} "
          f"{sqlite['avg_us'] / sqlpp['avg_us'] if sqlpp['avg_us'] else 0.0:10.2f}x")
    print(f"{'max latency (us)':20} {sqlpp['max_us']:12d} {sqlite['max_us']:12d}")
    print(f"{'conflicts/retries':20} {sqlpp['conflicts']:12d} {sqlite['conflicts']:12d}")
    print(f"{'wall time (us)':20} {sqlpp['us']:12d} {sqlite['us']:12d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
