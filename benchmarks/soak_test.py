#!/usr/bin/env python3
"""Multi-process durability soak test for Sqlite++.

Workers perform atomic balance transfers in explicit optimistic transactions
while the parent periodically checkpoints and SIGKILLs/respawns workers. The
final account count and balance sum must match the initial state exactly.

Usage:
  PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
    python3 benchmarks/soak_test.py --workers 8 --seconds 5 --accounts 16
"""
import argparse
import json
import os
import random
import shutil
import signal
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


def setup_db(db_path, accounts, initial):
    conn = sqlpp.connect(db_path, shared=True)
    try:
        conn.executescript(
            "CREATE TABLE accounts (id INTEGER PRIMARY KEY, balance INTEGER CHECK (balance >= 0));"
        )
        conn.begin()
        for i in range(1, accounts + 1):
            conn.execute("INSERT INTO accounts VALUES (?, ?)", (i, initial))
        conn.commit()
    finally:
        conn.close()


def worker_main(args):
    rng = random.Random(args.seed * 1009 + args.worker_id)
    deadline = args.end_time if args.end_time > 0 else time.monotonic() + args.seconds
    conn = sqlpp.connect(args.db, shared=True, lane_quota=args.lane_quota)
    committed = 0
    conflicts = 0
    errors = 0
    try:
        while time.monotonic() < deadline:
            a = rng.randrange(1, args.accounts + 1)
            b = rng.randrange(1, args.accounts + 1)
            if a == b:
                continue
            try:
                conn.begin()
                bal_a = conn.execute("SELECT balance FROM accounts WHERE id = ?", (a,)).fetchone()[0]
                if bal_a <= 0:
                    conn.rollback()
                    continue
                conn.execute("UPDATE accounts SET balance = balance - 1 WHERE id = ?", (a,))
                conn.execute("UPDATE accounts SET balance = balance + 1 WHERE id = ?", (b,))
                conn.commit()
                committed += 1
            except sqlpp.Error as exc:
                errors += 1
                code = getattr(exc, "code", 0)
                if code in (sqlpp.SQLPP_CONFLICT, sqlpp.SQLPP_BUSY, sqlpp.SQLPP_STALE):
                    conflicts += 1
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    # small deterministic backoff
                    time.sleep(rng.random() * 0.0005)
                elif code == sqlpp.SQLPP_SQL and ("CHECK" in str(exc) or "constraint" in str(exc).lower()):
                    # A concurrent transfer can temporarily make balance < 0
                    # only if our read was stale; conflicts normally prevent it.
                    conflicts += 1
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                else:
                    sys.stderr.write(f"worker {args.worker_id} unexpected error: {exc} (code={code})\n")
                    break
    finally:
        try:
            conn.close()
        except Exception:
            pass
    result = {
        "worker": args.worker_id,
        "committed": committed,
        "conflicts": conflicts,
        "errors": errors,
        "pid": os.getpid(),
    }
    with open(args.result, "w", encoding="utf-8") as f:
        json.dump(result, f)


def run_parent(args):
    tmpdir = tempfile.mkdtemp(prefix="sqlpp-soak-")
    db_path = os.path.join(tmpdir, "soak.db")
    initial = args.initial_balance
    procs = []
    result_files = []
    done = 0
    busy = 0

    def spawn(worker_id, end_time):
        result_path = os.path.join(tmpdir, f"w-{worker_id}-{len(result_files)}.json")
        result_files.append(result_path)
        cmd = [
            sys.executable, os.path.abspath(__file__), "--worker",
            "--db", db_path,
            "--worker-id", str(worker_id),
            "--seed", str(args.seed),
            "--accounts", str(args.accounts),
            "--seconds", str(args.seconds),
            "--end-time", str(end_time),
            "--lane-quota", str(args.lane_quota),
            "--result", result_path,
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = os.path.join(ROOT, "python") + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    try:
        setup_db(db_path, args.accounts, initial)
        ckpt_conn = sqlpp.connect(db_path, shared=True)
        start = time.monotonic()
        end = start + args.seconds
        next_id = 0
        for _ in range(args.workers):
            next_id += 1
            procs.append((next_id, spawn(next_id, end), start))
        last_kill = time.monotonic()
        last_ckpt = time.monotonic()
        kills = 0
        while time.monotonic() < end:
            now = time.monotonic()
            # Reap/replace workers killed earlier or that exited.
            alive = []
            for wid, p, born in procs:
                if p.poll() is not None:
                    p.wait()
                    if now < end - 0.2 and args.kill_every > 0:
                        next_id += 1
                        alive.append((next_id, spawn(next_id, end), now))
                else:
                    alive.append((wid, p, born))
            procs = alive
            if args.kill_every > 0 and now - last_kill >= args.kill_every:
                candidates = [x for x in procs if x[1].poll() is None]
                if candidates:
                    victim = random.Random(args.seed + kills).choice(candidates)
                    try:
                        victim[1].send_signal(signal.SIGKILL)
                    except Exception:
                        pass
                    kills += 1
                last_kill = now
            if now - last_ckpt >= args.checkpoint_every:
                try:
                    if ckpt_conn.checkpoint():
                        done += 1
                    else:
                        busy += 1
                except Exception:
                    busy += 1
                last_ckpt = now
            time.sleep(0.02)
        # Stop respawning; let remaining workers finish naturally by deadline.
        for wid, p, born in procs:
            try:
                rem = max(0.0, end - time.monotonic()) + 1.0
                p.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            if p.stderr is not None:
                err = p.stderr.read()
                if err.strip():
                    sys.stderr.write(err)
        try:
            if ckpt_conn.checkpoint():
                done += 1
            else:
                busy += 1
        except Exception:
            busy += 1
        ckpt_conn.close()

        # Reopen and verify invariant + storage integrity/checksum on open.
        vconn = sqlpp.connect(db_path, shared=True)
        try:
            n = vconn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            total = vconn.execute("SELECT SUM(balance) FROM accounts").fetchone()[0]
            mn = vconn.execute("SELECT MIN(balance) FROM accounts").fetchone()[0]
        finally:
            vconn.close()
        expected = args.accounts * initial
        if n != args.accounts or total != expected or mn < 0:
            sys.stderr.write(
                f"INVARIANT FAILED: rows={n} expected_rows={args.accounts} "
                f"sum={total} expected_sum={expected} min={mn}\n"
            )
            return 1
        committed = 0
        conflicts = 0
        for path in result_files:
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        r = json.load(f)
                    committed += int(r.get("committed", 0))
                    conflicts += int(r.get("conflicts", 0))
                except Exception:
                    pass
        print(
            f"soak ok: workers={args.workers} seconds={args.seconds} "
            f"committed={committed} conflicts={conflicts} kills={kills} "
            f"checkpoints_done={done} checkpoints_busy={busy} "
            f"rows={n} sum={total} min={mn}"
        )
        return 0
    finally:
        for _, p, _ in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
                p.wait()
        shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--accounts", type=int, default=16)
    ap.add_argument("--initial-balance", type=int, default=1000)
    ap.add_argument("--kill-every", type=float, default=0.5)
    ap.add_argument("--checkpoint-every", type=float, default=0.1)
    ap.add_argument("--lane-quota", type=int, default=256 * 1024)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--worker-id", type=int, default=0)
    ap.add_argument("--db", default="")
    ap.add_argument("--result", default="")
    ap.add_argument("--end-time", type=float, default=0.0)
    args = ap.parse_args()
    if args.worker:
        if sqlpp is None:
            sys.stderr.write("sqlpp Python driver import failed\n")
            return 1
        worker_main(args)
        return 0
    if sqlpp is None:
        sys.stderr.write("sqlpp Python driver import failed (set SQLPP_LIBRARY/PYTHONPATH)\n")
        return 1
    return run_parent(args)


if __name__ == "__main__":
    raise SystemExit(main())
