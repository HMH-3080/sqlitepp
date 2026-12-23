#!/usr/bin/env python3
"""Start a sample web app, run its k6 load test, and verify consistency + backup.

Examples:
  # FastAPI (needs fastapi/uvicorn installed in that interpreter)
  python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python --vus 16 --duration 5s

  # Express (requires node/build/sqlpp.node from node/build.sh and npm install in examples/web/express)
  python3 examples/web/loadtest.py --app express --vus 16 --duration 5s
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "examples" / "web"


def cleanup_db(path: str) -> None:
    for f in glob.glob(path + "*"):
        try:
            os.remove(f)
        except OSError:
            pass
    for f in glob.glob(path + ".bak*"):
        try:
            os.remove(f)
        except OSError:
            pass


def preseed_db(backend: str, db_path: str, accounts: int) -> None:
    """Create schema + seed accounts/users once before app workers start (avoids N-worker seed races)."""
    schema = [
        "CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
        "CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, balance INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL)",
    ]
    if backend == "sqlite":
        import sqlite3
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
            for stmt in schema:
                conn.execute(stmt)
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("INSERT OR IGNORE INTO users VALUES (?, ?)", [(i, f"user{i}") for i in range(1, accounts + 1)])
            conn.executemany("INSERT OR IGNORE INTO accounts VALUES (?, ?, ?)", [(i, i, 1_000_000) for i in range(1, accounts + 1)])
            conn.execute("COMMIT")
        finally:
            conn.close()
    else:
        sys.path.insert(0, str(ROOT / "python"))
        os.environ.setdefault("SQLPP_LIBRARY", "/tmp/libsqlpp.so")
        import sqlpp
        conn = sqlpp.connect(db_path, shared=True)
        try:
            for stmt in schema:
                try:
                    conn.execute(stmt)
                except sqlpp.Error:
                    pass
            conn.begin()
            conn.executemany("INSERT INTO users VALUES (?, ?)", [(i, f"user{i}") for i in range(1, accounts + 1)])
            conn.executemany("INSERT INTO accounts VALUES (?, ?, ?)", [(i, i, 1_000_000) for i in range(1, accounts + 1)])
            conn.commit()
        finally:
            conn.close()


def http_json(method: str, url: str, body: dict | None = None, timeout: float = 15.0):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def wait_health(base: str, proc: subprocess.Popen, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"app exited early with code {proc.returncode}")
        try:
            code, data = http_json("GET", base + "/health", timeout=2)
            if code == 200:
                return data
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.2)
    raise RuntimeError(f"app did not become healthy: {last}")


def stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=5)


def verify_backup_sqlpp(backup_path: str, expected: dict, restored_path: str) -> None:
    sys.path.insert(0, str(ROOT / "python"))
    import sqlpp  # noqa: PLC0415

    # Copy main + checksum sidecar to a fresh path (binary backup/restore shape)
    shutil.copyfile(backup_path, restored_path)
    if os.path.exists(backup_path + "-sum"):
        shutil.copyfile(backup_path + "-sum", restored_path + "-sum")
    try:
        conn = sqlpp.connect(restored_path, shared=True)
        try:
            row = conn.execute("SELECT SUM(balance), COUNT(*) FROM accounts").fetchone()
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        finally:
            conn.close()
        assert row[0] == expected["total_balance"], (row[0], expected)
        assert row[1] == expected["accounts"]
        assert users == expected["users"]
        assert orders == expected["orders"]
    finally:
        cleanup_db(restored_path)


def verify_backup_sqlite(backup_path: str, expected: dict, restored_path: str) -> None:
    import sqlite3  # noqa: PLC0415

    shutil.copyfile(backup_path, restored_path)
    try:
        conn = sqlite3.connect(restored_path)
        try:
            row = conn.execute("SELECT SUM(balance), COUNT(*) FROM accounts").fetchone()
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        finally:
            conn.close()
        assert row[0] == expected["total_balance"], (row[0], expected)
        assert row[1] == expected["accounts"]
        assert users == expected["users"]
        assert orders == expected["orders"]
    finally:
        cleanup_db(restored_path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", choices=["fastapi", "express", "fastapi-sqlite", "express-sqlite", "fastapi_sqlite", "express_sqlite"], required=True)
    ap.add_argument("--vus", type=int, default=16)
    ap.add_argument("--duration", default="5s")
    ap.add_argument("--accounts", type=int, default=16)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--python", default=sys.executable, help="interpreter with fastapi/uvicorn for FastAPI app")
    ap.add_argument("--k6", default=os.environ.get("K6", "k6"))
    ap.add_argument("--mix", choices=["mixed", "transfers", "writes", "orders", "reads"], default="mixed")
    ap.add_argument("--dir", default="/tmp", help="directory for temporary DB/backup/log files (use NVMe path for real-disk tests)")
    ap.add_argument("--keep", action="store_true", help="keep DB/backup files")
    args = ap.parse_args()

    app_name = args.app.replace("_", "-")
    base_app, backend = (app_name.split("-")[0], "sqlite") if app_name.endswith("-sqlite") else (app_name, "sqlpp")
    default_port = {"fastapi": 18081, "express": 18082, "fastapi-sqlite": 18091, "express-sqlite": 18092}[app_name]
    port = args.port or default_port
    base = f"http://127.0.0.1:{port}"
    work_dir = args.dir
    os.makedirs(work_dir, exist_ok=True)
    db_path = os.path.join(work_dir, f"{backend}_web_{app_name}_{os.getpid()}.db")
    backup_path = db_path + ".bak"
    restored_path = db_path + ".restored.db"
    cleanup_db(db_path)
    preseed_db(backend, db_path, args.accounts)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "python") + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    lib = env.get("SQLPP_LIBRARY", "/tmp/libsqlpp.so")
    env["SQLPP_LIBRARY"] = lib
    libdir = str(Path(lib).resolve().parent)
    env["LD_LIBRARY_PATH"] = libdir + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    if base_app == "express":
        env["NODE_PATH"] = str(WEB / "express" / "node_modules") + (":" + env["NODE_PATH"] if env.get("NODE_PATH") else "")
    if backend == "sqlite":
        env["SQLITE_DB_PATH"] = db_path
        env["SQLITE_BACKUP_PATH"] = backup_path
        env["SQLITE_SEED_COUNT"] = str(args.accounts)
    else:
        env["SQLPP_DB_PATH"] = db_path
        env["SQLPP_BACKUP_PATH"] = backup_path
        env["SQLPP_SEED_COUNT"] = str(args.accounts)

    if base_app == "fastapi":
        cmd = [
            args.python, "-m", "uvicorn", "app:app",
            "--host", "127.0.0.1", "--port", str(port), "--workers", str(args.workers),
        ]
        cwd = WEB / ("fastapi_sqlite" if backend == "sqlite" else "fastapi")
    else:
        cmd = ["node", "app.js"]
        env["PORT"] = str(port)
        env["WEB_CONCURRENCY"] = str(args.workers)
        cwd = WEB / ("express_sqlite" if backend == "sqlite" else "express")

    log_path = os.path.join(work_dir, f"{backend}_web_{app_name}_{os.getpid()}.log")
    log = open(log_path, "w")
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    k6_proc = None
    try:
        health = wait_health(base, proc)
        code, before = http_json("GET", base + "/admin/summary")
        if code != 200:
            raise RuntimeError(f"initial summary failed: {code} {before}")
        print(f"app={app_name} backend={backend} workers={args.workers} vus={args.vus} duration={args.duration} mix={args.mix} accounts={args.accounts} health={health} initial={before}")

        k6_cmd = [
            args.k6, "run", "--quiet",
            "-e", f"BASE_URL={base}",
            "-e", f"VUS={args.vus}",
            "-e", f"DURATION={args.duration}",
            "-e", f"ACCOUNTS={args.accounts}",
            "-e", f"MIX={args.mix}",
            str(WEB / "k6" / f"{base_app}.js"),
        ]
        k6_proc = subprocess.Popen(k6_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        # Exercise online checkpoint while k6 traffic is in flight.
        time.sleep(0.8)
        if k6_proc.poll() is None:
            ck_code, ck_body = http_json("POST", base + "/admin/checkpoint", {}, timeout=15)
            print(f"checkpoint_during_load: status={ck_code} body={ck_body}")

        k6_out, _ = k6_proc.communicate(timeout=180)
        print(k6_out.strip())
        if k6_proc.returncode == 99:
            print("k6_thresholds_crossed: continuing with consistency verification (see metrics above)")
        elif k6_proc.returncode != 0:
            raise RuntimeError(f"k6 failed with code {k6_proc.returncode}")

        code, after = http_json("GET", base + "/admin/summary")
        if code != 200:
            raise RuntimeError(f"summary after load failed: {code} {after}")
        print(f"summary_after={after}")
        if after["total_balance"] != before["total_balance"]:
            raise RuntimeError(f"balance conservation failed: {before} -> {after}")
        if after["accounts"] != args.accounts:
            raise RuntimeError(f"account count changed unexpectedly: {before} -> {after}")
        after_clean = dict(after)
        # Clean checkpoint after load, then binary backup + restore verification.
        code, ck2 = http_json("POST", base + "/admin/checkpoint", {})
        print(f"checkpoint_after_load: status={code} body={ck2}")
        code, bak = http_json("POST", base + "/admin/backup", {"path": backup_path})
        print(f"backup: status={code} body={bak}")
        if code != 200:
            raise RuntimeError(f"backup failed: {code} {bak}")
        if not os.path.exists(backup_path):
            raise RuntimeError("backup file missing")
        # Compare backup summary with live summary; backup excludes in-flight tx
        # because load stopped, so counts must match the post-load state.
        if backend == "sqlite":
            verify_backup_sqlite(backup_path, after_clean, restored_path)
        else:
            verify_backup_sqlpp(backup_path, after_clean, restored_path)
        print(f"PASS: {backend} load + balance conservation + checkpoint + backup + restore verification")
        return 0
    finally:
        if k6_proc is not None and k6_proc.poll() is None:
            k6_proc.kill()
        stop_proc(proc)
        log.close()
        if not args.keep:
            cleanup_db(db_path)
            try:
                os.remove(log_path)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
