#!/usr/bin/env python3
"""Compare the Sqlite++ multi-writer benchmark with SQLite3 in WAL mode.

Usage:
    python3 benchmarks/compare_sqlite3.py [--workers N] [--txns T] [--sqlpp PATH]

For each phase (disjoint, ranges, hot) it runs the same schema, seed rows and
prepared/parameterized `UPDATE ... SET val = ? WHERE id = ?` explicit
transactions (SQL text constant per worker; values bound as parameters) using:
  * `sqlpp --bench-writers N T` (cross-process optimistic writers), and
  * N forked Python processes using sqlite3 in WAL mode
    (`synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0`, retry on
    SQLITE_BUSY).

Temp databases are removed afterwards. Wall times include worker process
startup/reap in both harnesses; no checkpoints run during worker phases.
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
    r"^multiwriter_(?P<mode>\w+): (?P<committed>\d+) tx committed by "
    r"(?P<workers>\d+) workers \((?P<txns>\d+) tx/worker\), "
    r"conflicts=(?P<conflicts>\d+) attempts=(?P<attempts>\d+) in "
    r"(?P<us>\d+) us \((?P<rate>\d+) tx/s\)$"
)


def remove_db(path):
    for suffix in ("", "-wal", "-shm", "-journal", "-idx", "-alloc", "-lanes", "-sum", "-snaps", "-lock"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


def sqlite_setup(path, mode, workers, txns):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    if mode == "disjoint":
        for w in range(1, workers + 1):
            conn.execute(
                f"CREATE TABLE bench_mw_w{w} (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
            )
            conn.execute(f"INSERT INTO bench_mw_w{w} VALUES (1, 0)")
    elif mode == "ranges":
        conn.execute(
            "CREATE TABLE bench_mw_shared (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
        )
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO bench_mw_shared VALUES (?, 0)",
            ((i,) for i in range(1, workers * txns + 1)),
        )
        conn.execute("COMMIT")
    else:
        conn.execute(
            "CREATE TABLE bench_mw_hot (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)"
        )
        conn.execute("BEGIN")
        conn.executemany(
            "INSERT INTO bench_mw_hot VALUES (?, 0)",
            ((i,) for i in range(1, workers + 1)),
        )
        conn.execute("COMMIT")
    conn.close()


def sqlite_worker(path, mode, worker_id, txns, send_conn, busy_timeout=0):
    try:
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout)}")
        t0 = time.perf_counter_ns()
        conflicts = 0
        attempts = 0
        done = 0
        if mode == "disjoint":
            sql = f"UPDATE bench_mw_w{worker_id + 1} SET val = ? WHERE id = 1"
        elif mode == "ranges":
            sql = "UPDATE bench_mw_shared SET val = ? WHERE id = ?"
        else:
            sql = "UPDATE bench_mw_hot SET val = ? WHERE id = ?"
        while done < txns:
            tx_index = done + 1
            if mode == "disjoint":
                params = (tx_index,)
            elif mode == "ranges":
                params = (tx_index, worker_id * txns + tx_index)
            else:
                params = (tx_index, worker_id + 1)
            attempts += 1
            try:
                conn.execute("BEGIN")
                cur = conn.execute(sql, params)
                if cur.rowcount != 1:
                    raise RuntimeError(f"worker update affected {cur.rowcount} rows")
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
    except BaseException as exc:  # noqa: BLE001 - report worker failures to parent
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


def running_sqlite_phase(path, mode, workers, txns, busy_timeout=0):
    ctx = mp.get_context("fork")
    recvs = []
    sends = []
    procs = []
    for wid in range(workers):
        recv, send = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=sqlite_worker, args=(path, mode, wid, txns, send, busy_timeout))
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
        if isinstance(item[0], str) and item[0] == "error":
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
        "workers": workers,
        "txns": txns,
        "conflicts": conflicts,
        "attempts": attempts,
        "us": elapsed_ns // 1000,
        "rate": 0 if elapsed_ns == 0 else committed * 1_000_000_000 // elapsed_ns,
    }


def parse_sqlpp(lines):
    out = {}
    for line in lines.splitlines():
        m = LINE_RE.match(line.strip())
        if m:
            out[m.group("mode")] = {
                "mode": m.group("mode"),
                "committed": int(m.group("committed")),
                "workers": int(m.group("workers")),
                "txns": int(m.group("txns")),
                "conflicts": int(m.group("conflicts")),
                "attempts": int(m.group("attempts")),
                "us": int(m.group("us")),
                "rate": int(m.group("rate")),
                "raw": line.strip(),
            }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--txns", type=int, default=2000)
    ap.add_argument("--sqlpp", default="/tmp/sqlpp")
    ap.add_argument("--busy-timeout", type=int, default=0,
                    help="SQLite busy_timeout in ms; 0 (default) retries BUSY immediately as in the recorded results")
    args = ap.parse_args()
    workers = max(1, min(16, args.workers))
    txns = max(1, args.txns)

    sqlpp_cmd = [args.sqlpp, "--bench-writers", str(workers), str(txns)]
    proc = subprocess.run(sqlpp_cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        sys.stderr.write(f"sqlpp failed ({proc.returncode}):\n{proc.stderr}\n")
        return 1
    print(f"sqlpp --bench-writers {workers} {txns}:")
    print(proc.stdout.strip())
    sqlpp_stats = parse_sqlpp(proc.stdout)
    if sorted(sqlpp_stats) != ["disjoint", "hot", "ranges"]:
        sys.stderr.write("could not parse sqlpp benchmark output\n")
        return 1

    root = tempfile.mkdtemp(prefix="sqlite3-bench-")
    sqlite_stats = {}
    try:
        for mode in ("disjoint", "ranges", "hot"):
            path = os.path.join(root, f"bench.{mode}.db")
            sqlite_setup(path, mode, workers, txns)
            sqlite_stats[mode] = running_sqlite_phase(path, mode, workers, txns, args.busy_timeout)
            remove_db(path)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\nsqlite3 WAL (synchronous=FULL, wal_autocheckpoint=0, busy_timeout={args.busy_timeout}, retry on BUSY):")
    for mode in ("disjoint", "ranges", "hot"):
        st = sqlite_stats[mode]
        print(
            f"sqlite3_{mode}: {st['committed']} tx committed by {workers} workers "
            f"({txns} tx/worker), conflicts={st['conflicts']} attempts={st['attempts']} "
            f"in {st['us']} us ({st['rate']} tx/s)"
        )

    print("\nComparison:")
    print(f"{'phase':10} {'sqlpp tx/s':>12} {'sqlite3 tx/s':>13} {'sqlpp/sqlite3':>14} {'sqlpp conflicts':>15} {'sqlite3 busy':>13}")
    for mode in ("disjoint", "ranges", "hot"):
        a = sqlpp_stats[mode]
        b = sqlite_stats[mode]
        ratio = (a["rate"] / b["rate"]) if b["rate"] else 0.0
        print(
            f"{mode:10} {a['rate']:12d} {b['rate']:13d} {ratio:14.2f} "
            f"{a['conflicts']:15d} {b['conflicts']:13d}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
