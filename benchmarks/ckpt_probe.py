#!/usr/bin/env python3
"""Checkpoint cost versus database size for Sqlite++.

Grows one table in batches and times an explicit checkpoint after every second
batch, so the output shows whether checkpoint time tracks the database size or
only the pages changed since the previous checkpoint.

Usage:
  python3 benchmarks/ckpt_probe.py [--batches 10] [--batch 20000] [--dir DIR]
                                 [--row-bytes 190]

On tmpfs the sync calls are nearly free, so the numbers isolate the CPU and
syscall work of the checkpoint itself.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "python"))

import sqlpp  # noqa: E402

SIDE_SUFFIXES = ("", "-wal", "-lock", "-snaps", "-sum", "-idx", "-alloc", "-lanes", "-shm", "-meta")


def remove_db(path: str) -> None:
    for suffix in SIDE_SUFFIXES:
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--batches", type=int, default=10)
    ap.add_argument("--batch", type=int, default=20000, help="rows per batch")
    ap.add_argument("--row-bytes", type=int, default=190, help="padding bytes per row")
    ap.add_argument("--dir", default="", help="directory for the temporary database (default /dev/shm)")
    args = ap.parse_args()

    directory = args.dir or ("/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else "/tmp")
    path = os.path.join(directory, "sqlpp-ckpt-probe.db")
    remove_db(path)
    c = sqlpp.connect(path, lane_quota=0)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT NOT NULL, b INTEGER NOT NULL)")
    row = "x" * args.row_bytes
    total = 0
    print(f"ckpt_probe: batches={args.batches} batch={args.batch} row_bytes={args.row_bytes} dir={directory}")
    for step in range(1, args.batches + 1):
        c.begin()
        for _ in range(args.batch):
            total += 1
            c.execute("INSERT INTO t VALUES (?, ?, ?)", (total, row, total))
        c.commit()
        if step % 2 == 0:
            main_mb = os.path.getsize(path) / 1e6
            wal_mb = os.path.getsize(path + "-wal") / 1e6
            t0 = time.perf_counter()
            c.checkpoint()
            ms = (time.perf_counter() - t0) * 1000
            print(f"  rows={total:8d} main={main_mb:8.1f}MB wal_before={wal_mb:7.1f}MB checkpoint={ms:8.1f} ms")
    c.close()
    remove_db(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
