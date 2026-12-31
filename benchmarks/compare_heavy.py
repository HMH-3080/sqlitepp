#!/usr/bin/env python3
"""Heavy multi-writer write benchmark: Sqlite++ vs SQLite3 WAL.

Phases (N workers, T transactions/worker, B rows written per transaction):
  batch_tables : each worker owns a table with B rows and updates all B rows per tx
  batch_shared : one shared table; each worker updates its own B-row range per tx
  batch_insert : each worker inserts B new rows into its own table per tx

SQLite3 uses WAL, synchronous=FULL, wal_autocheckpoint=0, busy_timeout=0 and
retries immediately on SQLITE_BUSY; forked worker processes mirror Sqlite++'s
cross-process workers. Parent wall includes worker startup/reap.

Usage: python3 benchmarks/compare_heavy.py [--workers N] [--txns T] [--batch B]
    [--sqlpp /tmp/sqlpp]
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

LINE_RE = re.compile(
    r"^heavy_(?P<mode>\w+): (?P<committed>\d+) tx committed by (?P<workers>\d+) "
    r"workers \((?P<txns>\d+) tx/worker x (?P<batch>\d+) rows\), "
    r"conflicts=(?P<conflicts>\d+) attempts=(?P<attempts>\d+) in (?P<us>\d+) us "
    r"\((?P<rate>\d+) tx/s, (?P<rows>\d+) row-writes/s\)$"
)


def sqlite_setup(path, mode, workers, batch):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    if mode == "batch_tables":
        for w in range(1, workers + 1):
            conn.execute(
                f"CREATE TABLE bench_hd_w{w} (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
            )
        conn.execute("BEGIN")
        for w in range(1, workers + 1):
            conn.executemany(
                f"INSERT INTO bench_hd_w{w} VALUES (?, 0)",
                ((i,) for i in range(1, batch + 1)),
            )
        conn.execute("COMMIT")
    elif mode == "batch_shared":
        conn.execute(
            "CREATE TABLE bench_hd_shared (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
        )
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO bench_hd_shared VALUES (?, 0)",
            ((i,) for i in range(1, workers * batch + 1)),
        )
        conn.execute("COMMIT")
    else:
        for w in range(1, workers + 1):
            conn.execute(
                f"CREATE TABLE bench_hi_w{w} (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
            )
    conn.close()


def sqlite_worker(path, mode, worker_id, txns, batch, send_conn, busy_timeout=0):
    try:
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout)}")
        wid = worker_id + 1
        if mode == "batch_tables":
            update_sql = f"UPDATE bench_hd_w{wid} SET val = ?"
        elif mode == "batch_shared":
            update_sql = "UPDATE bench_hd_shared SET val = ? WHERE id >= ? AND id <= ?"
        else:
            insert_sql = f"INSERT INTO bench_hi_w{wid} VALUES (?, ?)"
        conflicts = 0
        attempts = 0
        done = 0
        t0 = time.perf_counter_ns()
        while done < txns:
            tx_index = done + 1
            attempts += 1
            try:
                conn.execute("BEGIN")
                if mode == "batch_tables":
                    cur = conn.execute(update_sql, (tx_index,))
                    if cur.rowcount != batch:
                        raise RuntimeError(
                            f"batch_tables affected {cur.rowcount}, wanted {batch}"
                        )
                elif mode == "batch_shared":
                    start_id = worker_id * batch + 1
                    end_id = start_id + batch - 1
                    cur = conn.execute(update_sql, (tx_index, start_id, end_id))
                    if cur.rowcount != batch:
                        raise RuntimeError(
                            f"batch_shared affected {cur.rowcount}, wanted {batch}"
                        )
                else:
                    for k in range(1, batch + 1):
                        row_id = (tx_index - 1) * batch + k
                        cur = conn.execute(insert_sql, (row_id, tx_index))
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"batch_insert affected {cur.rowcount}, wanted 1"
                            )
                conn.execute("COMMIT")
                done += 1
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
        t1 = time.perf_counter_ns()
        conn.close()
        send_conn.send((txns, conflicts, attempts, t1 - t0))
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


def run_sqlite_phase(path, mode, workers, txns, batch, busy_timeout=0):
    ctx = mp.get_context("fork")
    recvs, sends, procs = [], [], []
    for wid in range(workers):
        recv, send = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=sqlite_worker, args=(path, mode, wid, txns, batch, send, busy_timeout))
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
    elapsed_ns = t1 - t0
    return {
        "mode": mode,
        "committed": committed,
        "conflicts": conflicts,
        "attempts": attempts,
        "us": elapsed_ns // 1000,
        "rate": 0 if elapsed_ns == 0 else committed * 1_000_000_000 // elapsed_ns,
        "rows": 0 if elapsed_ns == 0 else committed * batch * 1_000_000_000 // elapsed_ns,
    }


def parse_sqlpp(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        m = LINE_RE.match(line)
        if m:
            out[m.group("mode")] = {
                "committed": int(m.group("committed")),
                "conflicts": int(m.group("conflicts")),
                "attempts": int(m.group("attempts")),
                "us": int(m.group("us")),
                "rate": int(m.group("rate")),
                "rows": int(m.group("rows")),
                "raw": line,
            }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--txns", type=int, default=300)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--sqlpp", default="/tmp/sqlpp")
    ap.add_argument("--busy-timeout", type=int, default=0,
                    help="SQLite busy_timeout in ms; 0 (default) retries BUSY immediately as in the recorded results")
    args = ap.parse_args()
    workers = max(1, min(16, args.workers))
    txns = max(1, args.txns)
    batch = max(1, args.batch)

    proc = subprocess.run(
        [args.sqlpp, "--bench-heavy", str(workers), str(txns), str(batch)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(f"sqlpp failed ({proc.returncode}):\n{proc.stderr}\n")
        return 1
    print(f"sqlpp --bench-heavy {workers} {txns} {batch}:")
    print(proc.stdout.strip())
    sqlpp = parse_sqlpp(proc.stdout)
    expected = ["batch_tables", "batch_shared", "batch_insert"]
    if sorted(sqlpp) != sorted(expected):
        sys.stderr.write("could not parse sqlpp heavy output\n")
        return 1

    tmpdir = tempfile.mkdtemp(prefix="sqlite3-heavy-")
    sqlite = {}
    try:
        for mode in expected:
            path = os.path.join(tmpdir, f"bench.{mode}.db")
            sqlite_setup(path, mode, workers, batch)
            sqlite[mode] = run_sqlite_phase(path, mode, workers, txns, batch, args.busy_timeout)
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(path + suffix)
                except FileNotFoundError:
                    pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\nsqlite3 WAL (synchronous=FULL, wal_autocheckpoint=0, busy_timeout={args.busy_timeout}, retry on BUSY):")
    for mode in expected:
        st = sqlite[mode]
        print(
            f"heavy_{mode}: {st['committed']} tx committed by {workers} workers "
            f"({txns} tx/worker x {batch} rows), conflicts={st['conflicts']} "
            f"attempts={st['attempts']} in {st['us']} us ({st['rate']} tx/s, "
            f"{st['rows']} row-writes/s)"
        )

    print("\nComparison:")
    print(
        f"{'phase':14} {'metric':14} {'Sqlite++':>12} {'SQLite3':>12} {'ratio':>10}"
    )
    for mode in expected:
        a = sqlpp[mode]
        b = sqlite[mode]
        ratio_tx = a["rate"] / b["rate"] if b["rate"] else 0.0
        ratio_rows = a["rows"] / b["rows"] if b["rows"] else 0.0
        print(f"{mode:14} {'tx/s':14} {a['rate']:12d} {b['rate']:12d} {ratio_tx:10.2f}x")
        print(f"{mode:14} {'row-writes/s':14} {a['rows']:12d} {b['rows']:12d} {ratio_rows:10.2f}x")
        print(
            f"{mode:14} {'conflicts':14} {a['conflicts']:12d} {b['conflicts']:12d}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
