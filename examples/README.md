# First real experiment (non-production)

Build the CLI first:

```sh
blood build sqlpp.main -o sqlpp
```

## 1) Script walkthrough

```sh
rm -f demo.db demo.db-*
./sqlpp demo.db < examples/demo.sql
```

The script creates constrained tables, bulk inserts, builds single/composite/unique indexes,
moves an `INTEGER PRIMARY KEY`, runs LEFT JOIN + GROUP BY + ORDER BY, TEXT index ranges,
composite equality, a derived-table join, an IN subquery, UPDATE/DELETE and VACUUM.

## 2) Interactive REPL walkthrough (dump / backup / restore)

```sh
rm -f notes.db notes.db-* demo_dump.sql demo_backup.db
./sqlpp --repl notes.db < examples/repl_demo.txt
```

The script uses SQL inside the REPL, then `.tables`, `.schema`, `.dump`, `.backup`,
`.checkpoint`, `.restore` and `.quit`. In a terminal just run `./sqlpp notes.db` and copy the
SQL/dot lines interactively.

## 3) Built-in benchmark

```sh
./sqlpp --bench
```

It runs a fresh temporary database through bulk insert, IPK point selects, TEXT index equality and
ranges, composite equality, auto-commit updates, JOIN/GROUP BY aggregates, a subquery/derived
aggregate and DELETE/VACUUM, printing `ops in us (ops/s)` per stage.

Expect this to be a small single-process prototype measurement, not a SQLite parity benchmark.
See [`../BENCHMARKS.md`](../BENCHMARKS.md) for complete methodology, scaling results and the SQLite3 comparison.
Good next experiments: run the same workload with 1k-10k rows, try two CLI writers on different
tables, and inspect `VACUUM`/`.checkpoint` sizes.

## 4) Compare multi-writer benchmark with SQLite3 WAL

Build the CLI first, then run the same `disjoint`/`ranges`/`hot` phases against
SQLite3 (Python stdlib `sqlite3`, WAL mode, `synchronous=FULL`,
`wal_autocheckpoint=0`, `busy_timeout=0`, retry on `SQLITE_BUSY`):

```sh
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
/tmp/sqlpp --bench-scaling 300
```

Both harnesses fork/spawn N worker processes, run explicit transactions with
constant parameterized SQL (`?` placeholders, values bound per transaction),
and report aggregated committed transactions, conflicts (SQLITE_BUSY retries
for SQLite3), attempts, wall time and tx/s. Temp databases are deleted
automatically. Wall time includes worker process startup/reap.

Observed on the current 16×2000 run (M4za, tmpfs, 12 cores):
- `disjoint`: SQLite++ **27,810** tx/s (0 conflicts) vs SQLite3 26,265 tx/s (476,139 busy retries) — Sqlite++ now leads by ~6%.
- `ranges`: SQLite++ **26,668** tx/s (0 conflicts) vs SQLite3 25,459 tx/s (Sqlite++ ~5% ahead).
- `hot`: SQLite++ 23,814 tx/s (0 conflicts; Snapshot leaf merge handles disjoint rows sharing one leaf) vs SQLite3 24,772 tx/s (Sqlite++ ~4% behind).
- Scaling still peaks below single-worker throughput at 8–16 processes due the shared flock queue (see `--bench-scaling`); further work needs a true shared-memory/futex lock or WAL lanes.

## 5) Realistic read-modify-write app test vs SQLite3 WAL

```sh
# 8 worker processes, 50 transactions each, 2 ms think time inside transaction
/tmp/sqlpp --bench-app 8 50 2000
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
```

Each worker owns one row in `app_accounts`, does SELECT → sleep think time →
UPDATE balance+1 → COMMIT, and verifies no lost updates. SQLite3 uses WAL best
practice (`BEGIN IMMEDIATE`, `busy_timeout=5000`, `synchronous=FULL`,
`wal_autocheckpoint=0`).

Observed `8 × 50 × 2000 µs`:
- Sqlite++: 400 tx in 110.5 ms, 3,619 tx/s, avg 2,169 µs, max 2,903 µs, 0 conflicts.
- SQLite3 WAL: 400 tx in 1,357.6 ms, 294 tx/s, avg 13,888 µs, max 1,232,678 µs, 0 busy/conflicts.
- Sqlite++ ~12.3× throughput and ~6.4× lower average latency; all balances verified exactly.

`16 × 100 × 1000 µs` gives Sqlite++ 12,722 tx/s vs SQLite3 598 tx/s (~21.3×).
This workload intentionally holds think time inside the transaction: SQLite3's
single write lock serializes the whole transaction, while Sqlite++ overlaps
work and merges disjoint rows sharing a leaf. For short no-think transactions,
see the comparison in `examples/compare_sqlite3.py`.

## 6) Heavy batched write test vs SQLite3 WAL

```sh
/tmp/sqlpp --bench-heavy 16 300 32
python3 examples/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
```

Each transaction writes 32 rows in 3 phases (`batch_tables`: own table update; `batch_shared`: own range update in one shared table; `batch_insert`: 32 inserts into own table). Fresh `16×300×32` results:
M4ze fresh results (`16×300×32`):
- `batch_tables`: Sqlite++ 26,791 tx/s (~857k row-writes/s, 0 conflicts) vs SQLite3 28,983 (927k row-writes/s, 65k busy) → 0.92× (run variance ±5-10%).
- `batch_shared`: 20,622 tx/s (~660k rows/s, 0 conflicts) vs SQLite3 24,738 (~792k rows/s, 92k busy) → 0.83×.
- `batch_insert`: 12,722 tx/s (~407k rows/s, 22 conflicts) vs SQLite3 9,880 (~316k row-writes/s, 294k busy) → **1.29× ahead**.

M4zh fresh results (`16×300×32`):
- `batch_tables`: 26,162 tx/s (~837k row-writes/s, 0 conflicts) vs SQLite3 28,982 (~927k, 68k busy) → 0.90× (run variance).
- `batch_shared`: 21,529 tx/s (~689k rows/s, 0 conflicts) vs SQLite3 23,896 (~765k, 88k busy) → 0.90×.
- `batch_insert`: 10,500 tx/s (~336k rows/s, **0 conflicts**) vs SQLite3 10,040 (~321k, 299k busy) → **1.05× ahead**.
- Short 1-row `16×2000`: disjoint 1.02×, ranges 1.10×, hot 1.01× vs SQLite3, all 0 conflicts.

Also see `examples/differential_test.py` for randomized SQL differential checks against SQLite3 (seeds 1/42/7 matched 44 statements each).

## 7) Differential SQL check

```sh
python3 examples/differential_test.py --seed 42 --sqlpp /tmp/sqlpp
```

Generates deterministic random rows/WHERE expressions and compares 44 SQL statements against SQLite3 (observed seeds 1/42/7 matched; AVG integer-division difference is documented and excluded). `.restore` builds into a temporary DB first, so failed restores do not drop existing tables.

M4zi: table and secondary-index roots both use per-object `TMET` metadata pages; concurrent inserts causing root splits on separate tables/indexes commit with 0 conflicts (91 tests passing).

## 8) Minimal C API

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o libsqlpp.so
cc -Iinclude examples/c_api_example.c + c_api_state_example.c -L. -lsqlpp -Wl,-rpath,. -o c_api_example
./c_api_example
```

`sqlpp_query(db_path, sql, out)` returns TSV bytes written (>=0), `-1` on error, or `-(needed+2)` when the output buffer is too small. Observe it is a one-shot embedded call API (no persistent handle yet).

M4zk: SimFs active-write shared-mode crash/EIO fault tests (93 tests passing).

- `web/`: FastAPI + Express samples, k6 load scripts and `loadtest.py` runner (checkpoint during load, balance conservation, backup/restore verification).
