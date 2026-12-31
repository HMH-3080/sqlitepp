#!/usr/bin/env python3
"""Multi-writer conflict probe for Sqlite++ (Python driver, one process per writer).

Each worker runs explicit transactions and retries a transaction whose COMMIT
aborts with a conflict, so `conflicts/tx` counts optimistic aborts that the
short UPDATE phases of `sqlpp --bench-writers` never produce:

  upd_disjoint  UPDATE a row in the worker's own range           (baseline)
  ins_explicit  INSERT with worker-owned explicit ids            (baseline)
  ins_auto      INSERT without an id into one shared table       (rowid allocator)
  ins_autoinc   same, on an AUTOINCREMENT table
  ins_indexed   INSERT without an id + secondary index maintenance
  queue         steady-state insert + delete (freelist traffic)

Usage:
  python3 benchmarks/mw_probe.py [--workload W ...] [--workers 8] [--txns 400]
                                [--per-tx 8] [--repeat 1] [--dir DIR]
                                [--max-conflicts RATE]

`--max-conflicts` turns the probe into a gate: exit 1 when the median
conflicts/tx of any workload exceeds RATE.

Every workload is checked against its expected row count and exits 1 when a
worker gives up on a transaction that lost `RETRY_LIMIT` commits in a row
(`errors=['too many conflicts']`), i.e. a writer starved on a page that every
writer changes.
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import random
import statistics
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "python"))

import sqlpp  # noqa: E402

WORKLOADS = ["upd_disjoint", "ins_explicit", "ins_auto", "ins_autoinc", "ins_indexed", "queue"]
# Consecutive conflicted commits a single transaction may lose before the
# worker gives up on it.
RETRY_LIMIT = 1000
SIDE_SUFFIXES = ("", "-wal", "-lock", "-snaps", "-sum", "-idx", "-alloc", "-lanes", "-shm", "-meta")
CTX = mp.get_context("fork") if hasattr(os, "fork") else mp.get_context()
PATH = ""


def remove_db(path: str) -> None:
    for suffix in SIDE_SUFFIXES:
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


def setup(path: str, workers: int, txns: int, per_tx: int) -> None:
    remove_db(path)
    c = sqlpp.connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)")
    c.execute("CREATE TABLE t2 (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)")
    c.execute("CREATE TABLE t3 (val INTEGER NOT NULL)")
    c.execute("CREATE TABLE t4 (id INTEGER PRIMARY KEY AUTOINCREMENT, val INTEGER NOT NULL)")
    c.execute("CREATE TABLE t5 (val INTEGER NOT NULL)")
    c.execute("CREATE INDEX i5 ON t5 (val)")
    rows = 20000
    c.begin()
    for i in range(1, rows + 1):
        c.execute("INSERT INTO t VALUES (?, 0)", (i,))
        c.execute("INSERT INTO t5 VALUES (?)", (i,))
    c.commit()
    c.begin()
    # Leave a populated freelist behind: later inserts and index buckets reuse
    # freed pages, which is what makes page 0 a shared hotspot.
    c.execute("DELETE FROM t WHERE id > ?", (rows // 2,))
    c.execute("DELETE FROM t5 WHERE val > ?", (rows // 2,))
    c.commit()
    c.checkpoint()
    c.close()


def statements(workload: str, wid: int, i: int, per_tx: int, rnd: random.Random):
    """(sql, params) list of one transaction; deterministic per (worker, i)."""
    out = []
    if workload == "upd_disjoint":
        base = 1 + wid * 500
        for _ in range(per_tx):
            out.append(("UPDATE t SET val = val + 1 WHERE id = ?", (base + rnd.randrange(500),)))
    elif workload == "ins_explicit":
        base = 30_000_000 + wid * 10_000_000
        for k in range(per_tx):
            out.append(("INSERT INTO t2 VALUES (?, ?)", (base + i * per_tx + k, 0)))
    elif workload == "ins_auto":
        out = [("INSERT INTO t3 VALUES (?)", (0,))] * per_tx
    elif workload == "ins_autoinc":
        out = [("INSERT INTO t4 (val) VALUES (?)", (0,))] * per_tx
    elif workload == "ins_indexed":
        out = [("INSERT INTO t5 VALUES (?)", (rnd.randrange(1, 10_000),)) for _ in range(per_tx)]
    elif workload == "queue":
        # Sliding window: ascending inserts plus one delete of the worker's
        # oldest row so leaves keep underflowing and merging.
        base = 50_000_000 + wid * 10_000_000
        for k in range(per_tx):
            out.append(("INSERT INTO t2 VALUES (?, ?)", (base + i * per_tx + k, 0)))
        if i >= 60:
            old = base + (i - 60) * per_tx
            for k in range(per_tx):
                out.append(("DELETE FROM t2 WHERE id = ?", (old + k,)))
    else:
        raise SystemExit(f"unknown workload {workload!r}; choose from {', '.join(WORKLOADS)}")
    return out


def worker(args) -> tuple[int, int, int, str, float]:
    path, workload, wid, txns, per_tx = args
    rnd = random.Random(1000 + wid)
    c = sqlpp.connect(path)
    conflicts = fails = done = 0
    t0 = time.perf_counter()
    for i in range(txns):
        for _attempt in range(RETRY_LIMIT):
            try:
                c.begin()
                for sql, params in statements(workload, wid, i, per_tx, rnd):
                    c.execute(sql, params)
                c.commit()
                done += 1
                break
            except sqlpp.Error as exc:
                fails += 1
                try:
                    c.rollback()
                except Exception:  # noqa: BLE001 - report the original error
                    pass
                if "conflict" not in str(exc).lower():
                    return done, conflicts, fails, str(exc), time.perf_counter() - t0
                conflicts += 1
        else:
            return done, conflicts, fails, "too many conflicts", time.perf_counter() - t0
    return done, conflicts, fails, "", time.perf_counter() - t0


def run(workload: str, workers: int, txns: int, per_tx: int, directory: str) -> dict:
    global PATH
    PATH = os.path.join(directory, "sqlpp-mw-probe.db")
    setup(PATH, workers, txns, per_tx)
    t0 = time.perf_counter()
    with CTX.Pool(workers) as pool:
        res = pool.map(worker, [(PATH, workload, w, txns, per_tx) for w in range(workers)])
    wall = time.perf_counter() - t0
    total = sum(r[0] for r in res)
    conflicts = sum(r[1] for r in res)
    errors = [r[3] for r in res if r[3]]
    c = sqlpp.connect(PATH)
    counts = {
        "t2": c.execute("SELECT COUNT(*) FROM t2").fetchone()[0],
        "t3": c.execute("SELECT COUNT(*) FROM t3").fetchone()[0],
        "t4": c.execute("SELECT COUNT(*) FROM t4").fetchone()[0],
        "t5": c.execute("SELECT COUNT(*) FROM t5").fetchone()[0],
    }
    c.close()
    remove_db(PATH)
    return {
        "tx": total, "conflicts": conflicts, "rate": conflicts / max(total, 1),
        "txps": total / wall if wall else 0.0, "errors": errors, "counts": counts,
    }


def expected_counts(workload: str, workers: int, txns: int, per_tx: int) -> dict:
    rows = workers * txns * per_tx
    full = 20000
    if workload == "ins_explicit":
        return {"t2": rows}
    if workload == "ins_auto":
        return {"t3": rows}
    if workload == "ins_autoinc":
        return {"t4": rows}
    if workload == "ins_indexed":
        return {"t5": full // 2 + rows}
    if workload == "queue":
        return {"t2": workers * min(txns, 60) * per_tx}
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workload", action="append", choices=WORKLOADS, help="repeat per workload (default: all)")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--txns", type=int, default=400, help="transactions per worker")
    ap.add_argument("--per-tx", type=int, default=8, help="statements per transaction")
    ap.add_argument("--repeat", type=int, default=1, help="repeats; medians are reported")
    ap.add_argument("--dir", default="", help="directory for the temporary database (default /dev/shm)")
    ap.add_argument("--max-conflicts", type=float, default=None,
                    help="exit 1 when a workload's median conflicts/tx exceeds this rate")
    args = ap.parse_args()

    directory = args.dir
    if not directory:
        directory = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else tempfile.gettempdir()
    os.makedirs(directory, exist_ok=True)
    workloads = args.workload or WORKLOADS

    failed = False
    print(f"mw_probe: workers={args.workers} txns={args.txns} per_tx={args.per_tx} repeat={args.repeat} dir={directory}")
    for workload in workloads:
        runs = [run(workload, args.workers, args.txns, args.per_tx, directory) for _ in range(args.repeat)]
        errors = [e for r in runs for e in r["errors"]]
        rate = statistics.median(r["rate"] for r in runs)
        txps = statistics.median(r["txps"] for r in runs)
        conflicts = sum(r["conflicts"] for r in runs) // len(runs)
        problems = []
        if errors:
            # A writer starved on a page every writer changes: report the
            # liveness failure itself, not the resulting row-count mismatch.
            problems.append(f"errors={errors[:1]}")
        else:
            for r in runs:
                for table, want in expected_counts(workload, args.workers, args.txns, args.per_tx).items():
                    if r["counts"][table] != want:
                        problems.append(f"{table} count {r['counts'][table]} != {want}")
        if args.max_conflicts is not None and rate > args.max_conflicts:
            problems.append(f"conflicts/tx {rate:.2f} > {args.max_conflicts}")
        # `too many conflicts` means one transaction lost `RETRY_LIMIT` commits in
        # a row (a writer starved on a page every writer changes): a liveness
        # failure, reported as such instead of as a row-count mismatch.
        verdict = "ok" if not problems else "FAIL " + "; ".join(problems)
        failed = failed or bool(problems)
        print(f"  {workload:13s} conflicts/tx={rate:5.2f} (total {conflicts:6d})  {txps:8.0f} tx/s  {verdict}")
    print("mw_probe:", "FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
