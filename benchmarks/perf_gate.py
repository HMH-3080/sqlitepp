#!/usr/bin/env python3
"""Performance and correctness gate for Sqlite++ (stdlib only).

Runs benchmarks/real_workload_bench.py in a fresh temporary directory and fails if:
  * the benchmark exits non-zero,
  * Sqlite++ or SQLite3 invariants fail,
  * any worker reports failures,
  * final tables differ between engines, or
  * Sqlite++ throughput drops below --min-rate.

--min-rate rationale: GitHub-hosted runners are shared and noisy, so this is a
catastrophic-regression and invariant guard, NOT a tight performance benchmark.
Calibrated from the steady-state CI run: on ubuntu-latest with the default
workload (4 workers x 5000 requests = 20,000 requests, 20 warmup), Sqlite++
measured ~1,900 req/s. The 600 req/s floor is ~31% of that observed CI rate,
so a 3-4x catastrophic slowdown fails while ordinary shared-runner variance
passes. Re-calibrate if the workload or CI hardware changes.

Usage:
  PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
    python3 benchmarks/perf_gate.py --min-rate 600
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks", "real_workload_bench.py")


def default_dir() -> str:
    shm = "/dev/shm"
    try:
        if os.path.isdir(shm) and os.access(shm, os.W_OK):
            free = shutil.disk_usage(shm).free
            # Probe actual writability as well as free space (> 64 MiB).
            if free > 64 * 1024 * 1024:
                probe = tempfile.mkdtemp(prefix="sqlpp-shm-probe-", dir=shm)
                os.rmdir(probe)
                return shm
    except OSError:
        pass
    return tempfile.gettempdir()


def main() -> int:
    ap = argparse.ArgumentParser(description="Sqlite++ performance and invariant gate")
    ap.add_argument("--dir", default=default_dir(), help="base directory for the temporary benchmark data")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--requests", type=int, default=5000)
    ap.add_argument("--warmup", type=int, default=20)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--min-rate", type=float, default=600.0, help="minimum acceptable Sqlite++ requests/second")
    args = ap.parse_args()

    base = args.dir if args.dir else default_dir()
    try:
        os.makedirs(base, exist_ok=True)
        gate_dir = tempfile.mkdtemp(prefix="sqlpp-perf-gate-", dir=base)
    except OSError as exc:
        print(f"perf_gate: FAIL cannot create temp dir in {base}: {exc}")
        return 1
    json_path = os.path.join(gate_dir, "result.json")
    cmd = [
        sys.executable, BENCH,
        "--workers", str(args.workers),
        "--requests", str(args.requests),
        "--warmup", str(args.warmup),
        "--seed", str(args.seed),
        "--repeat", str(args.repeat),
        "--dir", gate_dir,
        "--json-out", json_path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            print(f"perf_gate: FAIL benchmark exited {proc.returncode}")
            if proc.stdout:
                sys.stderr.write(proc.stdout)
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            return 1
        try:
            with open(json_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            print(f"perf_gate: FAIL missing or invalid benchmark JSON: {exc}")
            return 1
        sqlpp = data.get("sqlpp", {})
        sqlite = data.get("sqlite", {})
        failures = int(data.get("failures", 0))
        cross = data.get("cross_engine", {})
        rate = float(sqlpp.get("rate", 0))
        reasons = []
        if sqlpp.get("ok") is not True:
            reasons.append("sqlpp invariant failed")
        if sqlite.get("ok") is not True:
            reasons.append("sqlite invariant failed")
        if failures != 0:
            reasons.append(f"{failures} worker failures")
        if cross.get("ok") is not True:
            reasons.append(f"cross-engine mismatch: {cross.get('detail', 'unknown')}")
        if rate < args.min_rate:
            reasons.append(f"sqlpp rate {rate:.0f} req/s < min-rate {args.min_rate:.0f}")
        if reasons:
            print(f"perf_gate: FAIL ({'; '.join(reasons)})")
            return 1
        print(
            f"perf_gate: PASS sqlpp={rate:.0f} req/s (min {args.min_rate:.0f}) "
            f"sqlite={float(sqlite.get('rate', 0)):.0f} req/s "
            f"read p50/p95={sqlpp.get('read_p50_ms', 0):.2f}/{sqlpp.get('read_p95_ms', 0):.2f}ms "
            f"write p50/p95={sqlpp.get('write_p50_ms', 0):.2f}/{sqlpp.get('write_p95_ms', 0):.2f}ms "
            f"workers={args.workers} requests={args.workers * args.requests} dir={base}"
        )
        return 0
    finally:
        shutil.rmtree(gate_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
