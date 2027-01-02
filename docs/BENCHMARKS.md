# Sqlite++ Benchmarks — Methodology and Results

This document records the built-in benchmarks, the cross-process multi-writer
benchmark and scaling mode, and the SQLite3 comparison harness, with exact
commands, workload details, raw outputs observed on the development machine,
and their limitations.

Snapshot date: **2026-12-27** (historical sections retain their original run
dates)
Environment: Linux `7.2.5-3-omarchy`, 12 logical cores, 13 GiB RAM, `/tmp` tmpfs
(~6.3 GiB free), Blood 0.0.20, Python 3.14.7 with SQLite **3.53.4**.
Latest optimization state: Pass 5 phases 1–2 — lock-free snapshot registry and
read/begin fast path, shortened commit hull (shm commit ring + seqlock frontier,
prebuilt WAL batches, deferred WAL-index writes), adaptive lane/WAL-direct
staging, explicit group WAL commit batching, persistent LRU page cache and
split/online checkpoint.

## 1. Environment and build

```sh
blood build sqlpp.main -o /tmp/sqlpp
blood check
blood lint
blood test
```

Verification at this snapshot: `blood check` ok, `blood lint` **0
findings**, **151 Blood tests + 44 driver tests passing** (23 Python, 10 Node,
11 Go), differential 85 statements × 4 seeds, soak and perf gate green. All benchmark databases are temporary and
removed before/after phases.

## 2. Quick command reference

```sh
# Single-process built-in workload (400 rows, 10 stages)
/tmp/sqlpp --bench

# Heavy batched write benchmark (16 workers x 300 tx x 32 rows per tx)
/tmp/sqlpp --bench-heavy 16 300 32
python3 benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp

# Cross-process optimistic multi-writer benchmark:
#   sqlpp --bench-writers [WORKERS] [TXNS]
#   WORKERS default 4 (clamped 1..16), TXNS default 50
/tmp/sqlpp --bench-writers 4 50
/tmp/sqlpp --bench-writers 16 2000

# Disjoint scaling sweep over 1, 2, 4, 8, 16 worker processes (TXNS default 500)
/tmp/sqlpp --bench-scaling 300

# Realistic read-modify-write app test (think time inside transaction):
/tmp/sqlpp --bench-app 8 50 2000
/tmp/sqlpp --bench-profile 1 500
/tmp/sqlpp --bench-profile 16 300
/tmp/sqlpp --bench-heavy 16 300 32
python3 benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
python3 benchmarks/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp

# Compare the same short multi-writer phases against SQLite3 WAL
# (--busy-timeout MS changes only SQLite's busy_timeout; 0 = recorded behavior)
python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp

# Multi-writer workloads that do produce conflicts (16 workers x 300 tx):
#   ids / auto / indexed / queue / mixed (writers + point-select readers)
/tmp/sqlpp --bench-mw2 16 300
python3 benchmarks/mw_probe.py --workers 16 --txns 300   # conflicts per tx
python3 benchmarks/ckpt_probe.py                        # checkpoint time vs size
```

## 3. Single-process benchmark (`sqlpp --bench`)

Implemented in `bench.blood` (`run_benchmark` / `benchmark_report`). It opens a
fresh temp database `/tmp/sqlpp-bench-<pid>.db` with `Db.open`, runs a fixed
workload, prints integer microsecond timings, and removes db/WAL/lock/snaps/sum
files.

### Workload

Schema: 10 rows in `bench_groups(id INTEGER PRIMARY KEY, gname TEXT NOT NULL UNIQUE)`,
and `rows` rows (default 400) in
`bench_items(id INTEGER PRIMARY KEY, grp INTEGER NOT NULL, name TEXT NOT NULL, score INTEGER)`
with indexes on `name` and `(score, grp)`.

| Stage | Operations | What it measures |
|---|---:|---|
| `bulk_insert` | `rows` | One explicit snapshot transaction inserting `bench_items` rows |
| `ipk_point_select` | 200 | `SELECT score ... WHERE id = ?` via INTEGER PRIMARY KEY point lookup |
| `text_index_equality` | 200 | TEXT secondary-index equality on `name` |
| `text_index_range` | 50 | TEXT prefix-key range (`name >= 'item_10' AND name < 'item_20'`) with predicate recheck |
| `composite_index_equality` | 50 | Two-column composite index equality (`score = ? AND grp = ?`) |
| `auto_commit_update` | 100 | 100 single-row `UPDATE ... WHERE id = ?`, each auto-commit; uses in-place `btree_put` |
| `join_group_aggregate` | 5 | `JOIN bench_groups` + `GROUP BY` + `COUNT`/`SUM` + `ORDER BY` + `LIMIT` |
| `subquery_derived_aggregate` | 10 | `IN (SELECT ...)` + derived-table aggregate query |
| `delete_range` | `rows - rows/2` | Range `DELETE FROM bench_items WHERE id > half` |
| `vacuum` | 1 | Full database `VACUUM` rewrite/compaction |

Each stage is timed with `std.sys.Clock.now()` nanoseconds around its loop and
reported as `ops in us (ops/s)` with integer division.

### Observed output (400 rows, fresh run)

```text
bulk_insert: 400 ops in 6299 us (63502 ops/s)
ipk_point_select: 200 ops in 638 us (313456 ops/s)
text_index_equality: 200 ops in 992 us (201552 ops/s)
text_index_range: 50 ops in 6899 us (7247 ops/s)
composite_index_equality: 50 ops in 539 us (92639 ops/s)
auto_commit_update: 100 ops in 4832 us (20693 ops/s)
join_group_aggregate: 5 ops in 1742 us (2869 ops/s)
subquery_derived_aggregate: 10 ops in 1089 us (9181 ops/s)
delete_range: 200 ops in 4589 us (43576 ops/s)
vacuum: 1 ops in 586 us (1706 ops/s)
```

Interpretation/limits:
- 400-row synthetic workload; useful for stage-level regression/smoke checks,
  not SQLite parity.
- `auto_commit_update` improved with in-place `btree_put`/unchanged-index
  skipping and the persistent page cache (from ~9,689 ops/s in M4q to ~20,693
  ops/s after the Pass 4 read-path/cache passes; same host class).
- Each auto-commit statement opens/commits its own transaction, but the
  version-validated LRU page cache now persists across statements.
- TEXT range scans use 8-byte prefix buckets and recheck full strings.
- Timings depend on host `/tmp` filesystem (tmpfs here) and CPU scheduling; no
  medians over repetitions are calculated by the CLI.

## 4. Cross-process multi-writer benchmark (`sqlpp --bench-writers`)

Implemented in `bench.blood` (`multiwriter_report`, `mw_run_phase`,
`bench_worker_main`, `mw_worker_run`, `mw_setup`) plus `main.blood`. It uses real
OS processes and shared-mode locking/snapshot registry (`Db.open_shared`).

### Execution model

1. Parent creates a fresh DB at `/tmp/sqlpp-bench-writers-<pid>.db.<phase>`
   with `Db.open` and seeds schema/rows (untimed).
2. Parent builds one `std.sys.Command` per worker from
   `std.sys.Process.self_path()`:
   ```sh
   sqlpp --bench-worker <db-path> <mode> <worker-id> <txns>
   ```
3. Workers run concurrently through `std.sys.run_batch(cmds, workers)`.
4. Each worker opens `Db.open_shared(path)` and runs `txns` explicit snapshot
   transactions:
   - Prepare the `UPDATE` SQL **once** with `prepare_sql` (`?` placeholders).
   - Per attempt: pass `?` values to `SqlTx.exec_prepared`, which resolves them
     at runtime against the borrowed prepared AST (no per-transaction SQL
     parsing or AST clone), `Db.begin_tx(.Snapshot)` → `SqlTx.exec_prepared` (asserts
     `affected == 1`) → `Db.commit_tx`.
   - `.Conflict` increments `conflicts` and retries; `attempts` counts all
     attempts; `committed` is `txns` after all succeed. Workers retry with no
     backoff/sleep.
5. Worker prints `committed conflicts attempts elapsed_ns`; parent validates
   exit code 0, parses/sums stats, and measures parent wall time (includes
   worker spawn/reap + SQL execution/binding + shared locking + WAL commit;
   excludes schema setup/cleanup).
6. Parent removes `<path>`, `-wal`, `-lock`, `-snaps`, `-sum` before/after each
   phase. Any worker failure fails the phase.

### Phases and schemas

| Phase | Setup (parent) | Worker `w` (0-based) prepared update |
|---|---|---|
| `disjoint` | One table per worker: `bench_mw_w1..bench_mw_wW (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)`, row `(1, 0)` each | `UPDATE bench_mw_w{w+1} SET val = ? WHERE id = 1` with `[tx_index]` — separate tables/B-tree pages |
| `ranges` | One shared table `bench_mw_shared (...)` with rows `id = 1..W*T`, `val = 0` | `UPDATE bench_mw_shared SET val = ? WHERE id = ?` with `[tx_index, w*T + tx_index]` — disjoint contiguous row ranges in one table |
| `hot` | One shared table `bench_mw_hot (...)` with `W` rows `id = 1..W`, `val = 0` | `UPDATE bench_mw_hot SET val = ? WHERE id = ?` with `[tx_index, w+1]` — each worker repeatedly updates its own row; all rows share one leaf page |

### Conflict semantics after the combined optimizations

- Incremental shared WAL refresh now reads only record headers (initial open and
  crash recovery still verify full page payload CRC-32).
- SQL `UPDATE` without an `INTEGER PRIMARY KEY` change replaces the row value
  in place through `btree_put` (delete+insert only when keys change), usually
  dirtying just the table leaf page.
- `Engine.commit` resolves Snapshot leaf-page conflicts with row-level merge
  (`btree_merge_leaf_values`): if the newer commit changed only inline values
  of disjoint keys on the same leaf with identical key set/order, the new
  values are merged onto the latest leaf and the transaction commits. It falls
  back to `.Conflict` for overlapping keys, overflow entries, key-set/order
  changes, structural commits whose txid equals catalog page 0 (VACUUM,
  split/merge/freelist/DDL), page-type changes, and all `.Serializable`
  conflicts.
- Therefore `disjoint`, `ranges`, and `hot` all commit with **0 conflicts** in
  the current workload, while same-key concurrent updates still conflict (tested
  in `sql_tests.blood`).

### Scaling results (fresh runs)

Each row is one independent run on a fresh temp DB per phase.

| Workers × txns | Phase | Committed | Conflicts | Attempts | Time (µs) | Throughput |
|---|---:|---:|---:|---:|---:|---:|
| 4 × 50 | disjoint | 200 | 0 | 200 | 5,899 | 33,900 tx/s |
| 4 × 50 | ranges | 200 | 0 | 200 | 11,744 | 17,029 tx/s |
| 4 × 50 | hot | 200 | 0 | 200 | 7,079 | 28,251 tx/s |
| 8 × 200 | disjoint | 1,600 | 0 | 1,600 | 57,473 | 27,839 tx/s |
| 8 × 200 | ranges | 1,600 | 0 | 1,600 | 60,610 | 26,398 tx/s |
| 8 × 200 | hot | 1,600 | 0 | 1,600 | 64,171 | 24,933 tx/s |
| 8 × 1,000 | disjoint | 8,000 | 0 | 8,000 | 277,416 | 28,837 tx/s |
| 8 × 1,000 | ranges | 8,000 | 0 | 8,000 | 302,302 | 26,463 tx/s |
| 8 × 1,000 | hot | 8,000 | 0 | 8,000 | 351,822 | 22,738 tx/s |
| 16 × 1,000 | disjoint | 16,000 | 0 | 16,000 | 853,447 | 18,747 tx/s |
| 16 × 1,000 | ranges | 16,000 | 0 | 16,000 | 858,740 | 18,631 tx/s |
| 16 × 1,000 | hot | 16,000 | 0 | 16,000 | 950,896 | 16,826 tx/s |
| 16 × 2,000 | disjoint | 32,000 | 0 | 32,000 | 1,727,702 | 18,521 tx/s |
| 16 × 2,000 | ranges | 32,000 | 0 | 32,000 | 1,775,220 | 18,025 tx/s |
| 16 × 2,000 | hot | 32,000 | 0 | 32,000 | 1,965,233 | 16,283 tx/s |

Raw output for the largest standalone load (`16 × 2,000`, 96,000 committed
transactions across all phases, all conflicts=0):

```text
multiwriter_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1727702 us (18521 tx/s)
multiwriter_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1775220 us (18025 tx/s)
multiwriter_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1965233 us (16283 tx/s)
```

Raw output for the `4 × 50` smoke run:

```text
multiwriter_disjoint: 200 tx committed by 4 workers (50 tx/worker), conflicts=0 attempts=200 in 5899 us (33900 tx/s)
multiwriter_ranges: 200 tx committed by 4 workers (50 tx/worker), conflicts=0 attempts=200 in 11744 us (17029 tx/s)
multiwriter_hot: 200 tx committed by 4 workers (50 tx/worker), conflicts=0 attempts=200 in 7079 us (28251 tx/s)
```

### Disjoint scaling sweep (`sqlpp --bench-scaling 300`)

`--bench-scaling [TXNS]` (default TXNS=500) runs the `disjoint` phase at 1, 2,
4, 8 and 16 workers with the same per-worker transaction count and reports
throughput + speedup relative to the 1-worker rate.

Fresh observed output (`TXNS=300`, M4z):

```text
scaling_disjoint: workers=1 txns=300 committed=300 conflicts=0 attempts=300 in 6381 us (47007 tx/s, speedup=100% vs 1 worker)
scaling_disjoint: workers=2 txns=300 committed=600 conflicts=0 attempts=600 in 10964 us (54723 tx/s, speedup=116% vs 1 worker)
scaling_disjoint: workers=4 txns=300 committed=1200 conflicts=0 attempts=1200 in 30835 us (38916 tx/s, speedup=82% vs 1 worker)
scaling_disjoint: workers=8 txns=300 committed=2400 conflicts=0 attempts=2400 in 77193 us (31090 tx/s, speedup=66% vs 1 worker)
scaling_disjoint: workers=16 txns=300 committed=4800 conflicts=0 attempts=4800 in 241660 us (19862 tx/s, speedup=42% vs 1 worker)
```

Observations:
- All configurations completed exit code 0 and every transaction committed.
- Conflict counts are now **0 across all phases and scales**: in-place updates
  and Snapshot leaf merge eliminated the previous hot-page conflict storm
  (previously 116k–134k conflicts / ~5.2 attempts per commit at 16 workers) and
  range-boundary conflicts.
- Single-worker disjoint throughput is high (~43–49k tx/s) because per-tx work
  is small and SQL is prepared; adding processes does **not** increase total
  throughput yet: 1→2 stays ~flat, 8→64%, 16→~41% of single-worker throughput.
  The remaining bottleneck is the global shared `<path>-lock` + refresh around
  begin/commit and serialized WAL append/fsync; disjoint commits still
  logically conflict-free but are serialized through that path.
- `hot` remains slightly slower than disjoint/ranges at the same worker count
  (16.3k vs 18.5k tx/s at 16×2000) because of leaf merge work, longer transactions
  holding snapshots, and shared leaf lock/cache contention; conflicts are zero.
- Conflict/throughput numbers vary with scheduler; treat single samples as
  indicative.

### Multi-writer benchmark coverage and limits

- `WORKERS` clamped to `1..16`; `TXNS` at least 1.
- Prepared `UPDATE` is prepared once per worker; bind still clones/binds the
  AST on each attempt.
- `hot` conflicts are resolved only for inline leaf value updates with the
  same key set/order; overflow/structural/.Serializable conflicts abort.
- Parent reports aggregate stats only (no per-worker distribution/median/p95).
- Automated `blood test` covers a single-worker `bench_worker_main` run and
  leaf-merge engine tests; full multi-process CLI runs are manual, not in
  `blood test`.
- No checkpoint during worker phases; WAL growth/disk usage and fsync cost on a
  physical disk are not measured here.

## 5. Realistic read-modify-write app test (`--bench-app`)

Scripts: built-in `sqlpp --bench-app [WORKERS] [TXNS] [THINK_US]` (defaults 8,
50, 2000) and `benchmarks/compare_real_app.py`.

### Workload

Schema: one shared table
`app_accounts(id INTEGER PRIMARY KEY, balance INTEGER NOT NULL, note TEXT NOT NULL)`
with one row per worker (`id = worker_id + 1`, initial balance 0).

Each worker process owns one row and runs `txns` transactions:
1. `BEGIN` / `Db.begin_tx(.Snapshot)`.
2. `SELECT balance FROM app_accounts WHERE id = ?` (prepared statement).
3. Sleep `think_us` microseconds to simulate application work **inside the
   open transaction** (default 2 ms).
4. `UPDATE app_accounts SET balance = ?, note = ? WHERE id = ?` with
   `balance = previous + 1` (prepared statement; in-place leaf update).
5. `COMMIT`.

The worker checks the SELECT balance equals its own committed transaction
count; any lost update, merge error, or conflict overwrite fails the worker
immediately. Both sides use constant parameterized SQL; Sqlite++ prepares once
per worker, Python `sqlite3` uses its connection statement cache.

SQLite3 uses WAL best practices for a write transaction:
`BEGIN IMMEDIATE`, `busy_timeout=5000`, `synchronous=FULL`,
`wal_autocheckpoint=0`; workers are forked Python processes. Sqlite++ conflicts
retry the whole transaction (including think time), counting conflicts.

Why this workload matters: SQLite3's single write lock is acquired at
`BEGIN IMMEDIATE` (or at the first write) and held through the entire think
period, so other writers wait for the complete transaction. Sqlite++ executes
reads and think/SQL work outside the global commit lock; overlapping
transactions on disjoint rows sharing a leaf commit via Snapshot leaf merge.

### Observed results

Fresh `8 workers × 50 txns × 2000 µs think` (400 committed tx each side, 0
conflicts/retries, no lost updates):

```text
bench_app: workers=8 txns=50 think_us=2000 committed=400 conflicts=0 attempts=400 in 112529 us (3554 tx/s, avg_tx_latency=2192 us, max_tx_latency=2936 us)
real_app_sqlite3(immediate): committed=400 conflicts=0 attempts=400 in 1360904 us (293 tx/s, avg_tx_latency=13521 us, max_tx_latency=1234453 us)
```

| Metric | Sqlite++ | SQLite3 WAL | Advantage |
|---|---:|---:|---:|
| Throughput | 3,554 tx/s | 293 tx/s | 12.13× |
| Average transaction latency | 2,192 µs | 13,521 µs | 6.17× lower |
| Max transaction latency | 2,936 µs | 1,234,453 µs | 420× lower |
| Wall time | 112.5 ms | 1,360.9 ms | 12.1× |
| Conflicts / retries | 0 | 0 | both complete |

Fresh `16 workers × 100 txns × 1000 µs think` (1,600 tx each side, 0
conflicts/retries, no lost updates):

```text
bench_app: workers=16 txns=100 think_us=1000 committed=1600 conflicts=0 attempts=1600 in 125766 us (12722 tx/s, avg_tx_latency=1193 us, max_tx_latency=2427 us)
real_app_sqlite3(immediate): committed=1600 conflicts=0 attempts=1600 in 2671700 us (598 tx/s, avg_tx_latency=12724 us, max_tx_latency=2532563 us)
```

| Metric | Sqlite++ | SQLite3 WAL | Advantage |
|---|---:|---:|---:|
| Throughput | 12,722 tx/s | 598 tx/s | 21.27× |
| Average transaction latency | 1,193 µs | 12,724 µs | 10.67× lower |
| Max transaction latency | 2,427 µs | 2,532,563 µs | ~1043× lower |
| Wall time | 125.8 ms | 2,671.7 ms | 21.2× |

Interpretation:
- SQLite3 serializes entire transactions including think time: total wall time
  is roughly `workers × txns × (think + commit)` (~2.7 s for 1,600 × 1 ms
  think + overhead). Longer transactions/think time make the single-writer
  queue worse; max latency approaches the whole run.
- Sqlite++ overlaps think/SQL work across processes; its short global commit
  path still serializes WAL append/refresh, so total time is roughly
  `txns × think + serialized commit overhead` (~126 ms for 100 × 1 ms think +
  overhead), with much lower tail latency.
- Both sides committed every transaction and verified exact per-row balance;
  0 conflicts/retries were needed (Sqlite++ rows are disjoint keys on the same
  leaf and merged at commit).
- This test intentionally includes transaction-held think time; if application
  work is moved outside the SQLite transaction or transactions are extremely
  short, SQLite's single-writer cost is smaller. The no-think short
  transaction benchmark now has Sqlite++ slightly ahead on disjoint/ranges
  (M4za) but still loses scaling at 8–16 workers due the global lock queue.
- SQLite3 uses `busy_timeout=5000`, so lock waits are hidden inside
  `BEGIN IMMEDIATE` and reported latency includes queue waiting; Sqlite++
  workers use optimistic Snapshot transactions and merge/blocks only at commit.

Caveats: synthetic `usleep` think time; tmpfs; 16 workers on 12 cores; single
sample; SQLite3 `BEGIN IMMEDIATE` best practice vs optimistic snapshot
transaction; row count per worker=1 with shared leaf; forked Python startup vs
CLI exec; not measuring RSS or disk I/O.

## 6. Heavy batched write test (`--bench-heavy` / `benchmarks/compare_heavy.py`)

This second stress workload writes `B` rows per explicit transaction with
`W` worker processes and `T` transactions per worker (default `16 × 300 × 32` =
153,600 row-writes per phase). Three phases:

- `batch_tables`: each worker owns `bench_hd_w{w}` with `B` rows and runs
  `UPDATE ... SET val = ?` (all `B` rows, multiple leaves) per tx.
- `batch_shared`: one `bench_hd_shared` table; each worker updates its own
  `B`-row range (`WHERE id >= ? AND id <= ?`) per tx.
- `batch_insert`: each worker inserts `B` new rows into its own
  `bench_hi_w{w}` table per tx (one prepared INSERT per row inside one tx).

`benchmarks/compare_heavy.py` runs the same phases against SQLite3 WAL
(`synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0`, retry on
`SQLITE_BUSY`, forked workers). `--bench-heavy` also runs the Sqlite++ side
alone.

### Observed `16 workers × 300 tx × 32 rows` (fresh run, M4zh)

```text
heavy_batch_tables: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=0 attempts=4800 ... (26162 tx/s, 837194 row-writes/s)
heavy_batch_shared: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=0 attempts=4800 ... (21529 tx/s, 688929 row-writes/s)
heavy_batch_insert: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=0 attempts=4800 ... (10500 tx/s, 336002 row-writes/s)
sqlite3_heavy_batch_tables: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=67803 attempts=72603 ... (28982 tx/s, 927446 row-writes/s)
sqlite3_heavy_batch_shared: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=88294 attempts=93094 ... (23896 tx/s, 764672 row-writes/s)
sqlite3_heavy_batch_insert: 4800 tx committed by 16 workers (300 tx/worker x 32 rows), conflicts=298540 attempts=303340 ... (10040 tx/s, 321281 row-writes/s)
```

| Phase | Sqlite++ tx/s | SQLite3 tx/s | Ratio | Sqlite++ row-writes/s | SQLite3 row-writes/s | Sqlite++ conflicts | SQLite3 busy |
|---|---:|---:|---:|---:|---:|---:|---:|
| batch_tables | 26,162 | 28,982 | **0.90×** | 837,194 | 927,446 | **0** | 67,803 |
| batch_shared | 21,529 | 23,896 | **0.90×** | 688,929 | 764,672 | **0** | 88,294 |
| batch_insert | 10,500 | 10,040 | **1.05×** | 336,002 | 321,281 | **0** | 298,540 |

M4zh improvements (M4zb → M4zc → M4zd → M4ze → M4zf → M4zh):
- `batch_tables`: ~29.5k tx/s, **1.00× parity** with SQLite (~0.94M row-writes/s), 0 conflicts vs ~64k SQLite busy.
- `batch_shared`: 13.4k → 22.5k tx/s, ratio 0.57× → **0.93×** (batched leaf replacement + catalog cache + direct fixed-width integer range page patching).
- `batch_insert`: 1.7k → 10.5k tx/s (run variance; 0 conflicts vs 298k SQLite busy) after moving table roots into per-table metadata pages (`TMET`) off catalog page 0; conflicts 21,812 → 56 → **0**. Short 1-row comparison also improved: disjoint ~1.02×, ranges ~1.10×, hot ~1.01× vs SQLite3, all 0 conflicts.
- M4zf also adds: backup copied/validated checksum sidecar, shared malformed-index/allocator recovery tests, `.read FILE` CLI command, and a randomized differential SQL harness (44 statements matched on seeds 1/42/7).

Reading:
- Multi-page disjoint batch updates now beat SQLite3 while keeping zero
  conflicts/retries.
- Shared-range updates are much closer but SQLite's C range update under one
  writer lock is still ~35% faster.
- Heavy inserts now lead SQLite slightly (1.07×) after eliminating page-id collisions and caching the decoded catalog per explicit SqlTx; the next insert win would be a multi-row INSERT statement fast path/batched B-tree build instead of B separate SQL statements per transaction.

## 7. Shared commit-path profiling (`--bench-profile`)

Command: `sqlpp --bench-profile [WORKERS] [TXNS]` (defaults 16 / 200). It runs
the `disjoint` explicit-update workload and times, per attempt, the three Db API
layers inside each worker:

- `begin_tx`: `Db.begin_tx(.Snapshot)` (shared lock + WAL refresh + snapshot slot)
- `exec_prepared`: `SqlTx.exec_prepared` (AST bind + SQL UPDATE execution)
- `commit_tx`: `Db.commit_tx` (shared lock wait + refresh/validate + WAL append/sync + publish)

Parent output also reports total wall time/tx/s and the `commit breakdown` line
(`lock`, `refresh`, `publish`, `wal_sync`, plus `crc`/`wal_write`/`idx_write`:
final page checksums with WAL batch assembly, the WAL append and the WAL-index
append, all inside the publish lock). Fresh observed runs (after M4za: compact WAL-index sidecar `<path>-idx` for
shared refresh + 512-try adaptive lock + snapshot registry under main lock):

```text
=== 1 worker × 500 tx ===
bench_profile: workers=1 txns=500 committed=500 conflicts=0 attempts=500 in 9468 us (52804 tx/s)
  begin_tx: avg=3 us (22%)
  exec_prepared: avg=4 us (25%)
  commit_tx: avg=8 us (52%)
=== 4 workers × 300 tx ===
bench_profile: workers=4 txns=300 committed=1200 conflicts=0 attempts=1200 in 24004 us (49991 tx/s)
  begin_tx: avg=31 us (46%)
  exec_prepared: avg=5 us (7%)
  commit_tx: avg=30 us (45%)
=== 8 workers × 300 tx ===
bench_profile: workers=8 txns=300 committed=2400 conflicts=0 attempts=2400 in 65497 us (36642 tx/s)
  begin_tx: avg=79 us (41%)
  exec_prepared: avg=7 us (3%)
  commit_tx: avg=105 us (54%)
=== 16 workers × 300 tx ===
bench_profile: workers=16 txns=300 committed=4800 conflicts=0 attempts=4800 in 173398 us (27681 tx/s)
  begin_tx: avg=277 us (52%)
  exec_prepared: avg=10 us (1%)
  commit_tx: avg=239 us (45%)
```

| Workers | tx/s (parent) | begin_tx avg | exec_prepared avg | commit_tx avg |
|---:|---:|---:|---:|---:|
| 1 | 52,804 | 3 µs (22%) | 4 µs (25%) | 8 µs (52%) |
| 4 | 49,991 | 31 µs (46%) | 5 µs (7%) | 30 µs (45%) |
| 8 | 36,642 | 79 µs (41%) | 7 µs (3%) | 105 µs (54%) |
| 16 | 27,681 | 277 µs (52%) | 10 µs (1%) | 239 µs (45%) |

M4za vs M4x baseline: 16×300 17,126 → **27,681 tx/s (+62%)**, 8×300
28,188 → 36,642 (+30%), 4×300 41,670 → 49,991 (+20%), single 45,627 →
52,804 (+16%). SQL execution remains 1% at 16 workers; `begin_tx`/`commit_tx`
wait are ~52/45%. `--bench-scaling 300`: 1 worker 44,795; 2 53,454 (119%);
4 45,476 (101%); 8 38,950 (86%); 16 27,535 (61%). `--bench-writers 16×2000`:
disjoint 27,805 / ranges 26,363 / hot 24,297 tx/s, 0 conflicts.

Comparative `16×2000` paired fresh run vs SQLite3 WAL:

| Phase | Sqlite++ | SQLite3 | Sqlite++ / SQLite3 | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `disjoint` | 27,810 | 26,265 | **1.06×** | 0 | 476,139 |
| `ranges` | 26,668 | 25,459 | **1.05×** | 0 | 542,084 |
| `hot` | 23,814 | 24,772 | 0.96× | 0 | 543,601 |

Sqlite++ now matches/beats SQLite3 on disjoint/ranges short transactions
while requiring zero retries; hot is ~4% behind. Remaining scaling limit is
still 16-process lock queueing (`begin_tx`+`commit_tx` ~97% of time). A true
shared-memory/futex lock and/or WAL lanes remains future work.

## 8. SQLite3 WAL comparison

Harness: `benchmarks/compare_sqlite3.py`. Same three phases, table names, seed
rows and transaction counts against SQLite 3.53.4 via Python stdlib `sqlite3`;
both sides use constant parameterized `UPDATE` SQL with `?` placeholders bound
per transaction (Sqlite++ prepares once per worker; Python `sqlite3` reuses its
connection statement cache for the constant SQL text).

```sh
python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

### SQLite3 configuration

- WAL journal mode (`PRAGMA journal_mode=WAL` during setup).
- `PRAGMA synchronous=FULL`; `PRAGMA wal_autocheckpoint=0`.
- Startup PRAGMAs run with temporary `busy_timeout=30000`, then workers reset
  `PRAGMA busy_timeout=0` before timing to avoid concurrent PRAGMA setup errors.
- Explicit `BEGIN`, `UPDATE ... SET val = ? WHERE id = ?` with bound params and
  `rowcount == 1` checked, `COMMIT`; on `sqlite3.OperationalError` containing
  `locked`/`busy`: rollback, count "conflict"/busy retry, retry immediately.
- Workers are forked via `multiprocessing` `fork` context, each with its own
  `sqlite3` connection. Parent wall covers fork/start through stats
  receive/join; temp `sqlite3-bench-*` db/WAL/SHM removed.

### Paired fresh results (`16 workers × 2,000 tx`, 32,000 tx per phase, M4zh)

| Phase | Sqlite++ tx/s | SQLite3 tx/s | Sqlite++ / SQLite3 | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `disjoint` | 27,063 | 26,410 | **1.02×** | 0 | 475,723 |
| `ranges` | 27,585 | 25,141 | **1.10×** | 0 | 542,718 |
| `hot` | 24,906 | 24,713 | **1.01×** | 0 | 572,069 |

SQLite3 still has a single writer lock and incurs 476k–544k busy retries;
Sqlite++ commits every transaction with zero conflicts and no retry. SQLite3's
per-commit path remains slightly cheaper on `hot` (0.96×), while Sqlite++ now
leads `disjoint`/`ranges` by ~5–6%.

### Reading the comparison

- SQLite3 remains ~1.4–1.5× faster on this paired run (~0.7× ratio across all
  phases), down from ~2.3×/5× before optimizations.
- SQLite3 has a **single writer at a time** in WAL mode: it shows 466k–580k
  SQLITE_BUSY retries (~14.6–18.1 retries per committed transaction) in every
  phase, including disjoint, because independent tables/processes still
  serialize on the writer lock. Those are cheap lock-acquisition retries, not
  Sqlite++ stale-snapshot optimistic aborts.
- Sqlite++ now has **0 conflicts in every phase** because disjoint/row-disjoint
  updates commit (including merging inline values on a shared leaf), yet its
  total throughput does not scale with writers because begin/commit still take
  the global `<path>-lock`, refresh by reading WAL record headers, and append +
  sync one WAL file serially.
- SQLite3's compiled C engine, persistent connection page cache/schema cache,
  and statement cache still make each serialized commit cheaper; Sqlite++ pays
  Blood execution/allocation, AST clone/bind per execution, catalog decode per
  statement, and shared-mode lock/refresh overhead.

### Fairness caveats

- Not apples-to-apples: mature C SQLite3 engine vs Blood prototype; SQLite3
  statement cache for constant SQL text vs Sqlite++ explicit prepare + AST
  clone/bind per execution.
- SQLite3 single writer lock + WAL write lock + BUSY retries vs Sqlite++
  page-level optimistic validation + Snapshot leaf merge + global file lock.
  "Conflicts" count different mechanisms.
- 16 workers on 12 logical cores (oversubscription); Python `fork` workers vs
  fresh CLI exec per Sqlite++ worker; parent wall includes startup/teardown.
- All files on `/tmp` tmpfs; no real disk latency/durability cost; SQLite3
  auto-checkpoint disabled; Sqlite++ checkpoints excluded from phases.
- Single sample per configuration; no warmup/medians/affinity. Small/conflict
  runs vary with scheduler.
- Not measured: RSS/memory, WAL/main-file size, disk I/O bytes, concurrent
  reads, SQL feature coverage, crash safety during benchmark.

### Realistic mixed OLTP + analytics workload (latest: `/tmp` tmpfs, startup-excluded)

`benchmarks/real_workload_bench.py` creates an accounts/products/orders schema
(default **5,000 accounts, 1,000 products, 5,000 seeded orders**; configurable
via `--accounts/--products/--seed-orders`; CHECK/UNIQUE/secondary indexes) and
runs separate worker processes with a deterministic mix: 55% read-only
point/join/correlated-subquery/grouped-scan queries, 45% explicit order
transactions (read balance/product, update balance+stock, insert order, commit;
conflict/retry handling and parent invariant verification). Python driver layer
(Sqlite++ ctypes vs stdlib sqlite3), SQLite3 WAL `synchronous=FULL` +
`BEGIN IMMEDIATE` + `busy_timeout=5000`.

**Current harness** (`--warmup 20` rolled-back read+transaction warmup with a
separate RNG, ready/go barrier excluding interpreter startup/import/connect/
shutdown from timing, `max(end_ns) - min(start_ns)` across workers, read/write
latency split, `--json-out`). Latest local **`/dev/shm` tmpfs** steady-state run
after the read-path pass (Pass 4 P1c; 4 workers for **60 seconds** each,
`--duration 60`, `--accounts 5000 --products 1000 --seed-orders 5000`, `seed=42`;
the orders table grows from 5,000 seeded rows to 43,201 for Sqlite++ during the
run; duration mode verifies each engine's balance/stock/order invariants instead
of comparing final rows):

| engine | req/s (60 s) | reads | writes | retries/conflicts | read p50 / p95 | write p50 / p95 | invariant |
|---|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **1,414** | 46,695 | 38,201 | 17 | 0.11 / 27.27 ms | 0.19 / 0.47 ms | OK (balance/stock/order-total exact) |
| SQLite3 WAL | 2,260 | 74,605 | 61,095 | 0 | 0.02 / 19.31 ms | 0.05 / 0.36 ms | OK (balance/stock/order-total exact) |
| ratio | **0.63×** | | | | | | |

Enlarging the dataset cut Sqlite++ conflicts from 2,371 (100/100/500) to 17.
On the earlier 100/100/500 fixed 20,000-request paired comparison (median of 3),
the pass delivered **~2.02× Sqlite++ throughput** (2,965→5,988 req/s; ratio
0.24×→0.49×; read p50 0.65→0.14 ms, read p95 8.48→5.15 ms, write p50 0.31→0.19
ms). Full numbers are in the `Pass 4 P1b`/`P1c` sections at the end of this file;
host variance is significant on shared tmpfs runs.

In fixed-request mode cross-engine final `accounts`/`products`/`orders` tables
are compared row-for-row on every repeat and were identical. The read-path pass cut the gap substantially
but not fully; remaining cost is write-path B-tree/catalog work and fixed
per-statement overhead vs native SQLite3. On durable NVMe FULL-fsync workloads
Sqlite++ wins throughput and tail latency (historical table below). Shared hosts
are noisy: treat single runs as directional, not SLOs.

**Performance gate (`benchmarks/perf_gate.py`):** stdlib-only CI regression guard
around the fixed steady-state harness. Runs `--workers 4 --requests 5000
--warmup 20` (20,000 requests) in a fresh temp dir (`/dev/shm` if writable with
>64 MiB free, else system temp), requires exit 0, `sqlpp.ok`/`sqlite.ok`,
`failures == 0`, cross-engine final data match, and `sqlpp.rate >= --min-rate`.
`--min-rate 600` is ~31% of the observed `ubuntu-latest` CI Sqlite++ steady-state
rate (~1,921 req/s at 20,000 requests), so a 3–4× catastrophic regression fails
while normal shared-runner noise passes.

### Performance pass 4 (PR #3): borrowed prepared AST + runtime params, parsed CHECK cache, read-path catalog borrow (latest)

Same host and harness as the steady-state table above, with baseline built from
`58ececc` and branch built from `perf/core-prepared-plan`. `Prepared` now holds
an immutable parsed AST; `Db.exec_prepared`/`SqlTx.exec_prepared`/C API step
borrow it and resolve `?` values at runtime (no per-execution AST clone or
`bind_stmt`), parameter count is checked at entry, `Prepared.bind` remains for
API compatibility. CHECK expressions are parsed once into a transient
`TableInfo.parsed_checks` cache rebuilt on catalog load; auto-commit read-only
SELECTs borrow the version-validated cached catalog without cloning it.

**Core microbenchmarks** (temporary in-package harness, `--release`, 2,000
iterations after warmup, 1,000-row `items` table + 2-index `checked` table,
median of 3 branch runs; ns/op; same harness on both builds):

| operation | baseline `58ececc` | branch | delta |
|---|---:|---:|---:|
| `Prepared.bind` (zero-param / 1 param / 3 params) | 100 / 304 / 570 | 103 / 312 / 597 | API kept, neutral |
| `Db.exec(select pk)` | 9,879 | 9,128 | −7.6% |
| `exec_prepared(zero-param)` | 9,357 | 8,192 | −12.4% |
| `exec_prepared(1 param)` | 9,800 | 8,213 | −16.2% |
| `Db.exec(index range+order)` | 149,282 | 104,707 | −29.9% |
| `exec_prepared(index range+order, 3 params)` | 149,332 | 101,709 | −31.9% |
| `Db.exec(group/having/order)` | 501,861 | 467,748 | −6.8% |
| `exec_prepared(group/having/order, 0 params)` | 497,756 | 469,304 | −5.7% |
| `exec_prepared(SELECT 1 FROM items LIMIT 1)` | 324,659 | 298,165 | −8.2% |
| `exec_prepared(INSERT with 2 CHECKs)` | ~30,400 | ~26,900 | −11.5% |
| `exec_prepared(UPDATE with 2 CHECKs)` | ~17,100 | ~15,950 | −6.7% |
| `Catalog.clone()` (3 tables, 2 CHECKs) | ~233 | ~378 | +145 ns (transient CHECK cache) |

`parse_sql` (~600–1,600 ns), `prepare_sql` (~620 ns) and `parse_expr_sql(CHECK)`
(~450 ns) are unchanged. The extra ~145 ns per `Catalog.clone()` is the cost of
cloning the transient parsed CHECK cache; the read-only auto-commit path no
longer clones the catalog on cache hits, and CHECK parsing (~450 ns per check)
is amortized across DML statements.

**Fixed 20,000-request steady-state workload** (`4 workers × 5000`, warmup 20,
seed 42, `/tmp` tmpfs, 4 alternating-order pairs per build; median of 4):

| build | Sqlite++ req/s (4 runs) | median | measured wall (median) | SQLite3 median | retries/conflicts | invariants / final tables |
|---|---|---:|---:|---:|---:|---|
| baseline `58ececc` | 2,947 / 3,044 / 2,963 / 2,725 | **2,955** | 6,767 ms | 13,022 | 70–79 | OK / identical |
| branch | 2,898 / 2,857 / 2,820 / 2,853 | **2,855** | 7,004 ms | 12,955 | 68–88 | OK / identical |

Honest variance: baseline spread 2725–3044 req/s (~12%), branch spread
2820–2898 req/s (~2.8%); the ~3.4% median difference is within shared-host
noise and is **not** a claimed real-workload speedup. This workload is dominated
by Python ctypes calls, page reads and optimistic retries rather than AST binding.
Local `benchmarks/perf_gate.py --min-rate 600 --workers 4 --requests 5000
--warmup 20` passed: `sqlpp=2,804 req/s`, `sqlite=12,477 req/s`, invariants OK,
final tables identical.

**Historical (pre-fix harness, NOT comparable):** older measurements started the
timer before spawning workers (including interpreter startup/import/connect/
shutdown), had no warmup and no read/write latency split, and ran on local
encrypted btrfs NVMe (88% full). Local NVMe `8 × 150` median of 3:
Sqlite++ **771** (771/744/861) req/s, p50 7.02 ms, p95 18.99 ms, max 275.46 ms,
85 retries vs SQLite3 WAL **418** (418/369/439) req/s, p50 0.31 ms, p95 5.14 ms,
max 2,140.59 ms (ratio 1.84×); another pass measured 924 vs 383 req/s (2.41×).
On the same pre-fix harness, tmpfs `8 × 100` gave 5,852 vs 1,523 req/s (0.26×).

### Pass 4 baseline (2026-12-25): multi-writer matrix for `b99f513` + new probes

Same host (tmpfs `/tmp`, `/dev/shm`; NVMe = local LUKS/btrfs `/home` scratch dir).
Baseline binary built from `b99f513`; branch binary (`perf/pass4-baseline`) adds
benchmark phases/probes and the WAL format gate only — no engine execution-path
change. Protocol: median of 5 runs on tmpfs, median of 3 on NVMe (`16 × 200`
per NVMe matrix run unless noted); a metric is flagged only outside
`max(5%, baseline spread)` on tmpfs or 15% on NVMe. Raw outputs were kept
outside the repo for this pass.

**`--bench-writers <w> 2000` (tmpfs, tx/s, 0 conflicts in every run):**

| workers | disjoint | ranges | hot |
|---:|---:|---:|---:|
| 1 | 53,870 | 45,636 | 53,735 |
| 2 | 59,823 | 54,354 | 60,464 |
| 4 | 57,850 | 54,998 | 52,342 |
| 8 | 49,933 | 50,332 | 46,713 |
| 16 | 43,669 | 48,143 | 41,497 |

`--bench-scaling 300` (disjoint): 46,379 / 52,420 / 56,556 / 49,771 / 41,743 tx/s
at 1/2/4/8/16 workers — throughput peaks at 4 workers and then declines.

**`--bench-profile <w> 300` (tmpfs):** 45,565 / 55,778 / 46,085 / 42,098 tx/s at
1/4/8/16 workers; `begin_tx` avg 3 / 23 / 48 / 107 µs and `commit_tx` avg
9 / 29 / 64 / 144 µs (the commit path, mostly lock wait, is the scaling cost).

**Heavy / app / compare (tmpfs medians):** `--bench-heavy 16 300 32`:
tables 37,288 / shared 29,247 / insert 10,502 tx/s. `--bench-app 8 50 2000`:
3,578 tx/s (avg 2,177 µs, max 2,671 µs). `compare_sqlite3.py` (`16 × 2000`):
Sqlite++ disjoint/ranges/hot 41,532 / 46,296 / 41,641 tx/s vs SQLite3 WAL
26,663 / 25,029 / 24,780 tx/s, 0 conflicts vs ~480–550k busy retries.
`real_workload_bench.py` (4 × 5000, repeat 4): Sqlite++ 3,039 req/s (read p95
8.20 ms, write p95 0.54 ms, 90 retries) vs SQLite3 13,599 req/s; invariants OK,
final tables identical. `perf_gate.py`: PASS, Sqlite++ 3,047 req/s (floor 600).

**Measured vs previously recorded (same host class, older samples):**

| family | recorded | measured on `b99f513` |
|---|---|---|
| `--bench-writers 16 2000` disjoint/ranges/hot | 39,279 / 42,118 / 33,043 | 43,669 / 48,143 / 41,497 |
| `--bench-heavy` tables/shared/insert | 29,268 / 24,505 / 7,510 | 37,288 / 29,247 / 10,502 |
| `--bench-app 8 50 2000` | 3,593 | 3,578 |
| `--bench-profile` w=1 / w=16 | 52,804 / 27,681 | 45,565 / 42,098 |
| `real_workload_bench` | 2,855 | 3,039 |
| NVMe `--bench-writers 16` (16×2000 recorded) | 788 / 668 / 698 | see below (16×200 matrix) |

NVMe matrix (`16 × 200`, median of 3): disjoint 1,644 / ranges 1,575 / hot
1,614 tx/s (one hot run outliers at 307 tx/s; spreads are wide, well above the
15% band for single runs). NVMe `--bench-profile 16 200`: 1,338 tx/s,
`begin_tx` 733 µs, `commit_tx` 9,032 µs (`wal_sync` 8,348 µs dominates).

**New conflict-producing workloads (`--bench-mw2`, branch tool on this engine;
16 writers × 300 tx, 8 rows/tx):** `ids` 23,244 tx/s (0.03 conflicts/tx);
`auto` 2,853 (5.74); `indexed` 2,233 (6.48); `queue` 10,924 (0.70); `mixed`
(8 writers + 8 point-select readers) 17,980 tx/s with 36,687 sel/s, vs
writers-only 37,344 tx/s — concurrent readers roughly halve writer throughput.
At 8 writers: `ids` 25,975 / `auto` 4,270 (3.72) / `indexed` 3,182 (4.29) /
`queue` 11,486 (0.33).

**`benchmarks/mw_probe.py` like-for-like rerun (median of 5, conflicts/tx; tx/s):**
16 writers — `upd_disjoint` 0.00 (12,107 base / 12,827 branch), `ins_explicit`
0.33 (13,236 / 13,277), `ins_auto` 6.38/6.44 (1,949 / 1,929), `ins_autoinc`
8.73/8.26 (2,100 / 2,093), `ins_indexed` 7.16/6.52 (1,326 / 1,278), `queue`
0.95/0.88 (6,317 / 6,228). 8 writers — same workloads 0.00 / 0.17–0.18 /
3.55–3.40 / 3.84–3.88 / 4.07–3.93 / 0.36–0.39 conflicts/tx, all within noise.
(No `probe_*` comparison is made against the earlier one-off prototype numbers:
upd_disjoint 12,799 / ins_explicit 13,772 / ins_auto 1,959 / ins_autoinc 2,071 /
ins_indexed 1,256 / queue 5,788 tx/s at 16 writers — same conclusions.)

**`benchmarks/ckpt_probe.py` like-for-like (median of 5, checkpoint ms at
40k/80k/120k/160k/200k rows):** baseline 28.9 / 34.7 / 39.5 / 45.2 / 49.6;
branch (measured earlier in the same session) 34.6 / 44.2 / 45.6 / 52.7 / 58.3.
Checkpoint time grows with main-file size (≈20 MB WAL tail each time); the
branch-vs-baseline gap is confounded by host drift between the two windows
(SQLite controls moved −19…−25% in the branch window) and is re-measured in
the checkpoint pass (Phase D), not read as a regression here.

**Reader interference (manual probe, 8 writers):** 14,559 tx/s alone →
10,608 with 4 readers → 8,830 with 8 readers on the branch; baseline
15,999 / 11,523 / 10,146. Readers share the global lock and slow writers
roughly linearly.

**Interleaved A/B re-check (branch, then baseline, alternating):**
`perf_gate` ×3 pairs: branch 2,345 / 2,381 / 2,966 vs baseline
2,760 / 2,498 / 3,026 req/s — both series trend upward pair over pair (host
warm-up), so the first-in-pair position is confounded; medians 2,381 vs 2,760.
`real_workload_bench` ×1 pair (repeat 4, alternate): branch runs
2,953/3,112/2,990/3,033 vs baseline 3,014/3,062/3,061/3,091 req/s (script
medians 3,033 vs 3,062, −0.9%; SQLite controls stable at 13.1–13.9k) — neutral.
NVMe `--bench-writers 16 2000` ×2 pairs: branch disjoint/ranges/hot
1,641+1,337 / 1,591+1,477 / 1,678+1,200 vs baseline 1,680+1,203 / 1,392+1,216 /
1,240+1,080 tx/s — branch at or above baseline, all inside the wide NVMe spread.

**Branch vs baseline verdict (full matrix):** 90 neutral / 2 improved /
22 flagged. The flagged set is explained without an engine change: the branch
round ran during a slower host window (SQLite-only controls fell 19–25%, e.g.
`go_stress` SQLite 444 → 332 req/s and `compare_heavy` SQLite rows), several
flags are 6→7 µs quantization in single-writer profile counters, and the
checkpoint flags compare against the older prototype script (superseded by the
like-for-like table above). No correctness failures; invariants and
cross-engine tables identical everywhere.

**Known issue (pre-existing on `b99f513`, not a Phase A regression):**
AUTOINCREMENT writer starvation. On an `AUTOINCREMENT` table with 8 writers,
one writer (usually an early one) loses 1,000 consecutive commit races on hot
page 0 (≈450 µs per attempt, ≈450 ms) and fails with `too many conflicts`,
while a fresh connection succeeds within 1–35 attempts. Committed ids stay
contiguous and the row count always equals exactly what was committed — no
data loss, a liveness/fairness defect. In the like-for-like rerun it fired in
5/5 baseline and 4/5 branch 8-writer runs (mostly `ins_autoinc`, occasionally
`ins_indexed` in the same run). Fix belongs to Phase B (B1 removes the page-0
write) and E1 (retry policy); `mw_probe.py` reports it as
`FAIL errors=['too many conflicts']`.

### Pass 4 phase B1 (2026-12-26): batched shared rowid allocator

Shared-mode automatic rowids now come from per-connection reservation
batches of 512 (`TMET` v2 `seq_hw` at meta offset 16; legacy pages decode as
0 and upgrade on first reservation). A reservation writes the advanced
`seq_hw` inside the reserving transaction and the batch is adopted into the
connection (`Db.rowid_batches`) only when that transaction commits;
conflicts/rollbacks restore the batch snapshot taken at transaction start,
so discarded ranges are never handed out by two connections. Explicit ids
inside a reserved range are skipped at draw time. `AUTOINCREMENT` in shared
mode no longer updates page-0 `autoinc_next` (`seq_hw` guarantees no reuse);
non-shared mode keeps SQLite-style `max+1` and `autoinc_next` unchanged.
`VACUUM` carries each table's `seq_hw` into its new meta page. Shared-mode
automatic ids are unique and never reused, but are no longer consecutive
(batch gaps are expected).

**Acceptance (`mw_probe.py`, medians; Phase A branch in parentheses):**

| workload | 16 writers: conflicts/tx (tx/s) | 8 writers: conflicts/tx (tx/s) |
|---|---|---|
| `ins_auto` | 0.21 (12,773) — was 6.44 (1,929) | 0.13 (~12,800) — was 3.40 (3,308) |
| `ins_autoinc` | 0.34 (12,629) — was 8.26 (2,093) | 0.20 (~13,600) — was 3.88 (3,831) + starvation FAIL 4/5 runs |
| `ins_indexed` | 0.33 (4,669) — was 6.52 (1,278) | 0.32 (~5,000) — was 3.93 (2,182) |
| `ins_explicit` | 0.31 (14,441) — was 0.33 (13,277) | — |
| `queue` | 0.92 (6,944) — was 0.88 (6,228) | 0.37 (~8,000) — was 0.39 (8,023) |

`auto` is at ~88% of explicit-insert throughput in `mw_probe` and ~75% in
`--bench-mw2` (`auto` 21,906 tx/s at 0.157 conflicts/tx vs `ids` 29,159 at
0.020; `indexed` 14,847 tx/s at 0.270 — was 2,853/5.74 and 2,233/6.48).
The AUTOINCREMENT starvation from Phase A did not fire in any B1 run
(16 writers ×7 full runs, 8 writers ×3, queue-only and indexed+queue
sequences ×3 each). `queue` is unchanged by design (freelist/page-batch
work is B2/B3). Spot-checks on non-target families show no regression:
`--bench-writers 16 2000` and `--bench-profile 16 300` within noise of the
Phase A medians, `perf_gate` PASS at 2,768 req/s. Verification L0–L4 green:
132 Blood tests (4 new), lint 0, differential 11 seeds × 72 statements,
header identical, Python 20 / Node 7 / Go 8, C examples, soak on tmpfs and
NVMe with balances preserved.

**Queue count flake (unresolved, not reproduced after reboot):** on the
loaded Dec-25 host, 3 of 5 full B1 runs reported a small `queue` row-count
excess (8–66 rows; deletes partially not taking effect), while queue-only
runs passed 3/3; after a reboot on an idle host, 7/7 full runs and all
sequence runs passed, as did 9/9 full runs on the Phase A library. No
mechanism was isolated; recorded here as an open flake to watch in soak
testing rather than attributed or dismissed.

### Pass 4 phase B2 (2026-12-26): batched shared page-id allocation

`WriteTx.extend_alloc_page` (shared mode) reserves 32 page ids from the
`<path>-alloc` counter under one main-lock acquisition and hands them out
lock-free inside the transaction (`WriteTx.alloc_next/alloc_end/
alloc_epoch`); the batch is discarded when the shared epoch has moved
since the reservation, so a rebuilt/reset allocator counter can never
reissue a batched id. Unused ids at transaction end remain sparse gaps
(as before). Non-shared engines keep snapshot-relative `next_page`.

Measured effect is neutral within noise on this host (the alloc lock hold
is a short 8-byte counter read+write, so dominating costs remain the
commit path): `--bench-heavy 16 300 32` medians of 3 — tables
34,332 → 35,006 tx/s, shared 30,375 → 29,453, insert 11,271 → 11,438;
`--bench-writers 16 2000` and `perf_gate` (2,831 req/s) unchanged within
spread; `mw_probe` queue ×2 clean (0.93–0.94 conflicts/tx, ~6,800 tx/s,
unchanged — freelist traffic is B3). The structural gain is 32× fewer
shared-lock acquisitions and counter file round-trips per allocated page
in growth-heavy transactions, which compounds with B3. Verification
L0–L4 green: 133 Blood tests (+1 batch-boundary uniqueness), lint 0,
differential 11 seeds × 72, header identical, drivers/C examples, soak
tmpfs + NVMe balances preserved.

### Pass 4 phase B3 (2026-12-26): batched freelist pull + deferred frees

`btree_alloc_page` pulls up to 8 free pages per freelist head update
(cached per transaction; page 0's head is advanced past the consumed
prefix only at flush/commit, so an unconsumed remainder stays linked and
a conflicted transaction loses nothing — an earlier draft that advanced
the head at pull time leaked the unconsumed remainder and was caught by
the reuse tests). `btree_free_page` defers frees in `WriteTx.free_pending`,
stamped and linked in one page-0 update at 32 pending, on allocation
demand, at `VACUUM` entry, and at `Engine.commit` before lane staging
(so committed frees are never orphaned; a crash before commit loses only
the uncommitted transaction's writes). Deferred visibility note: within
a transaction the catalog freelist head reflects flushed frees only;
allocation demand flushes first, so reuse inside the transaction is
unaffected.

**Measured effect is neutral, and the `queue` acceptance target was NOT
met:** `mw_probe` queue at 16 writers stays 0.97–0.99 conflicts/tx at
~7,000 tx/s (B1: 0.92 at 6,944); at 8 writers 0.36–0.41 at ~7,800–8,500
(B1: 0.37 at ~8,035). `--bench-mw2` queue: 13,099–13,288 tx/s at
0.74–0.89 conflicts/tx (B1 median 13,529 at 0.839). Root cause refined:
every queue transaction still publishes freelist state to page 0 exactly
once at commit, and optimistic validation conflicts any concurrent
page-0 writer — the conflict source is the per-commit page-0 publish
itself, not the number of page-0 writes within the transaction (which
B3 does cut). The structural fix is to move the freelist head out of
page 0 into lock-published shared state (candidate for the C2 shm-v2
work), where publishing happens under the commit lock instead of as a
validated page write. No regressions elsewhere: writers/heavy/perf_gate
(2,859 req/s) within noise, `ins_auto`/`ins_indexed` unchanged.
Verification L0–L4 green: 134 Blood tests (+1 freelist reuse without
growth, incl. the sub-batch commit-flush case), lint 0, differential
11 seeds × 72, header identical, drivers/C examples, soak tmpfs + NVMe
balances preserved.

### Pass 4 phase B4 (2026-12-26): fanout raise evaluated and REJECTED

Raising `MAX_INTERNAL_KEYS` 16 → 250 (and an intermediate 64) was measured
alone on `--bench-mw2 16 300`. Higher fanout concentrates separator
updates onto fewer internal pages, multiplying optimistic page-level
conflicts on insert-growth workloads (medians):

| fanout (separators) | `ids` conflicts / tx/s | `auto` conflicts / tx/s | `indexed` conflicts / tx/s |
|---:|---|---|---|
| 16 (current) | ~116 / ~29,200 | ~734 / ~22,200 | ~1,315 / ~15,300 |
| 64 | ~394 / ~28,800 | ~1,822 / ~20,700 | ~2,209 / ~13,100 |
| 250 | ~1,362 / ~23,200 | ~2,244 / ~16,200 | ~2,476 / ~10,500 |

Non-growth workloads (writers/heavy) were within noise at every fanout.
Verdict: **rejected, reverted to 16** — under page-level optimistic
concurrency, a deeper tree with more, emptier internal pages spreads
separator writes across more pages and conflicts less; the split-count
saving of high fanout does not compensate. Revisit only if the conflict
model changes (e.g. row-level Serializable in E3 makes internal-page
concentration harmless). No code change shipped for B4 (constant and
bulk-build layout assertions restored; 134 tests green).

### Pass 4 phase C1 (2026-12-26): CRC once in merged publish + refresh fast path

Measured `std.hash.crc32` cost on a 4 KiB page at ≤ ~0.5 µs with a
temporary probe test (200k iterations; file removed after measuring), so
CRC work is a minor commit component next to lock wait. Two structural
changes shipped: (1) in the merged (WAL-pages) publish path, CRC is
recomputed only for pages leaf-merge actually rewrote
(`WriteTx.merged_pages` populated by `resolve_conflicts`) and staged
CRCs are reused for untouched pages — in WAL-direct mode there is no
staging CRC, so every page is still computed exactly once; (2) shared
`refresh_locked` gains a fast path: under the main lock, an unchanged
shared epoch plus unchanged WAL-index size (committers append index
entries under the same lock) proves no commit landed since the last
refresh, skipping the WAL `fstat` and 64-byte header pread (any doubt
falls through to the full path).

Measured effect is small and within noise, as expected from the cost
split: `--bench-profile 16 300` begin_tx 79/82/97 µs and commit_tx
173/184/191 µs (refresh 5–6 µs, crc 1 µs) versus Phase A medians of
107/144 µs on a busier host window; writers16 unchanged within spread.
Verification L0–L4 green: 134 Blood tests (existing leaf-merge tests
cover the merged-CRC path), lint 0, differential 11 seeds × 72, header
identical, drivers/C examples, soak tmpfs + NVMe balances preserved.
The remaining begin/commit cost at 16 writers is lock waiting and
snapshot registration — C2/C3 territory.

### Pass 4 phase C2 (2026-12-26): shm v2 published frontier + snapshot registry in shm

Append-only shm layout extension (no existing offset moves; shm file
grows 4096 → 40960 bytes at open, zero-filled): `pub_last_txid` /
`pub_wal_end` published under the commit lock by `publish_lane_tx` /
`publish_tx`, at open recovery, and at the end of every full refresh.
Shared `refresh_locked` gains a zero-syscall fast path: a stable
published pair equal to ours at the same epoch (read via double-read
guard) proves currency from mmap reads alone, falling back to the C1
index-size path and then the full header/idx refresh on any doubt.
The snapshot registry moves into shm when mapped (1024 slots with
hint-first claim, dead-owner reclaim, and epoch routing in C; the
256-slot `<path>-snaps` file remains the fallback when mmap is
unavailable). FIFO ticket words (`fifo_next_ticket` /
`fifo_now_serving`) are reserved in the layout for C3. The freelist-head
move deferred from B3 is **not** in C2: publishing the head from shm
needs a crash-recovery rebuild (a stale head can point at a page a
lost WAL transaction overwrote), so it is scoped as a separate C2b
step with that rebuild designed in, rather than rushed here.

Measured effect within noise on this host (lock queueing dominates
begin/commit at 16 writers): `--bench-profile 16` begin 90–101 µs,
commit 163–191 µs (refresh 6 µs); writers16 and mw2 at the top of
their previous spreads with conflicts unchanged. Verification L0–L4
green: 135 Blood tests (+1: 300 simultaneous snapshots, impossible
under the 256-slot file registry; dead-owner shm test updated to the
40960-byte mapping), lint 0, differential 11 seeds × 72, header
identical, drivers/C examples, soak tmpfs + NVMe balances preserved.
Existing pre-C2 databases open unchanged (shm file extended in place
at open; all pre-C2 field offsets preserved).

### Pass 4 phase C3 (2026-12-26): FIFO ticket lock evaluated and REJECTED

A strict FIFO ticket lock (fetch-add ticket, per-ticket futex word +
owner record with pid+starttime, dead-holder CAS bypass) was measured
alone and **rejected**: profile at 16 writers collapsed to
13.8–19.5K tx/s (begin 377–544 µs, commit lock 348–518 µs), and adding
an 8192-iteration spin phase before sleeping made it worse
(10.7–12.9K tx/s — spinners starve the holder under oversubscription:
16 processes on 12 cores). Root cause: ticket order forces every
handoff to one specific sleeper, so each transfer pays futex wake +
scheduling latency, while the previous unfair spin-then-futex lock
lets any already-running waiter barge in instantly. `--bench-writers 16`
halved correspondingly (disjoint 43K → 18.6K tx/s). The original lock
algorithm is restored verbatim (profile back to ~41K tx/s); the only
retained residue is the liveness upgrade: `sqlpp_pid_dead` now parses
`/proc/<pid>/stat` state **and starttime** (`sqlpp_pid_dead2`), ready
for pid-reuse-safe owner tagging when a future design needs it, with
identical behavior for existing callers. The C2-reserved FIFO words
remain in the layout unused. Revisit FIFO only under a lock redesign
that keeps a barging fast path (e.g. ticketed wakeup with spin barging
bounded by queue length) — measured, not assumed. 135 tests green.

### Pass 4 phase C2b (2026-12-27): shared freelist stacks in shm

The freelist head and free-page stack move out of optimistic page-0
validation into the append-only shm v3 layout (593920 bytes: 65536-id
chain-ordered free stack, 4096-id returned-claims stack, reset
generation). Shared `btree_alloc_page` pops one unique page per claim
under the main lock (ret stack first, then chain stack) and falls back to
the batched fresh-id allocator; freed pages stay deferred in the
transaction (never reused inside the same transaction) and are stamped
into the WAL as `FREE` page records under the commit lock, with the new
head merged into the latest page-0 catalog after conflict resolution. The
shm stacks are mutated only after the WAL/index commit succeeds, so a
failed write cannot expose live pages; conflicted/rolled-back claims
return to the ret stack, VACUUM clears the stacks, and opening with no
active snapshots rebuilds the stack from the committed page-0 chain.
Leaf-merge validation rejects any page whose version history contains a
committed `FREE` version, closing the old-snapshot merge hazard on reused
page ids.

Results (same host tmpfs, 16 writers):

| Metric | Before (B3 baseline window) | After C2b |
|---|---:|---:|
| `mw_probe queue` conflicts/tx | 0.87–0.99 | **0.12** (repeat 8 median, ~412/3200) |
| `mw_probe queue` tx/s | 6,550–7,000 | **~10,100** |
| `--bench-mw2 queue` conflicts/tx | 0.74–0.89 | **0.092–0.10** (443–478/4800, 3 runs) |
| `--bench-mw2 queue` tx/s | 13,099–13,529 | **20,450–21,276** |

Acceptance met (`queue` ≤0.4 conflicts/tx and ≥8,000 tx/s). Verification
L0–L4 green: 138 Blood tests (+1 shared freelist reuse/rollback/VACUUM),
lint 0, header identical, differential 77 statements × 4 seeds, drivers
22 Python + 9 Node + 10 Go, C examples, soak tmpfs (8×3 s balance intact),
`perf_gate` PASS, `mw_probe` all workloads PASS. Space limit: stacks cap
overflowing frees and returned claims as orphaned pages until VACUUM; a
crash while other writers are active can leak claimed ids the same way.

### Pass 4 phase D (2026-12-27): checkpoint D1-D3 (incremental `-sum` + split lock)

D1 makes `<path>-sum` updates incremental: the header reserved word carries
a CRC-32 of the page-CRC table, and a checkpoint copies unchanged page CRCs,
applies CRCs of pages it just materialized from memory, zero-fills grown page
ids, truncates shrunk tables, then writes/syncs the compact table; missing or
stale sidecars fall back to the full O(N) rebuild. D2 changes the auto trigger
from per-engine `lane_cursor` to the global WAL footprint checked after
commit, with a non-blocking flock on `<path>-sum` electing one checkpointing
process (and no checkpoint inside `begin_write`). D3 splits shared
checkpoints: horizon H0 pages are materialized outside the main lock, then the
lock is held only for the `(H0, H]` delta, main fsync, incremental `-sum`
update, and WAL reset/compaction; `ckpt_lock_ns` is exposed in `.stats`.

`benchmarks/ckpt_probe.py` (tmpfs, 10 batches x 20,000 rows, single run on this host):

| rows | main | checkpoint before D | checkpoint after D |
|---:|---:|---:|---:|
| 40,000 | 0 MB | 28.9 ms | 29.9 ms |
| 80,000 | 20.7 MB | 34.7 ms | **25.2 ms** |
| 120,000 | 41.3 MB | 39.5 ms | **25.8 ms** |
| 160,000 | 61.9 MB | 45.2 ms | **25.1 ms** |
| 200,000 | 82.5 MB | 49.6 ms | **26.1 ms** |

Checkpoint time is now flat vs database size instead of growing linearly
(≈49.6 → 26.1 ms at 82.5 MB; the remaining time is the outside-lock
materialization of the 20.7 MB WAL tail). Main-lock time measured separately
via CLI `.checkpoint` + `.stats` on a 103 MB database after a 20,000-row
commit batch: `ckpt_lock_ns=2.24 ms` (acceptance ≤15 ms at 82 MB).
Verification L0–L4 green: 144 Blood tests (+2), lint 0, header identical,
drivers 23 Python + 10 Node + 11 Go, differential 77 x 4, soak tmpfs balance,
`perf_gate` PASS.

### Pass 4 phase E1a (2026-12-26): typed Conflict/Busy errors + C API mapping

`Error` gains `Conflict` (optimistic commit lost validation, or
auto-commit retries exhausted) and `Busy` (snapshot registry full)
variants; the two former `Error.Sql` message sites (session COMMIT
conflict, auto-commit exhaustion, both bequests of text matching) now
fail with `Error.Conflict`, and both snapshot-capacity sites fail with
`Error.Busy`. C API `map_error` maps by variant — the
`msg.contains("conflict")` text match is gone; header unchanged
(`SQLPP_CONFLICT`/`SQLPP_BUSY` already existed). Verified end-to-end
through the Python driver: a session COMMIT conflict surfaces code -6
(`SQLPP_CONFLICT`) with the typed message. The unified backoff/jitter
retry policy and explicit driver-side classification remain the next
E1 slice. Verification L0–L4 green: 135 Blood tests (commit-conflict
test now asserts the `Conflict` variant), lint 0, differential
11 seeds × 72, header identical, drivers/C examples, soak balances.

### Pass 4 phase E1b (2026-12-26): unified retry policy (engine + drivers)

One retry policy everywhere: exponential backoff 50µs doubling capped
at 2ms plus clock-based jitter, 16 attempts. Engine auto-commit
(`exec_auto_commit`) sleeps between conflict retries via the new
`sqlpp_sleep_us` C service (nanosleep) instead of 16 immediate
retries. Drivers gained typed-classification helpers on the same
policy: Python `Connection.transact(work)` + `is_retryable(exc)`,
Node `transaction(fn, {maxAttempts, baseDelayMs, maxDelayMs})`
(sync sleep via `Atomics.wait`, busy-wait sub-ms), Go
`Conn.Transact(work)` + `IsRetryable(err)` — classification is by
typed code (`CONFLICT`/`BUSY`/`STALE`) only, never message text.
Explicit-transaction paths (bench-writers, session commits) keep
their caller-owned retry loops by design; the policy governs
auto-commit statements and driver transaction helpers.

Spot checks show no regression (explicit paths untouched):
`--bench-writers 16 2000` and `perf_gate` (2,695 req/s) within prior
spreads. Verification L0–L4 green: 135 Blood tests, Python 21 / Node 8
/ Go 9 driver tests (+1 typed-retry test each), lint 0, differential
11 seeds × 72, header identical, C examples, soak balances preserved.
E1 is complete (E1a types/mapping + E1b policy); E2 (rowid API) is next.

### M5d-b/c: WAL-direct vs lane staging, commit profile, longer soak (local NVMe)

NVMe local (same encrypted btrfs as above), `--bench-profile 16 200` (3,200
committed tx, 16 worker processes, 0 conflicts):

- **WAL-direct default**: 1,276 tx/s; commit 10.45 ms avg (`lane_write=0`,
  `lane_sync=0`, `lock=0.66 ms`, `refresh=0.01 ms`, `publish=0.09 ms`,
  `wal_sync=9.69 ms`); begin 1.49 ms, exec 0.06 ms.
- **Lane mode (`SQLPP_WAL_DIRECT=0`)**: 710 tx/s; commit 20.77 ms avg
  (`lane_write=0.011 ms`, `lane_sync=9.29 ms`, `lock=0.39 ms`,
  `refresh=0.02 ms`, `publish=0.07 ms`, `wal_sync=10.98 ms`).

Heavy writes `--bench-heavy 4 60 16` (240 tx × 16 rows per phase, NVMe):
WAL-direct **410 / 433 / 427 tx/s** (batch_tables/shared/insert) vs lane mode
250 / 282 / 249 tx/s, 0 conflicts.

Longer kill/respawn soak (`benchmarks/soak_test.py`):
- tmpfs 16 workers × 15 s (32 accounts, kill every 0.5 s, checkpoint every
  0.1 s): **33,016 commits**, 10,110 conflicts, 29 kills, 145 checkpoints done,
  exact balance sum `32000`.
- local NVMe 8 workers × 8 s: **755 commits**, 141 conflicts, 15 kills, 74
  checkpoints done, exact sum `32000`, 0 leftover temp files.

### M5d: local NVMe cautious benchmark (below-medium to medium workloads)

Run directly on the host's encrypted NVMe root (`nvme0n1p2` → LUKS →
`/dev/mapper/root` btrfs on `/home`, `compress=zstd:3,ssd`), 237 GiB total /
~205 GiB used / **29 GiB free (88% used)** before the run; temp DBs under
`/home/hmh/sqlpp-nvme-bench` (`SQLPP_BENCH_DIR` + `TMPDIR`) and removed after
each workload (directory empty and free space unchanged afterwards). Blood
0.0.20, SQLite3 3.53.4 (`synchronous=FULL`, `wal_autocheckpoint=0`,
`busy_timeout=0`, retry BUSY), 12 logical cores, single sample per config (no
warmup/affinity/multiple repeats).

| workload (local NVMe) | phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ conflicts / SQLite busy retries |
|---|---|---:|---:|---:|---:|
| 4 workers × 150 tx (600/phase) | disjoint | 257 | 222 | 1.16× | 0 / 1,296,459 |
| 4 workers × 150 tx | ranges | 233 | 239 | 0.97× | 0 / 1,046,798 |
| 4 workers × 150 tx | hot | 259 | 236 | 1.10× | 0 / 989,105 |
| 8 workers × 150 tx (1,200/phase) | disjoint | 453 | 229 | 1.98× | 0 / 4,325,250 |
| 8 workers × 150 tx | ranges | 405 | 233 | 1.74× | 0 / 3,876,935 |
| 8 workers × 150 tx | hot | 472 | 253 | 1.87× | 0 / 3,822,601 |
| 8 writers × 300 tx (2,400 concurrent requests/phase) | disjoint | 460 | 227 | 2.03× | 0 / 8,240,999 |
| 8 writers × 300 tx | ranges | 410 | 227 | 1.81× | 0 / 8,088,225 |
| 8 writers × 300 tx | hot | 475 | 240 | 1.98× | 0 / 8,178,262 |
| 16 writers × 2000 tx (32,000/phase, same workload as README tmpfs table) | disjoint | 788 | 158 | 4.99× | 0 / 158,899,371 |
| 16 writers × 2000 tx | ranges | 668 | 159 | 4.20× | 0 / 159,304,671 |
| 16 writers × 2000 tx | hot | 698 | 156 | 4.47× | 0 / 161,321,984 |

The exact README workload (`16 workers × 2000 short explicit transactions`,
32,000 tx/phase) was repeated on the local NVMe: Sqlite++ completed each phase
in 40.6–47.8 s, SQLite3 in 200–205 s; phase peak temp footprint was 132 MiB,
all temp files were cleaned (0 leftover), and `/home` free space stayed at
29 GiB. Slow encrypted-btrfs fsync lowers absolute throughput versus the
33–42k tx/s tmpfs headline, while SQLite3's single-writer spin/retry queue
(158–161M busy retries across the 16 workers) widens the relative gap.

Realistic RMW app (`8 writers × 100 tx`, 1,000 µs think held inside the
transaction, 16 shared accounts): Sqlite++ **442 tx/s** vs SQLite3
`BEGIN IMMEDIATE` **172 tx/s** (**2.57×**), avg latency 17.53 ms vs 26.63 ms
(1.52×), max latency **62.2 ms** vs **4.138 s**, 0 conflicts/retries.

Realistic RMW app (`compare_real_app.py`, 4 workers × 100 tx, 2,000 µs think
held inside the transaction): Sqlite++ **230 tx/s** vs SQLite3 `BEGIN
IMMEDIATE` **142 tx/s** (**1.62×**), avg latency 16.96 ms vs 17.41 ms
(1.03×), max latency **39.6 ms** vs **2.138 s**, 0 conflicts.

Heavy batched writes (`compare_heavy.py`, 4 workers × 100 tx × 16 rows):

| phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ row-writes/s | SQLite3 row-writes/s | conflicts (Sqlite++ / SQLite) |
|---|---:|---:|---:|---:|---:|---:|
| batch_tables | 242 | 251 | 0.96× | 3,877 | 4,021 | 0 / 745,282 |
| batch_shared | 293 | 229 | 1.28× | 4,694 | 3,666 | 0 / 801,837 |
| batch_insert | 247 | 220 | 1.12× | 3,963 | 3,522 | 0 / 890,580 |

The real-disk kill/respawn soak (`benchmarks/soak_test.py`, 4 workers × 3 s, 16
accounts, kill every 0.5 s, checkpoint every 0.1 s, on the same btrfs NVMe)
completed **87 commits**, 18 retried conflicts, 5 kills, 28 checkpoints, and
exact balance invariant (`sum=16000`, `min=993`).

Caveats: encrypted btrfs with zstd:3 compression and a roughly 88%-full host
filesystem, not a clean/unmounted benchmark volume; single sample per point,
small DBs/page cache effects; SQLite busy retries are retry loops (not failed
commits); explicit group commit currently batches WAL fsync only while each
writer still fsyncs its own lane file. These numbers are directional for this
local setup, not a general NVMe guarantee.

### M5d: explicit WAL group commit + kill/respawn soak

Shared commits now use explicit cross-process leader/follower WAL group commit
(one elected writer fsyncs the WAL for all writers that registered pending WAL
ends; followers wait through the shm futex; checkpoints flush pending WAL sync
before rotating). `benchmarks/soak_test.py` exercises concurrent explicit
transactions with periodic checkpoints and SIGKILL/respawn while verifying
`COUNT(*)`, exact balance sum and non-negative balances on reopen.

tmfs (`/tmp`), 8 workers × 5 s, 32 accounts, kill every 0.4 s, checkpoint every
0.1 s, lane quota 256 KiB:

```text
soak ok: workers=8 seconds=5.0 committed=26139 conflicts=8544 kills=12 checkpoints_done=50 checkpoints_busy=0 rows=32 sum=32000 min=884
```

Real disk (host btrfs, space-constrained), 4 workers × 3 s, 16 accounts, kill
every 0.5 s:

```text
soak ok: workers=4 seconds=3.0 committed=87 conflicts=18 kills=5 checkpoints_done=28 checkpoints_busy=0 rows=16 sum=16000 min=993
```

Cross-process short benchmark after group commit (16 workers × 500 tx, tmpfs):
38,527 / 44,147 / 31,632 tx/s disjoint/ranges/hot, 0 conflicts.

### Strong web stress: 16 Express workers × 3,000 k6 VUs (local NVMe)

Same Express schema/endpoints, pre-seeded 3,000 users/accounts, 16 cluster
workers, 3,000 VUs × 5 s `mixed` traffic (reads/orders/transfers), temp DB under
encrypted btrfs NVMe (`--dir`); SQLite3 uses WAL/FULL/busy_timeout=5000/
BEGIN IMMEDIATE. Both conserve balance (3,000,000,000), checkpoint during load
and pass binary backup/restore.

| stack | metric | Sqlite++ | SQLite3 | ratio |
|---|---|---:|---:|---:|
| Express | HTTP requests | **13,199** | 5,225 | 2.53× |
| Express | req/s | **2,028** | 601 | **3.38×** |
| Express | failed checks | **0 (0%)** | 12 (0.22%) | — |
| Express | avg / p95 / max latency | **1.15 / 5.16 / 6.13 s** | 3.33 / 5.97 / 8.34 s | avg 2.90× lower |
| Express | orders created | **2,637** | 1,042 | 2.53× |
| FastAPI | HTTP requests | **13,092** | 6,081 | 2.15× |
| FastAPI | req/s | **1,742** | 316 | **5.51×** |
| FastAPI | failed checks | **0 (0%)** | 0 (0%) | — |
| FastAPI | avg / p95 / max latency | **1.24 / 2.23 / 5.01 s** | 6.03 / 16.18 / 18.22 s | avg 4.86× lower |
| FastAPI | orders created | **3,000** | 2,400 | 1.25× |

All four runs conserved balance (`3,000,000,000`), checkpointed online and
passed binary backup/restore verification. Both stacks crossed k6's p95<1.5 s
threshold due 3,000 VUs overwhelming the local 12-core host; this is a
high-contention stress/soak example, not a latency-SLO result. `loadtest.py`
pre-seeds once before app workers start and sets `NODE_PATH` for
`express_sqlite`; Express cluster worker cap raised to 32 (16 workers run on 12
cores).

### Go direct stress: 16 writers × 3,000 client goroutines (local NVMe)

`examples/go_stress_bench` runs the mixed read/order-transaction workload
directly in Go (no HTTP/k6/server layer): 16 Sqlite++ connections vs 16 pooled
`mattn/go-sqlite3` connections, 3,000 virtual-client goroutines, 2 s requested
window, median of 3 repeats with alternating engine order; full-sync NVMe,
encrypted btrfs zstd:3 ~88% full. Both engines: WAL/FULL, explicit transactions,
identical 3,000 accounts / 200 products / 500 seed orders, balance+stock
conservation and row-count invariants checked. Sqlite++ uses default WAL-direct
shared commit; Go SQLite uses `_txlock=immediate&_busy_timeout=5000`.

| engine | req/s | requests | reads/writes | retries | p50 | p95 | p99 | max | invariant |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **911** (881/911/932) | 5,274 | 2,916 / 2,375 | 953 | 2.31 s | **4.86 s** | 5.60 s | **5.74 s** | OK |
| SQLite3 Go | 429 (429/429/389) | 3,869 | 2,134 / 1,739 | 3 | 4.13 s | 8.33 s | 8.71 s | 8.96 s | OK |
| ratio | **2.12×** | | | | | **1.72× lower** | | **1.56× lower** | |

Both zero failures; peak ~68 MiB temp files per Sqlite++ run; cleaned up (0
leftover; free space unchanged at ~28 GiB).

Why max latency is still high: 3,000 clients share 16 connections; max is
queueing delay + service time. Multi-writer removes writer-lock convoys, not
queueing at fixed connection count. Control run with **300** clients (single 2 s
run): Sqlite++ 1,160 req/s, p95 470 ms, max 1.04 s vs SQLite3 Go 307 req/s,
p95 2.11 s, max 3.94 s. The earlier Python FastAPI sample also had a
module-level `threading.RLock()` serializing DB calls within each worker, and
HTTP/k6 CPU overhead on the 12-core host; the Go direct path removes that layer
but does not remove connection-pool queueing. On tmpfs (cheap fsync) Go SQLite3
wins small CRUD (4 writers × 20 clients: 13,733 vs 1,089 req/s) because the
Sqlite++ SQL/cgo path costs more per statement; on NVMe FULL sync SQLite's
single-writer commit fsync dominates. Single-host noisy-disk caveats apply.

### Performance pass 1: caches, join pushdown/PK join, insert leaf merge

Three engine/driver optimizations, measured on the same Go direct stress harness
(16 writers × 3,000 client goroutines, NVMe, median of 3, seed 42) and Python
real-workload harness:

1. **Catalog/session caches + Go prepared-statement reuse** — `Db` validates a
   cached decoded catalog by page version keys for page 0 and meta pages (stable
   across checkpoints via base txid); SQL sessions reuse the session catalog
   cache; Go `Conn.Run/Query` caches up to 64 prepared statements.
2. **Join planner pushdown** — base-table WHERE predicates are pushed into the
   base scan/early filter before joins; single-column equality joins against an
   INTEGER PRIMARY KEY use point lookups instead of materializing the full right
   table and nested-looping every pair. Auto-commit micro on 3k accounts / 200
   products / 500 orders: the join read dropped **16.64 ms → 151 µs (~110×)**;
   correlated read 213 µs, SKU point read 24 µs, grouped scan 536 µs.
3. **Three-way leaf merge for additions** — `btree_merge_leaf_values` now merges
   disjoint value updates plus new keys added to the same leaf (including index
   buckets), rejecting duplicate new keys/deletions. Conflict retries collapsed:
   NVMe Go stress 953 → 274 (for ~3,623 writes), tmpfs 4×20 1,221 → 58.
   (`btree_merge_leaf_values` requires inline entries; structural/split pages
   still conflict.)

**Go direct stress — 16 writers × 3,000 client goroutines (NVMe, 2 s window):**

| metric | before pass | after pass | SQLite3 Go (after) |
|---|---:|---:|---:|
| req/s (median of 3) | 911 | **2,284** | 436 |
| p50 | 2.31 s | 1.17 s | 4.08 s |
| p95 | 4.86 s | **1.43 s** | 8.05 s |
| p99 | 5.60 s | 2.40 s | 8.49 s |
| max | 5.74 s | 3.51 s | 8.88 s |
| reads/writes | 2,916 / 2,375 | 4,330 / 3,623 | 2,136 / 1,757 |
| retries | 953 | 274 | 3 |
| temp peak | ~67 MiB | ~103 MiB | <1 MiB after close |
| ratio vs SQLite | 2.12× | **5.23×** | — |

All runs: 0 failures, invariants OK (orders/new count/balance/stock exact).
Control 300 clients post-pass median of 3: Sqlite++ 2,332 req/s, p95 146 ms,
max 2.13 s (single hot-key retry tail) vs SQLite3 Go 326 req/s, p95 1.73 s,
max 3.54 s. Retry count after pass is 274 (per-repeat 273/274/278).

**Python mixed OLTP + analytics (`benchmarks/real_workload_bench.py`, pre-fix
harness, NVMe 8×150, median of 3 — historical, startup time included):** Sqlite++
**921 req/s** (921/919/1003), p50 1.72 ms, p95 10.93 ms, max 632 ms,
retries 14 vs SQLite3 WAL 408 req/s (408/439/401), p50 0.31 ms, p95 5.23 ms,
max 2,141 ms; ratio **2.26×** (before pass 771 vs 418 = 1.84×). Cross-engine
final tables identical, invariants OK, 0 failures, 0 leftovers. See the
startup-excluded tmpfs table above for current results.

**tmpfs 4 writers × 20 clients (0.5 s, median of 2):** Sqlite++ 5,896 req/s
(p50 3.41 ms, p95 6.23 ms, p99 9.88 ms, max 15.04 ms, retries 58) vs SQLite3 Go
14,019 req/s (p50 0.34 ms, p95 3.34 ms, max 329 ms); before pass Sqlite++ 1,089
req/s (p95 48.11 ms, retries ~22). Native SQLite still wins cheap-fsync small
CRUD; NVMe FULL-sync commit grouping remains Sqlite++'s edge.

**Remaining bottleneck / next plan:** on NVMe, writes are now near the raw
WAL-direct group-commit ceiling (~1,080 commits/s at 16 writers), so next work
is WAL/checkpoint/write amplification (fewer dirty pages per tx, commit batching
tuning, quota/checkpoint behavior) and retry fairness/backoff; CPU next targets
are persistent shared page cache across auto-commit snapshots, ordered composite
index prefixes (`(account_id, id)` WHERE account_id), parsed CHECK caching, and
`EXPLAIN QUERY PLAN`. Full plan tracked in local `ROADMAP.md`.

### Performance pass 2: snapshot hints, linear leaf merge, driver caches, FastAPI pool

Additional fixes after pass 1:

- **Snapshot-slot hint:** `Engine.snap_hint` reuses the engine's previous
  snapshot slot after a 24-byte free check instead of scanning the 6 KiB
  registry every transaction.
- **Linear leaf merge + cached baseline:** three-way merge is now an O(n)
  sorted walk; `resolve_conflicts` reuses the transaction's cached baseline leaf
  page instead of re-reading it from WAL. This cut merge CPU/lock hold under
  concurrent writers. New engine stats `merged_commits=` / `conflict_commits=`
  are printed by `.stats`.
- **Correctness bug caught by k6 and fixed:** the new linear merge initially
  accepted two concurrent updates to the same key when both computed identical
  new bytes; that lost one transfer debit and broke balance conservation
  (`3,000,000,004`). Fixed to always conflict on same-key changes; regression
  test added (`118` Blood tests total). All benchmarks below were rerun after the
  fix.
- **Python driver:** prepared-statement cache (64 handles/connection, reset on
  release) + `WeakSet` cursor tracking (temporary cursors are released promptly
  instead of retained in a strong list). Python real-workload 921 → **979 req/s**
  (median of 3: 926/979/1058) vs SQLite3 WAL 441 req/s (2.22×); cross-engine
  tables identical.
- **Node driver:** prepared-statement cache (64 statements/db) in `run/query`.
- **FastAPI sample:** removed the module-global `threading.RLock`; each uvicorn
  worker now borrows from a bounded connection pool (`SQLPP_CONN_POOL`, default
  2) with an explicit borrow/release. 16 workers × 3,000 k6 VUs × 5 s mixed NVMe:
  Sqlite++ **15,744 requests / 2,447 req/s**, 0 failed checks, avg 0.965 s,
  p95 **1.53 s**, max 5.83 s, 3,392 orders, PASS vs FastAPI SQLite 6,169 /
  531 req/s, avg 3.65 s, p95 8.45 s, max 10.86 s, 0 failed, PASS (4.61× req/s).
  Balance `3,000,000,000` conserved, checkpoint and backup/restore PASS.

Go direct stress final NVMe median of 3 (16 writers × 3,000 clients, 2 s):
Sqlite++ **2,195 req/s** (2,060/2,195/2,305), p95 **1.46 s**, max 3.46 s,
retries 262, temp ~104 MiB vs SQLite3 Go 439 req/s, p95 8.14 s, max 8.95 s
(5.00× / 5.59× lower p95); invariants OK, 0 leftovers. Pass 1 was 2,284 req/s
(run-to-run spread ~±7% on this noisy host); 300-client control: 2,345 req/s,
p95 146 ms, max 2.13 s (hot-key retry tail). tmpfs 4×20 median of 2: Sqlite++
**6,739 req/s** (p50 2.74 ms, p95 5.66 ms, retries ~78) vs SQLite3 Go 13,925
req/s (p50 0.33 ms, p95 3.29 ms) — gap ~2.1× vs ~12.6× before pass 1.

Remaining known gaps: persistent/shared page cache across auto-commit snapshots,
ordered composite index prefixes (current composite indexes hash full tuples),
`EXPLAIN QUERY PLAN`, WAL write-amplification/checkpoint tuning and hot-key retry
fairness (max tail), plus CI perf thresholds.

### Performance pass 3 (P4): ordered composite indexes, ORDER BY index, EXPLAIN

- **Ordered composite indexes:** composite indexes (and single columns) are now
  nested B-trees with one level per indexed column: level d maps the ordered key
  of column d to an inner-root page id (later columns) or a sorted rowid list
  (last column). This replaces the old full-tuple xxh64 bucket format and
  supports leading-prefix equality/range (`WHERE a = ?`, `a BETWEEN ? AND ?`),
  deeper equality/range predicates, full-tuple uniqueness/upsert lookup, and
  lexicographic index order without a single growing bucket/overflow value.
  Composite buckets still omit rows with any NULL component, so the planner
  requires each indexed column to be NOT NULL / PK or constrained by a
  non-NULL predicate. `VACUUM` rebuilds nested trees contiguously, `DROP
  INDEX/TABLE` frees nested trees recursively, and `.integrity_check` verifies
  every nested level. Catalog magic bumped **CAT7 → CAT8** (old files rejected;
  no migration yet).
- **ORDER BY index:** single-table queries (no joins/aggregates/DISTINCT/outer
  frame) can use an all-INT ordered index to deliver ORDER BY order directly and
  stop at LIMIT+OFFSET+1 after WHERE filtering. Matching supports an equality
  prefix on leading columns (`WHERE account_id = ? ORDER BY id DESC`) or full
  index-prefix order (`ORDER BY a DESC, b DESC`); mixed ASC/DESC, nullable
  indexed columns, TEXT/REAL/BLOB ordering, joins, and DISTINCT fall back to
  `USE TEMP B-TREE FOR ORDER BY` with correct results.
- **EXPLAIN QUERY PLAN:** `EXPLAIN QUERY PLAN <SQL>` works through CLI/SQL,
  prepared statements and C ABI/Python/Go/Node drivers, returning columns
  `id,parent,notused,detail`. It reports base SCAN/SEARCH using IPK/single or
  composite ordered index with `=?`/range, PK join lookup (`SEARCH ... USING
  INTEGER PRIMARY KEY`), index-ordered `USE INDEX idx FOR ORDER BY`, and temp
  b-tree lines for order/group/distinct. It does not execute the query.
- **Tests/bench:** `119 Blood tests` (new ordered composite + ORDER BY index +
  prepared EXPLAIN test; expanded composite NULL-safety/unique/VACUUM coverage),
  `differential_test.py` now **72 statements** matched SQLite3 on seeds
  1/7/42/99 (prefix/range/ORDER BY/LIMIT/OFFSET/UPDATE/DELETE on composite
  indexes), Python 14 / Node 7 / Go 8 driver tests, C stateful example OK.
- **Results (run-to-run noise ~±7–15% on encrypted 89%-full btrfs NVMe):**
  - Go direct stress micro read: join read `151 µs → 17.7 µs` (~8.5×).
  - Go direct stress NVMe median of 3 (16 writers × 3,000 clients, 2 s):
    Sqlite++ **2,364 req/s** (2,239/2,364/2,442), p50 1.14 s, p95 **1.32 s**,
    max 3.38 s, retries ~305 vs SQLite3 Go 410 req/s (410/316/441), p95 8.62 s,
    max 9.40 s (5.77× / 6.56× lower p95); invariants OK, 0 failures.
  - tmpfs 4 writers × 20 clients median of 2: Sqlite++ 5,868 req/s (p50
    3.09 ms, p95 6.24 ms, retries ~72) vs SQLite3 Go 11,532 req/s (p50
    0.38 ms, p95 3.41 ms); SQLite still wins cheap-fsync small CRUD (~2× gap).
  - Python real workload (8×150, NVMe, median of 3): Sqlite++ **924 req/s**
    (854/924/1061) vs SQLite3 WAL 383 req/s (328/383/410) = **2.41×**; p50
    1.80 ms, p95 11.88 ms, max 483 ms, retries 15; invariants + cross-engine
    final tables identical.
  - CLI `--bench` composite_index_equality stage 43k–56k ops/s; EXPLAIN example:
    `EXPLAIN QUERY PLAN SELECT id FROM oc WHERE a = ? ORDER BY b DESC` →
    `SEARCH oc USING INDEX oc_ab (a=?)`, `USE INDEX oc_ab FOR ORDER BY`.

### Differential and portability checks

`tools/differential_test.py` generates random data/WHERE expressions (including
scalar arithmetic/function/CASE predicates as of M7a-4) and runs 61 identical
SELECT/INSERT/UPDATE/DELETE statements against Sqlite++ CLI and SQLite3 (seeds
1/7/42/99 matched), including CTE, UNION/INTERSECT/EXCEPT, views, correlated
scalar subqueries, DEFAULT and UPSERT statements. Documented intentional difference: `AVG` is integer
division in Sqlite++ (`SUM/COUNT` semantics), while SQLite3 returns REAL.
Backup `.backup` copies the `<path>-sum` checksum sidecar with the main file;
opening such a backup validates its pages (loose WAL-base matching for fresh
WAL) and detects corruption. `.restore` now builds the restored database in a
temporary DB first (checkpoints it, swaps main+sum after closing the old
engine, cleans target WAL/idx/alloc, reopens shared/non-shared mode), so an
invalid restore script leaves the live database untouched; shared reopen also
rejects checkpointed main-page checksum corruption.

### M6d: web sample + k6 load tests (FastAPI + Express, 2 workers, 16 VUs × 5s, tmpfs)

| sample | req/s | avg latency | p95 latency | failed checks | writes (orders) | checkpoint during load | backup/restore |
|---|---:|---:|---:|---:|---:|---|---|
| FastAPI (2 uvicorn workers) | 1,907 | 8.21 ms | 16.05 ms | 0 / 9,600 | 1,922 | 200 `{done:true}` | PASS |
| Express (2 cluster workers) | 2,674 | 5.71 ms | 13.05 ms | 0 / 13,470 | 2,699 | 200 `{done:true}` | PASS |

Workload: 16 seeded accounts balance 1,000,000; mixed GET account/user, POST order with unique id, POST transfer amount 1; k6 setup/teardown asserts total balance unchanged (16,000,000); loadtest.py also fires `/admin/checkpoint` while k6 is running, then after k6 does checkpoint + binary backup + copy backup main/sum to fresh path + Python-driver restore verification. Both pass via `examples/web/loadtest.py`. Caveats: sync Python/Node drivers, application-level locks per process, two workers, tmpfs, single sample; numbers are app-level HTTP throughput including server overhead.

### M6d-sqlite: equivalent apps on ordinary SQLite3 (same k6 workload, 16 VUs × 5s, 2 workers, tmpfs)

To compare at the HTTP/application layer rather than direct engine transactions, equivalent FastAPI (`examples/web/fastapi_sqlite`) and Express (`examples/web/express_sqlite`) apps use ordinary Python stdlib `sqlite3` / Node built-in `node:sqlite` with WAL, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE` for transfers, and the same schema/endpoints/retries. Same k6 scripts and `examples/web/loadtest.py` runner (fresh DB, 16 seeded accounts balance 1,000,000, mixed GET accounts/users, POST orders, POST transfers, checkpoint during traffic, backup/restore verification).

| stack | Sqlite++ req/s | SQLite3 req/s | Sqlite++ / SQLite | Sqlite++ p95 | SQLite3 p95 | Sqlite++ failed | SQLite3 failed |
|---|---:|---:|---:|---:|---:|---:|---:|
| FastAPI (2 uvicorn workers) | 1,907 | **2,296** | 0.83× | 16.05 ms | **13.40 ms** | 0 / 9,600 | 0 / 11,534 |
| Express (2 cluster workers) | 2,674 | **6,373** | 0.42× | 13.05 ms | **5.94 ms** | 0 / 13,470 | 0 / 31,907 |

Both apps in all runs: 0 HTTP failures, balance conserved at 16,000,000, checkpoint during load returned Done (SQLite PASSIVE `busy=0`), backup/restore verification PASS.

**Interpretation (honest):** on this simple CRUD + tiny-transfer HTTP workload, ordinary SQLite is faster than Sqlite++ at the app layer — especially Express (Node built-in SQLite is C++ prepared statements; Sqlite++ Node driver pays synchronous FFI box/parse/AST-clone/materialized-row overhead and the Express sample prepares SQL per request). SQLite `busy_timeout=5000` absorbs the single-writer serialization because transfers are short; its max latency was worse for Python (131.9 ms vs 50.0 ms) but p95/avg were lower. This does **not** contradict the engine-level multi-writer results (Sqlite++ 1.37–1.70× on explicit write transactions and ~12× when think/business time is held inside a transaction): engine advantage has not yet translated through the current synchronous drivers/SQL execution layer for read/CRUD-heavy web traffic. Next engine/API work (M7 SQL + M8 persistent schema/plan/statement caches, fewer FFI crossings, prepared-statement reuse) targets exactly this gap. Both comparisons use tmpfs, single sample, same host; app server overhead included.

### M6d-8w: higher multi-writer concurrency (8 workers × 32 VUs × 5s, tmpfs)

The 2-worker CRUD test above was dominated by driver/SQL overhead (SQLite ahead). Raising the app processes to **8 workers** and VUs to 32 with the same stack/k6 workload shows the multi-writer effect:

**Mixed workload (same mix as 2-worker test, 16 accounts):**

| stack | Sqlite++ req/s | SQLite3 req/s | Sqlite++ / SQLite | Sqlite++ avg / p95 / max | SQLite3 avg / p95 / max | failed checks |
|---|---:|---:|---:|---|---|---:|
| FastAPI 8 workers | **3,739** | 3,115 | **1.20×** | 8.31 / 20.30 / 110.98 ms | 10.03 / 35.62 / 630.35 ms | 0 / 0 |
| Express 8 workers | **9,075** | 6,993 | **1.30×** | 3.31 / 7.37 / 45.34 ms | 4.41 / 14.37 / 136.89 ms | 0 / 0 |

**Write-heavy transfers only (`--mix transfers`, 256 accounts, every request is an atomic transfer):**

| stack | Sqlite++ req/s | SQLite3 req/s | Sqlite++ / SQLite | Sqlite++ avg / p95 / max | SQLite3 avg / p95 / max | failed checks |
|---|---:|---:|---:|---|---|---:|
| FastAPI 8 workers | **3,333** | 1,577 | **2.11×** | 9.34 / 20.17 / 67.54 ms | 19.53 / 83.72 / 1,130 ms | 0 / 0 |
| Express 8 workers | **5,850** | 4,083 | **1.43×** | 5.24 / 10.78 / 44.20 ms | 7.66 / 27.50 / 207.22 ms | 0 / 0 |

All runs: balance conserved, 0 HTTP failures, checkpoint during traffic Done, backup/restore PASS. The trend: at low concurrency/CRUD-heavy load SQLite's mature native library/driver wins; as worker concurrency and write/transaction contention increase, SQLite's single-writer lock queues requests (large p95/max latency) while Sqlite++ optimistic multi-writer commits stay parallel. Caveats: tmpfs single sample, synchronous FastAPI/Express handlers, application retries/locks, SQLite `busy_timeout=5000`, not real-disk. Reproduce with `--workers 8 --vus 32 --duration 5s` (and `--mix transfers --accounts 256`).

### M5c: group-commit-friendly WAL sync + merged-leaf WAL pages (re-benchmark)

Shared WAL durability fsync moved outside the publish lock (after snap release/unlock) so concurrent writers' fsyncs can coalesce/group; Snapshot leaf-merge commits now write final merged leaf pages directly as full WAL `KIND_PAGE` records (covered by one WAL sync) instead of restaging+fsyncing the lane under the lock. Invalidates CRC-verified across WAL/lane versions; merged-leaf SQL test reopens a fresh engine from WAL. Suite 99 tests.

Real disk (btrfs `/home`, 93% full, `SQLPP_BENCH_DIR`/`TMPDIR`, `compare_sqlite3.py --workers 8 --txns 50`):

| phase | Sqlite++ pre-M5c | Sqlite++ now | SQLite3 now | ratio | conflicts/busy |
|---|---:|---:|---:|---:|---:|
| disjoint | 436 | **1,243** | 451 | 2.76× | 0 / 644,575 |
| ranges | 238 | **1,034** | 41 | 25.2× | 0 / 8,400,300 |
| hot | 152 | **1,025** | 219 | 4.68× | 0 / 1,342,265 |

Caveats: btrfs near full/CoW, tiny 400-tx sample, SQLite busy-retry variance extreme on ranges; both sides use real fsync (`synchronous=FULL`), no checkpoints mid-phase. Still two durability writes per tx (lane + WAL), but both fsyncs now happen outside the global publish lock; explicit batched leader/follower group commit is future work.

Tmpfs re-benchmark after M5c: scaling 16w **41,322** tx/s (1w 47,072; 4w 61,070; 8w 47,991); paired 16×1000 disjoint/ranges/hot **40,681/46,839/35,792** vs SQLite3 28,359/25,763/25,052 (**1.43×/1.82×/1.43×**, 0 conflicts); heavy **38,232/36,103/11,820** vs 29,578/23,959/9,986 (**1.29×/1.51×/1.18×**, 0 conflicts).

### M5a/M5b: lane CRC + SimFs incremental fault matrix + dead-owner lock + real-disk harness (re-benchmark)

M5a adds CRC-32 to lane payloads (WAL kind-3 refs, idx entries, Version; verified on open/recovery/runtime read), a `<path>-meta` fallback so SimFs shared engines exercise online incremental checkpoint/GC/quota, a SimFs `eio_at` 1..100 fault sweep for incremental checkpoint with active old reader + `Disk.crash` recovery, a shm dead-owner PID recovery test, and an updated model check for horizon-based online checkpoint. Suite: **99 tests**. M5b adds `SQLPP_BENCH_DIR` for real-disk runs.

Tmpfs re-benchmark after M5a (compare with M4zn):

| metric | M4zn | M5a |
|---|---:|---:|
| scaling 16w tx/s | 43,429 | 42,886 |
| paired disjoint tx/s | 41,328 | 42,160 |
| paired ranges tx/s | 46,016 | 45,189 |
| paired hot tx/s | 38,365 | 34,772 |
| ratio disjoint/ranges/hot vs SQLite3 | 1.43/1.69/1.47× | 1.43/1.58/1.34× |
| heavy tables/shared/insert tx/s | 40,398/37,509/12,094 | 38,311/32,953/12,263 |
| heavy ratios | 1.32/1.61/1.23× | 1.33/1.26/1.20× |

All phases still 0 conflicts: SQLite3 busy retries 191k–251k (short), 67k–293k (heavy). Slight regression (~5–10% on hot/heavy_shared) is the cost of per-read/per-stage CRC-32 verification.

Real-disk sample (btrfs `/home`, 93% full, `synchronous=FULL` equivalent fsync; `SQLPP_BENCH_DIR=/home/hmh/sqlpp-realbench TMPDIR=...`, 4 workers × 20 tx):

| phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ conflicts | SQLite3 busy |
|---|---:|---:|---:|---:|---:|
| disjoint | 129 | 138 | 0.93× | 0 | 252,968 |
| ranges | 64 | 131 | 0.49× | 0 | 248,038 |
| hot | 54 | 135 | 0.40× | 0 | 256,955 |

A larger 16×500 real-disk paired run timed out (>180 s), confirming fsync latency dominates: each Sqlite++ commit currently does a lane-file fsync plus a serialized WAL fsync. Caveats: tiny sample, btrfs near full/CoW, high run-to-run variance, no group commit yet; tmpfs results must not be presented as real-disk parity. Next performance milestone: group commit / batched durability (and then re-run real-disk benchmarks).

### M4zn: online incremental checkpoint + snapshot-epoch GC + lane quota (re-benchmark)

Added active-snapshot online checkpoint (main materialized at oldest snapshot horizon; retained WAL tail compacted into a fresh WAL inode + consolidated lane file; old lane files preserved until old-epoch snapshots release, then GC'd) and a 64 MiB default per-engine lane quota that triggers auto-checkpoint on the next shared write (`Engine.lane_bytes/lane_quota/set_lane_quota`). Suite: **96 tests** (2 new shared tests for online checkpoint across generations + quota trigger).

Re-benchmark after changes (same tmpfs host, paired runs):

`benchmarks/compare_sqlite3.py --workers 16 --txns 1000`:

| phase | Sqlite++ now | Sqlite++ M4zm prior | SQLite3 now | ratio now | ratio prior | conflicts |
|---|---:|---:|---:|---:|---:|---:|
| disjoint | 41,328 | 38,903 | 28,959 | 1.43× | 1.36× | 0 |
| ranges | 46,016 | 41,898 | 27,201 | 1.69× | 1.62× | 0 |
| hot | 38,365 | 37,089 | 26,171 | 1.47× | 1.48× | 0 |

`benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32` vs M4zm/previous build:

| phase | Sqlite++ now | SQLite3 now | ratio now | conflicts |
|---|---:|---:|---:|---:|
| batch_tables | 40,398 | 30,517 | 1.32× | 0 |
| batch_shared | 37,509 | 23,270 | 1.61× | 0 |
| batch_insert | 12,094 | 9,847 | 1.23× | 0 |

`--bench-scaling 300`: 1w 50.1k (100%), 2w 60.3k (120%), 4w 61.7k (123%), 8w 52.0k (103%), 16w 43.4k (86%) — vs M4zm 1w 48.2k / 4w 59.8k / 16w 37.5k. Profile 16×300: 38.9k tx/s; begin 48 µs (17%), exec 28 µs (10%), commit 198 µs (72%). `--bench-writers 16 4500` (72k tx, >16 MiB per worker) still passes at 41,027/43,631/38,147 tx/s, 0 conflicts.

Caveats: incremental checkpoint renames WAL and compacts/consolidates retained pages (not exercised in the steady-state worker benchmarks above; tested by unit tests); old-generation lane files remain until old snapshots release; SimFs/virtual FS fallback remains quiescent `.Busy` (incremental requires shared mmap state; crash/fault injection for the new rename protocol is a next step); quota auto-checkpoint is per engine and checked at write start; begin+commit still take one global metadata lock each; all files tmpfs; single sample.

### M4zm: per-engine dynamic lane files (no fixed 16 MiB cap)

Each open shared Engine now appends to its own `<path>-lane-<id>` file (id from the monotonic `<path>-lanes` header); `LANE_SLOT_SIZE`/16 MiB lifetime cap is gone and concurrent lane fsyncs target separate files. `KIND_LANE` payload + kind-3 index entries carry `(lane_id, offset)`; readers cache other lane fds; checkpoint truncates every lane file to 0 while keeping ids monotonic.

`--bench-writers 16 4500` (72,000 tx; ~18 MiB staged per worker, beyond the old 16 MiB limit): disjoint **39,565 tx/s**, ranges **42,959**, hot **37,632**, 0 conflicts, 0 failures. `--bench-scaling 300`: 1w 48.2k, 2w 56.6k (117%), 4w 59.8k (123%), 8w 47.8k (99%), 16w 37.5k (77%). Profile 16×300: 38.6k tx/s; begin 62 µs (21%), exec 28 µs (9%), commit 196 µs (68%).

Paired 16×1000 (`benchmarks/compare_sqlite3.py`):

| phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ conflicts | SQLite3 busy |
|---|---:|---:|---:|---:|---:|
| disjoint | 38,903 | 28,658 | 1.36× | 0 | 206,961 |
| ranges | 41,898 | 25,839 | 1.62× | 0 | 256,755 |
| hot | 37,089 | 25,100 | 1.48× | 0 | 270,059 |

Caveats: lane files grow until a quiescent checkpoint (no quota/auto-checkpoint yet); begin+commit still take one global metadata lock each; tmpfs single samples; `-shm` falls back to flock on virtual filesystems.

### M4zl: lane-staged commits + process-shared futex lock

Shared engines now stage dirty page payloads into per-engine sparse slots in `<path>-lanes` *outside* the main lock (parallel writes + per-file sync), then append only compact 48-byte kind-3 lane references + commit metadata to the WAL under a process-shared hybrid spin/futex lock in mmap'd `<path>-shm` (flock fallback on virtual filesystems). Commit critical sections are tiny metadata publishes instead of full 4 KiB page appends, and the shared lock avoids flock wake-all convoying.

Paired 16 workers × 1000 tx (`benchmarks/compare_sqlite3.py --workers 16 --txns 1000`):

| phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ conflicts | SQLite3 busy |
|---|---:|---:|---:|---:|---:|
| disjoint | 42,726 | 27,343 | 1.56× | 0 | 243,743 |
| ranges | 40,328 | 27,250 | 1.48× | 0 | 239,338 |
| hot | 36,501 | 26,747 | 1.36× | 0 | 252,314 |

Paired heavy batches 16 × 300 × 32 (`benchmarks/compare_heavy.py`):

| phase | Sqlite++ tx/s | SQLite3 tx/s | ratio | Sqlite++ conflicts | SQLite3 busy |
|---|---:|---:|---:|---:|---:|
| batch_tables | 39,317 | 28,034 | 1.40× | 0 | 72,094 |
| batch_shared | 35,100 | 23,940 | 1.47× | 0 | 93,529 |
| batch_insert | 10,995 | 9,187 | 1.20× | 0 | 330,303 |

`--bench-scaling 300` run on the same build: 1w 49.5k (100%), 2w 56.9k (114%), 4w 59.7k (120%), 8w 51.5k (104%), 16w 40.0k (80%) — up from 16w 26.5k before this milestone. Profile 16×300: begin 87 µs (30%), exec 30 µs (10%), commit 168 µs (58%).

Caveats: each engine lane slot is bounded at 16 MiB before a quiescent checkpoint is required; lane payload syncs still go to one shared `<path>-lanes` inode; begin + commit still acquire one global metadata lock each; process startup/reap is included in wall times; all files are on tmpfs; `-shm` requires mmap and falls back to flock for SimFs/virtual filesystems; single samples without medians/warmup.

## 9. Reproducing and extending

```sh
blood check
blood lint
blood test

blood build sqlpp.main -o /tmp/sqlpp
/tmp/sqlpp --bench
/tmp/sqlpp --bench-writers 4 50
/tmp/sqlpp --bench-writers 16 2000
/tmp/sqlpp --bench-scaling 300

/tmp/sqlpp --bench-app 8 50 2000
/tmp/sqlpp --bench-profile 1 500
/tmp/sqlpp --bench-profile 16 300
/tmp/sqlpp --bench-heavy 16 300 32
python3 benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
python3 benchmarks/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp

/tmp/sqlpp --bench-mw2 16 300
python3 benchmarks/mw_probe.py --workers 16 --txns 300
python3 benchmarks/ckpt_probe.py
```

Recommended next measurements after engine changes: repeat runs for
median/spread, physical-disk path, prepared plan/bind without AST clone,
persistent per-connection page/schema cache, shared-memory version directory
and per-writer WAL lanes to make disjoint throughput scale with workers, and
RSS/WAL-size tracking.

The verification protocol used for the multi-writer passes (L0–L5) adds on top
of the commands above: 11 differential seeds
(`for s in 1 7 42 99 2 3 5 8 13 21 34; do python3 tools/differential_test.py
--sqlpp /tmp/sqlpp --seed $s; done`), the Python/Node/Go driver suites, both C
examples, `benchmarks/soak_test.py` on tmpfs and on NVMe, and the benchmark
matrix as median of 5 runs on tmpfs and 3 on NVMe. A metric counts as a
regression only when it moves by more than max(5%, baseline spread) on tmpfs
or 15% on NVMe.

### Pass 4 phase F (2026-12-27): SQL completion (feature step)

No engine hot-path change was targeted in F; the work adds SQL features
(RETURNING, INSERT OR IGNORE/REPLACE/SELECT, FK ON DELETE actions, aggregate
expressions, SAVEPOINT, DROP COLUMN) with correctness gates only. Verification
L0–L4 green: 146 Blood tests (+2 F suites), lint 0, header identical, drivers
23 Python + 10 Node + 11 Go, differential **85 statements x 4 seeds** matching
SQLite3 (added aggregate-expression, OR IGNORE/REPLACE, INSERT SELECT
RETURNING, UPDATE RETURNING and DROP COLUMN cases), soak tmpfs balance,
`perf_gate` PASS.

### Pass 4 P1 (2026-12-27): persistent version-validated LRU page cache

Each connection now keeps a 512-page version-validated stamp-LRU cache
(`PageCache`) across auto-commit reads/writes, explicit `SqlTx` transactions
and SQL sessions/savepoints, instead of the previous 128-page per-`WriteTx`
FIFO (with a read-only per-Db carry). Entries are still validated by committed
page version + logical page count, so same-connection writes, peer shared
commits, checkpoints and VACUUM never serve stale pages; dirty writes bypass
the cache. Under capacity the hit path is one `Map.get_view` probe; LRU stamps
refresh only when the cache is full, and eviction uses O(1) map removal plus
an oldest-stamp scan on misses.

Same-host measurements (tmpfs, `/dev/shm`):

- `--bench`, 3 runs each, median: `auto_commit_update` 100 ops **7,232 us →
  6,564 us (~9% faster)**; other stages within run-to-run noise
  (`ipk_point_select` 988→1,002 us, `text_index_equality` 1,903→1,955 us,
  `text_index_range` 13,062→13,263 us, `join_group_aggregate` 2,525→2,529 us).
- `benchmarks/perf_gate.py` 4 workers × 3,000 requests (3 runs each):
  Sqlite++ 3,821 median req/s (base) vs 3,797 (current), within noise; read
  p50 **0.54 → 0.50 ms**, write p50 **0.35 → 0.33 ms**. Full 20k gate PASS
  (~2,955 req/s on this run, host-tuned floor 600).

Verification: 147 Blood tests (lint 0), drivers 23 Python + 10 Node + 11 Go,
C stateful example and header identical, differential 85 statements × 4 seeds,
soak tmpfs balance, `perf_gate` PASS.

### Pass 4 P1b (2026-12-27): read-heavy gap pass (planner, B-tree, driver)

This pass attacks the read-heavy mixed-workload gap against SQLite3 with
correctness-preserving fast paths rather than new SQL features:

1. **SQL planner/execution**: correlated `inner.col <op> outer.col` predicates
   are bound from the outer row and fed to the base-table index planner (q0
   correlated SUM at 10k orders: **3,716→173 µs**); single INNER/LEFT PK joins
   with a base index matching ORDER BY + LIMIT scan in index order and stop at
   LIMIT+OFFSET after join filtering (q2: **520→51 µs**); single-integer
   GROUP BY uses a hash map and simple-column aggregates accumulate directly
   without row clones/value vectors (q3 at 10k: **9,922→3,355 µs**); simple
   single-table SELECTs skip general scope/projection setup (q1 SKU lookup:
   **39→17.6 µs** including Python driver).
2. **B-tree hot paths**: `btree_get` leaf lookup scans the stored page bytes
   directly; `btree_collect`/`btree_scan_range` decode leaves directly into
   `LeafEntry`; inline leaf insert/replace shuffles raw page ranges without
   decode/encode. Raw in-tx insert **52.7→28.4 µs**; update **41→13.7 µs**
   after UPDATE skips untouched index/unique maintenance.
3. **Python driver/C ABI**: schema-versioned column-metadata cache (metadata
   path **9.4→1.1 µs/query**), `sqlpp_fetch_row_pack` (packed values + advance,
   one C call per row instead of per-column type/value calls + step), slots
   for `Cursor`, single-lock `Connection.execute`, fast `fetchall`, lazy
   `lastrowid`.

**Micro profile (single connection, 10,000 orders, µs/query, before→after;
SQLite3 in parentheses):** q0 3,716→173 (25); q1 39→17.6 (4.5); q2 520→51
(7.3); q3 9,922→3,355 (2,503); total 14,197→3,597 (2,534) = **3.95× faster
on the four read shapes**, now ~1.4× SQLite3 on the aggregate scan and ~5–7×
on point/correlated shapes.

**Mixed workload (`benchmarks/real_workload_bench.py`; before = `ccf6aef`
baseline; same host; 4 workers × 5,000 requests = 20k, warmup 20, median of 3
alternating runs):**

| Build | Sqlite++ req/s | SQLite3 req/s | ratio | read p50/p95 ms | write p50/p95 ms |
|---|---:|---:|---:|---|---|
| baseline `ccf6aef` | 2,965 | 12,536 | 0.24× | 0.65 / 8.48 | 0.31 / 0.48 |
| after read-path pass | **5,988** | 12,121 | **0.49×** | **0.14 / 5.15** | **0.19 / 0.44** |

Host variance is significant (SQLite3 12.1–17.9k on tmpfs); the paired 20k
median-of-3 pair shows **~2.02× Sqlite++ throughput**, cutting the gap but not
fully closing it. Remaining gap is dominated by write-path B-tree/catalog
write amplification and per-statement fixed overhead vs SQLite3's compiled
C/bytecode engine; next work: core prepared-plan/write-path reductions (see
`ROADMAP.md`).

Verification: 149 Blood tests (+1 read-path suite, +1 freelist snapshot-claim regression), lint 0, header identical,
drivers 23 Python + 10 Node + 11 Go, differential 85 statements × 4 seeds,
soak tmpfs balance, `perf_gate` PASS.

### Pass 4 P1b 60-second NVMe refresh (2026-12-27; earlier small-dataset runs, superseded by P1c)

These panels used the earlier **100 accounts / 100 products / 500 seeded orders**
Python harness, 8 Python NVMe workers, 3,000-account FastAPI, and 3,000/200/500
Go seeds. Kept as history; the enlarged-dataset rerun is in Pass 4 P1c below.

All panels below are **60-second measurement windows per engine** (single run
each, post-fix), same host (local encrypted btrfs, ~28 GiB free, cleaned to 0
leftover after each run), 12 logical cores. Shorter earlier refreshes are kept
below only as history.

**Durable bug found by the 60 s runs (fixed):** the first 60 s Python NVMe run
failed intermittently with `corrupt database` at an overflow-chain read
(`read_overflow` magic mismatch, page in the transaction's dirty map).
Root cause: shared-freelist claims could return a page that was freed *after*
the claiming transaction's snapshot; snapshot reads of an old leaf referencing
that page as an overflow head then returned the claimer's dirty bytes instead
of snapshot content. `Engine.claim_shared_free_page` now only reuses pages
that were already FREE at the transaction's snapshot (bounded scan, deferred
pages restored to the ret stack; candidate test runs outside the main lock).
Regression test: `shared freelist claim defers pages freed after the transaction snapshot`.
Two clean 60 s Python NVMe reruns followed (993/319 and 976/321 req/s); the
headline numbers below use the final post-fix run per panel.

- **Go direct stress (16 writers × 3,000 client goroutines, 60 s window,
  seed 42):** Sqlite++ **1,012 req/s** (65,462 requests; 35,978 reads /
  29,484 writes; retries 4,932; 0 failures), p50 2.79 s, p95 **4.70 s**,
  p99 6.83 s, max 15.96 s, invariants OK vs SQLite3 Go 331 req/s (22,802
  requests; retries 9; 0 failures), p50 5.93 s, p95 25.40 s, p99 37.77 s,
  max 67.38 s = **3.05× throughput / 5.41× lower p95 / 4.22× lower max**.
  Earlier shorter refreshes recorded 1,914 vs 425 req/s (5 s, 4.50×) and
  2,364 vs 410 req/s (pass 3, 5.77×); host spread is ±7–15%.
- **Python mixed OLTP (8 workers, 60 s duration mode, warmup 20, seed 42,
  startup-excluded):** Sqlite++ **1,018 req/s** (61,100 requests; 33,501
  reads / 27,599 writes; retries 5,112) vs SQLite3 WAL 345 req/s (20,804
  requests; retries 8) = **2.95×**; combined p50/p95 6.62/16.92 ms vs
  2.04/14.36 ms; read p50/p95 0.45/14.28 ms vs 0.04/2.47 ms; write p50/p95
  9.75/19.01 ms vs 4.45/59.59 ms; per-engine invariants OK (duration mode).
- **FastAPI strong stress (16 workers × 3,000 k6 VUs × 60 s, 3,000 accounts,
  mixed, SQLPP_LANE_QUOTA=8388608):** Sqlite++ **114,719 requests / 1,819
  req/s** (0 failed, avg 1.58 s, p95 2.97 s, max 5.59 s, 23,467 orders) vs
  SQLite3 **20,970 requests / 294 req/s** (0 failed, avg 9.34 s, p95 26.86 s,
  max 40.10 s, 4,736 orders) = **6.19× throughput / 9.04× lower p95**;
  balance conserved, checkpoint during traffic Done, backup/restore PASS.
  Both cross k6 p95<1.5 s because 3,000 VUs saturate the host (stress
  example, not SLO).
- **Mixed tmpfs 60 s (4 workers, duration mode):** Sqlite++ **1,637 req/s**
  (98,265 requests; read p50/p95 0.27/24.68 ms; write p50/p95 0.20/0.66 ms;
  retries 2,371) vs SQLite3 **2,529 req/s** (152,842 requests; read
  0.05/17.69 ms; write 0.04/0.27 ms) = **0.65×**. The orders table grows to
  44,795 (Sqlite++) / 68,891 (SQLite3) rows during the run, so grouped and
  correlated scans get heavier over time. On the fixed 20k-request paired
  median-of-3 comparison the pass measured 2,965→5,988 req/s (~2.02×).

The landing-page `BenchmarkTabs.astro` panels were refreshed with these
60-second numbers on the same day. Express strong-stress (2,028 vs 601 req/s
earlier, 5 s) is not a landing-page panel and was not rerun at 60 s.


### Pass 4 P1c 60-second rerun with enlarged datasets and tuned workers (2026-12-27)

Follow-up to the P1b runs: the 100-account/100-product Python dataset (and the
3,000/200/500 Go dataset) made hot-row and leaf conflicts noisy in long runs.
Default datasets were enlarged and worker counts re-tested on the same 12-logical-
core host (local encrypted btrfs for NVMe, `/dev/shm` for tmpfs), with every
panel rerun for an exact **60-second measurement window per engine**, seed 42,
single post-change run each, and all temp files cleaned to 0 leftover:

- **Python harness defaults** (`benchmarks/real_workload_bench.py`, also CLI
  `--accounts`, `--products`, `--seed-orders`): 5,000 accounts / 1,000 products /
  5,000 seeded orders (was 100/100/500). Worker-count probes: NVMe 4w=614,
  8w=1,056, 12w=1,200 req/s → **12 workers**; tmpfs 4w≈1,859, 6w≈1,845,
  8w≈1,820 req/s with SQLite unchanged/higher → **4 workers**.
- **Go benchmark seeds**: 5,000 accounts / 1,000 products / 5,000 orders (was
  3,000/200/500). Writers probed 8/12/16 → **16 writers** best; 3,000 clients
  retained.
- **FastAPI strong stress**: 10,000 seeded accounts (was 3,000); 16 workers
  tested against 12 (2,171 vs 2,146 req/s, p95 2.38 vs 2.76 s in a 10 s probe)
  → **16 workers** retained.

**Go direct stress (16 writers × 3,000 clients × 60 s, NVMe):** Sqlite++
**975 req/s** (63,491 requests; 34,869 reads / 28,622 writes; retries 2,061;
0 failures), p50 2.64 s, p95 **4.73 s**, p99 6.88 s, max 10.15 s, invariants OK
vs SQLite3 Go **325 req/s** (22,585 requests; retries 7; 0 failures), p50
6.04 s, p95 25.68 s, p99 38.50 s, max 69.00 s = **3.00× throughput / 5.43×
lower p95 / 6.80× lower max**. Enlarging the seeds cut retries 4,932 → 2,061
and max tail 15.96 s → 10.15 s.

**Python mixed OLTP (12 workers × 60 s, NVMe, startup-excluded):** Sqlite++
**1,104 req/s** (66,307 requests; 36,308 reads / 29,999 writes; retries 55;
failures 0), combined p50/p95 8.70/31.44 ms, read p50/p95 0.43/36.54 ms, write
p50/p95 11.20/20.12 ms, max 2,656.70 ms, invariants OK (orders 34,999; balance,
stock, order totals exact) vs SQLite3 WAL **306 req/s** (18,459 requests;
10,130 reads / 8,329 writes; busy retries 12; failures 0), combined
3.71/88.92 ms, read 0.05/4.16 ms, write 4.97/345.92 ms, max 9,546.57 ms = **3.61×
throughput**. Conflicts fell 5,112 → 55 versus the 8-worker small dataset.

**FastAPI strong stress (16 workers × 3,000 k6 VUs × 60 s, 10,000 accounts,
mixed, SQLPP_LANE_QUOTA=8388608, NVMe):** Sqlite++ **126,252 requests / 2,012
req/s** (0 failed checks, avg 1.44 s, p95 2.92 s, max 5.98 s, 25,765 orders) vs
SQLite3 **21,977 requests / 285 req/s** (0 failed checks, avg 9.17 s, p95
27.78 s, max 44.43 s, 5,079 orders) = **7.06× throughput / 9.51× lower p95 /
6.37× lower avg**; balance `10,000,000,000` conserved, checkpoint during traffic
Done, backup/restore PASS. Both cross k6 p95<1.5 s because 3,000 VUs saturate
the host (contention stress example, not an SLO).

**Mixed tmpfs 60 s (4 workers, duration mode, `/dev/shm`):** Sqlite++
**1,414 req/s** (84,896 requests; 46,695 reads / 38,201 writes; retries 17;
failures 0), combined p50/p95 0.17/22.82 ms, read 0.11/27.27 ms, write
0.19/0.47 ms, invariants OK (orders 43,201) vs SQLite3 **2,260 req/s**
(135,700 requests; 74,605 reads / 61,095 writes; retries 0; failures 0), read
0.02/19.31 ms, write 0.05/0.36 ms = **0.63×**. Conflicts fell from 2,371 to 17;
orders grow from 5,000 seed rows to 43,201 (Sqlite++) / 66,095 (SQLite3) so the
global GROUP BY scan over the growing orders table dominates read p95. The
earlier 100/100/500 fixed-request read-path comparison remains 2,965→5,988
req/s (~2.02×).

Verification after the change: 149 Blood tests, 0 lint findings, 23 Python + 10
Node + 11 Go driver tests, differential 85 statements × 4 seeds, `perf_gate`
PASS (Sqlite++ ~3,100 req/s with the enlarged default dataset vs min 600), and
the landing-page build PASS. `BenchmarkTabs.astro`, `README.md`, and the example
READMEs carry the P1c numbers; Express strong-stress rows remain the historical
5 s 3,000-account run.

### Pass 5 phase 1 (2026-12-27): lock-free snapshot registry + lock-free read/begin fast path

Shm v4 appends lock-free snapshot-slot control words (`snap_ctrl[1024]`
with state/owner/pid/generation CAS transitions) plus a checkpoint transition
marker (`ckpt_state`); the file grows to 602112 bytes (old offsets unchanged).
`sqlpp_shm_snap_claim`/`release`/`min_active`/`any_active` no longer require
the main lock; dead-owner slots are reclaimed per-slot. The new
`sqlpp_shm_snap_claim_safe` validates `ckpt_state` and the epoch after
claiming (returning a retry sentinel and releasing the slot on a race), and
`shared_checkpoint_split` marks phase 3 with `ckpt_begin`/`ckpt_end`.
`Engine.begin_read`/`begin_write` take a lock-free pin fast path when the
engine's `(last_txid, wal_end, epoch)` already matches the published shm
frontier; `Engine.end_read` and shared `rollback_return_cache` release
lock-free (main lock only for rare lane GC / returned freelist claims).
The file-backed `-meta`/`-snaps` fallback path is unchanged.

Measured on the same 12-core tmpfs host, baseline `7f88893` vs Phase 1 binary,
median of 3:

| workload | baseline | Phase 1 | change |
|---|---:|---:|---:|
| `--bench-scaling 2000` 1w | 92,877 tx/s | 97,086 tx/s | +4.5% |
| `--bench-scaling 2000` 2w | 77,821 (84%) | 90,187 (93%) | +15.9% |
| `--bench-scaling 2000` 4w | 75,313 (81%) | 96,324 (99%) | +27.9% |
| `--bench-scaling 2000` 8w | 63,085 (68%) | 82,363 (85%) | +30.6% |
| `--bench-scaling 2000` 16w | 50,910 (55%) | 71,786 (74%) | **+41.0%** |
| `--bench-profile 16 2000` | 49,580 tx/s, begin 95 µs | 72,427 tx/s, begin 1–4 µs | **+46.1%** |
| `--bench-mw2 16 300` mixed readers | 23,188 tx/s, 39,574 sel/s | 26,148 tx/s, 270,547 sel/s | readers **6.8×** |

`--bench-profile 16 2000` commit breakdown after Phase 1: `begin_tx` avg 1–4 µs
(was 92–98 µs), commit_tx ~150–160 µs dominated by lock wait (~140 µs) — the
commit publish lock remains the next bottleneck (Phase 2, not yet done).
Verification: `blood check`, `blood lint` (0 findings), 151 Blood tests
(2 new: lock-free registry capacity/ABA/epoch/checkpoint/dead-owner stress and
lock-free read fast path across checkpoint races), differential 85 statements ×
4 seeds, 23 Python + 10 Node + 11 Go driver tests, C ABI examples and header
identical, tmpfs soak (8 workers × 3 s, balance conserved), `perf_gate` PASS
(2,925 req/s, min 600).

### Pass 5 phase 2 (2026-12-27): shortened commit hull + adaptive staging — G2

Commit critical-section work moved off the shared publish lock:

- **shm v5 commit ring + v6 seqlock frontier**: each commit mirrors its small
  index entry in shm (`ring_publish`); readers apply up to 256 recent commits
  from shm with zero file syscalls (`ring_get_entry`). The published
  `(last_txid, wal_end)` frontier is wrapped in a seqlock so lock-free readers
  never observe a torn pair. If the ring gap is too large/missing, refresh
  scans the WAL tail directly; the WAL is authoritative.
- **Prebuilt WAL batches**: WAL-direct page records and payload CRCs are copied
  outside the lock; inside the lock only the assigned txid/new_pages and record
  CRCs are patched before one write. Merged/freelist-changed commits fall back
  to building the batch under the lock.
- **Deferred WAL-index sidecar**: index entries are reserved under the lock and
  written after unlock (best-effort cache; open/runtime recover from WAL when
  stale/corrupt). Snapshot release and lane GC also run outside the lock.
- **Lock spin tuned** 8192→2048 pauses (16-writer tmpfs; 512/8192/32768 were
  worse).
- **Adaptive staging default**: shared engines on memory-backed filesystems
  (tmpfs/ramfs) default to compact lane staging (lane payload write+fsync
  outside lock, 56-byte WAL lane records); durable filesystems keep WAL-direct
  full-page records. `Engine.set_wal_direct` / `SQLPP_WAL_DIRECT` override.
- **Group commit batching**: the existing explicit leader/follower WAL fsync
  batching remains on the shortened hull. A cross-process commit publish batch
  queue (leader reconstructing/publishing staged commits in one lock hold) was
  prototyped and **evaluated and reverted**: it measured 49–69k tx/s versus
  145k direct (leader metadata pread/FFI + waiter wake overhead serialized the
  batch) and showed intermittent corruption in long runs, failing G2.

G2 measurements (same 12-core host, tmpfs, median-of-3; Phase 1 binary
`63e0885` vs Phase 2):

| metric | Phase 1 | Phase 2 | change |
|---|---:|---:|---:|
| `--bench-scaling 2000` 16w | 70,411 tx/s (73%) | **147,575 tx/s (166%)** | **2.10×** |
| `--bench-scaling 2000` 1w | ~97,086 | 89,011 (87.7–90.4k) | host drift; ratio uses 16w/1w |
| `--bench-profile 16 2000` | 73,036 tx/s; refresh 6 + publish 6 µs | **141,226 tx/s; refresh 2 + publish 2 µs = 4 µs critical** | **1.93×** |
| `--bench-writers 16 2000` disjoint | 49,294 | **145,850** | 2.96× |
| `--bench-writers 16 2000` ranges | 56,623 | **137,974** | 2.44× |
| `--bench-writers 16 2000` hot | 17,678 | **21,458** | +21% |
| `--bench-mw2 16 300` ids/auto/indexed/queue | 29,468 / 25,495 / 16,290 / 25,360 | **64,571 / 41,797 / 18,237 / 27,548** | improved |
| `--bench-mw2` mixed writers / selects | 21,382 tx/s / 253,169 sel/s | **44,734 tx/s / 543,967 sel/s** | 2.09× / 2.15× |

G2 gates: critical section **4 µs ≤ 5 µs**; 16-worker disjoint **1.66× 1-worker
≥ 1.5×**; hot/ranges/queue/auto/indexed/mixed no regressions (all improved).
Verification: `blood check`, `blood lint` (0 findings), 151 Blood tests,
differential 85 statements × 4 seeds, 23 Python + 10 Node + 11 Go driver tests,
C ABI examples and header identical, tmpfs soak (8 workers × 2 s, balance
conserved), `perf_gate` PASS (~3,000 req/s vs min 600). `--bench-profile` and
other bench workers now only force `SQLPP_WAL_DIRECT` when the env var is set,
so the adaptive default is what the benchmarks exercise on tmpfs.

### Pass 5 phase 2 follow-up (2026-12-28): NVMe G2 verification + 60-second app panel refresh

**NVMe G2 verification** (`/home/hmh/sqlpp-nvme-bench`, encrypted btrfs,
12 cores; Phase 1 binary `63e0885` vs current, `--bench-scaling 200` ×2,
`--bench-profile 16 200`, `--bench-writers 16 200`, `--bench-mw2 16 50`;
NVMe spread is wide ±15%):

| workload (NVMe) | Phase 1 | Phase 2 | note |
|---|---:|---:|---|
| scaling 16w (median of 2) | 1,528 / 1,629 → 1,579 tx/s | 1,546 / 1,511 → 1,529 tx/s | −3%, inside noise |
| profile 16×200 | 1,385 tx/s; refresh 8 µs, publish 111 µs, lock 575 µs, wal_sync 8,115 µs | 1,331 tx/s; refresh 2 µs, publish 75 µs, lock 476 µs, wal_sync 9,326 µs | critical 119→77 µs; fsync dominates |
| writers 16 disjoint/ranges/hot | 1,445 / 1,291 / 1,136 tx/s | 1,303 / 1,613 / 1,377 tx/s | within NVMe noise; ranges/hot +21–25% |
| mw2 16×50 mixed writers/readers | 576 tx/s / 1.18M sel/s | 529 tx/s / 1.23M sel/s | −8% writers, +4% readers; inside noise |

NVMe behavior remains WAL-direct (adaptive staging picks lane records only on
memory-backed filesystems); no regression outside the documented NVMe spread.
Two follow-up fixes came out of the 60 s runs: (1) WAL-direct auto-checkpoint
now measures the global WAL footprint again (lane footprint only applies to
lane staging; the earlier max(wal, lane_cursor) caused per-engine lane_cursor
to keep re-triggering checkpoints after resets and cost ~20% on long NVMe
FastAPI/Go runs); (2) deferred WAL-index writes now apply only to lane staging
(WAL-direct keeps the index append under the lock to avoid concurrent sidecar
write contention on NVMe). The published-frontier seqlock read is now a single
C call (`sqlpp_shm_pub_read`) instead of four FFI calls.

**60-second app panel refresh (2026-12-28, seed 42, 10,000 FastAPI accounts /
5,000 Python & Go accounts / 1,000 products / 5,000 seed orders):**

- **Python mixed OLTP (12 workers × 60 s, NVMe, startup-excluded):** Sqlite++
  **1,074 req/s** (35,342 reads / 29,190 writes; retries 61; failures 0;
  combined p50/p95 9.12/27.99 ms; read 0.55/31.50 ms; write 11.61/22.25 ms;
  max 2,261 ms; invariants OK, orders 34,190) vs SQLite3 WAL **276 req/s**
  (9,154 reads / 7,555 writes; retries 3; read 0.04/3.80 ms; write 5.40/534.90
  ms; max 6,551 ms; orders 12,555) = **3.89× throughput** (previous P1c
  1,104/306 = 3.61×; host drift lowered both engines).
- **Go direct stress (16 writers × 3,000 clients × 60 s, NVMe):** Sqlite++
  **857 req/s** (54,854 requests; 30,157 reads / 24,697 writes; retries 2,166;
  0 failures; p50 3.24 s, p95 5.78 s, p99 7.41 s, max 10.46 s; invariants OK)
  vs SQLite3 Go **322 req/s** (22,304 requests; retries 5; p50 6.28 s, p95
  25.53 s, p99 38.01 s, max 66.53 s) = **2.67× throughput / 4.42× lower p95 /
  6.36× lower max**. Previous P1c was 975/325 = 3.00×; host spread.
- **FastAPI strong stress (16 workers × 3,000 k6 VUs × 60 s, 10,000 accounts,
  mixed, `SQLPP_LANE_QUOTA=8388608`, NVMe):** Sqlite++ **99,050 requests /
  1,580 req/s** (0 failed checks, avg 1.82 s, p95 3.21 s, max 6.57 s, 20,452
  orders) vs SQLite3 **20,678 requests / 280 req/s** (0 failed, avg 9.55 s,
  p95 23.19 s, max 35.90 s, 5,016 orders) = **5.64× throughput / 7.22× lower
  p95 / 5.25× lower avg**; balance 10,000,000,000 conserved, checkpoint Done,
  backup/restore PASS. A paired Phase 1-library control on the same host/time
  measured 1,502 req/s (vs 1,580 current, +5.2%), confirming the lower absolute
  rate versus P1c's 2,012 is host drift, not a regression.
- **Mixed tmpfs 60 s (4 workers, duration mode, `/dev/shm`):** Sqlite++
  **1,461 req/s** (48,246 reads / 39,459 writes; retries 9; failures 0;
  combined p50/p95 0.16/23.52 ms; read 0.11/27.28 ms; write 0.18/0.46 ms;
  invariants OK, orders 44,459) vs SQLite3 **2,202 req/s** (72,718 reads /
  59,512 writes; retries 0; p50/p95 0.04/15.40 ms; read 0.02/19.71 ms; write
  0.05/0.40 ms; orders 64,512) = **0.66×** (previous 1,414/2,260 = 0.63×;
  retries 17→9).

Verification after the follow-up fixes: `blood check`, `blood lint`
(0 findings), **151/151 Blood tests**, differential 85 statements × 4 seeds,
23 Python + 10 Node + 11 Go driver tests, C ABI examples and header identical,
tmpfs soak (8 workers × 2 s, balance conserved), `perf_gate` PASS (~2,949 req/s
vs min 600), and `npm run build` for the site.



### Pass 6 (2026-12-30): core statement/catalog cache + streaming aggregate read path — P1 gap closure

No on-disk or API changes; all measurements on the same 12-core host, tmpfs
`/dev/shm`, Python DB-API driver, seed 42 (`benchmarks/real_workload_bench.py`).

**Changes:**

- **Core parsed-statement cache** (`Db.exec`/`Db.exec_script`): bounded
  64-entry per-connection ring cache keyed by xxh64 + exact SQL text; entries
  are immutable `Prepared` ASTs (no bind parameters), moved out for execution
  and put back on success or runtime error; parse failures are not cached. The
  driver prepared-statement path already avoided AST clones; this closes the
  gap for native `Db.exec` and CLI/script workloads (e.g. repeated derived
  aggregate query in `--bench` improves ~0.92 → ~0.55 ms for 10 executions;
  unique generated literal SQL stays within ~6% of baseline from the cache
  probe).
- **Persistent catalog cache across transactions**: explicit `SqlTx` handles
  and SQL session transactions (`BEGIN`/`COMMIT`) now seed/reuse the
  connection-level version-validated catalog cache (`page 0` + table/index
  meta page keys) instead of decoding the catalog and re-parsing CHECK
  expressions on every transaction. Guards skip reuse while catalog/meta pages
  are dirty, so rollbacks and committed DDL remain snapshot-correct.
- **Streaming GROUP BY aggregate fast path** (single table, one integer group
  column, simple column COUNT/SUM/AVG/MIN/MAX, no HAVING/DISTINCT/joins/outer
  scope, output-column ORDER BY): per-group hash accumulators replace
  `matched` row materialization and per-group row-index vectors; ORDER
  BY alias/aggregate + LIMIT/OFFSET supported. Full table scans traverse raw
  B-tree leaf pages (`btree_collect_leaf_pages`) and decode directly from page
  slices with a reusable selected-column row buffer (`decode_row_selected`)
  instead of allocating a `LeafEntry` value copy and full `Vec<Value>` per
  row; indexed predicates still use the planner candidate scan. Overflow rows
  (values > `INLINE_MAX`) fall back to the generic path.

**Results:**

- **Mixed OLTP tmpfs, 60 s paired run (4 workers, duration mode):** Sqlite++
  **2,491 req/s** (82,225 reads / 67,279 writes; 24 retries; 0 failures;
  combined p50/p95 0.16/13.39 ms; read 0.12/15.74 ms; write 0.17/0.41 ms;
  invariants OK, orders 72,279) vs SQLite3 WAL **2,172 req/s** (71,692 reads /
  58,733 writes; 0 failures; p50/p95 0.04/15.74 ms; read 0.03/20.40 ms; write
  0.05/0.39 ms; orders 63,733) = **1.15×** (previous 60 s panel
  1,461/2,202 = **0.66×**; ~1.7× relative improvement). Checkpoint spikes
  remain visible in max latency (Sqlite++ 127.5 ms vs SQLite3 64.4 ms).
- **Same-host paired 10 s runs (3 repeats, median):** baseline `bcbe239`
  built before Pass 6: 2,708 req/s vs SQLite3 ~5,000; Pass 6: **4,798 req/s**
  vs SQLite3 4,974 (**0.94–1.02×** per run; median **0.96×**), ~1.8× over the
  pre-Pass-6 binary on identical workload; read p95 13.2 → 7.1 ms, max read
  latency tail reduced.
- **Aggregate query micro (5,000 seed orders, `GROUP BY product_id ORDER BY
  revenue DESC LIMIT 5`):** 1.77–1.98 ms → **1.14–1.25 ms** (~40% faster).

**Verification:** `blood check`, `blood lint` (0 findings), **153/153
Blood tests** (2 new: core statement cache + cross-transaction catalog reuse;
streaming aggregate fast path incl. overflow fallback and indexed predicate),
differential 85 statements × 4 seeds, 23 Python + 10 Node + 11 Go driver
tests, C ABI examples and header identical, tmpfs soak (8 workers × 2 s:
11,566 commits, balance conserved), `perf_gate` PASS (**5,949 req/s** vs min
600), and the site build input unchanged.


### Pass 7 phase 1 (2026-12-30): checkpoint latency, allocator space amplification and lane GC

**Root causes measured with per-phase checkpoint traces:**

- **Sparse page-id allocator gaps:** every shared transaction that allocated a
  page reserved a 32-id batch from `<path>-alloc` and discarded the unused
  31 ids, leaving zero gaps below the high-water mark. A realistic 500-order
  insert run grew the logical database from 3,566 to 10,625 pages (69% growth
  for ~232 real pages); a 60 s mixed run reached **518 MB main file for a ~1.6 MB
  SQLite-equivalent dataset (38 MB after the fix)**. The gap-inflated page
  count made checkpoint materialization and `<path>-sum` full rebuilds cost tens
  of ms (first checkpoint phase 2 28 ms / 5,777 pages; checksum fallback up to
  54 ms over 84k pages).
- **Synchronous lane GC under the main lock:** once no old-epoch snapshot pinned
  old lane files, `maybe_gc_lanes` truncated all old lanes while holding the
  publish lock; freeing ~200 MB of tmpfs lane pages took **46 ms** under the
  lock (`finish_incremental_checkpoint` in one trace: 49 ms of its 58 ms phase 3).
- **Per-engine lane quota:** `maybe_auto_checkpoint` compared the per-engine
  `lane_cursor` to the 64 MiB quota, so four writers could stage ~250 MB before
  one engine reached the limit, amplifying both checkpoint volume and disk use.

**Changes:**

- **Connection-local allocator spare batch:** `Engine.commit`/rollback return
  unused `[alloc_next, alloc_end)` ids to the engine; the next transaction on
  that connection reuses them while the shared epoch is unchanged. Transactions
  that allocate one page no longer create 31-id gaps.
- **Global lane footprint in shm v7:** the two unused rejected-FIFO fields in
  `SqlppShmLock` are replaced at the same offset (layout size unchanged,
  641,032 bytes) by `lane_bytes_total`; commits add committed lane bytes,
  checkpoints reset it (retained consolidated bytes on incremental; zero on
  full). `maybe_auto_checkpoint` uses `max(wal_foot, global_lane_bytes)` on lane
  staging, so the configured quota now applies across all writers.
- **Deferred lock-free lane GC:** full checkpoint rotates to a fresh own lane
  instead of truncating every lane under the main lock; incremental checkpoint
  no longer runs GC in phase 3. Old lanes are truncated outside the main lock by
  later commits once no old-epoch snapshot exists, with a CAS on the shared
  GC limit (`sqlpp_shm_gc_done`) so a newer checkpoint's GC request is not lost.
  Explicit `Engine.checkpoint` still performs best-effort GC after unlocking.
- **Cheaper checkpoint copy path:** sorted phase-2 jobs by page for locality and
  avoided the redundant page-buffer clone/CRC pass when reading committed
  versions (reuse the verified version CRC).

**Results (tmpfs, same 12-core host, `real_workload_bench.py` 4 workers, seed 42):**

| workload | pre-Pass-7 (`b02a3cb`) | Pass 7 phase 1 | change |
|---|---:|---:|---:|
| 10 s req/s (2 runs) | 5,084 / 5,158 | **5,444 / 5,189** | ~+3.8% mean |
| 10 s max latency | 105.7 / 129.5 ms | **31.1 / 31.9 ms** | **~−75%** |
| 10 s read max latency | 104.4 / 101.7 ms | **18.4–20.7 ms** | **~−80%** |
| 10 s write max latency | 105.7 / 129.5 ms | **30.8–31.9 ms** | **~−76%** |
| 10 s main file | 277 MB | **27 MB** | **~10× smaller** |
| 10 s run directory | 230–238 MB | **53–74 MB** | ~3.5–4× smaller |
| 60 s req/s | 2,532 | **2,609** | +3.0% |
| 60 s max latency | 131.2 ms | **31.2 ms** | **−76%** |
| 60 s main file | 518 MB | **38 MB** | **−93%** |
| 60 s run directory | 144 MB (sparse) | **97 MB** | −33% |
| `CHECKPOINT` job copy pages (typical) | 5,777 / ~29 ms | **~2,700 / ~15 ms** | ~2.1× fewer / faster |
| checkpoint phase 3 lock | ~9–58 ms (GC + metadata) | **2–7 ms** | mostly GC removed |

**Paired 60 s mixed tmpfs vs SQLite3 WAL after Pass 7 phase 1:** Sqlite++
**2,473 vs 2,187 req/s = 1.13×**; combined p50/p95 0.15/11.78 ms vs
0.04/15.41 ms; max latency **39.6 ms vs 49.0 ms** (previously 127.5 vs 64.4 ms);
read p50/p95 0.12/17.37 ms vs 0.03/19.92 ms; write p50/p95 0.17/0.43 ms vs
0.05/0.44 ms; 0 failed; invariants OK.

**Not yet in phase 1:** per-page WAL/lane payload delta or compression (full
4 KiB pages are still written per dirty page; the fix removed sparse allocator
gaps and bounded the lane footprint first). This is the next Pass 7 slice.

**Verification:** `blood check`, `blood lint` (0 findings), **155/155
Blood tests** (2 new: allocator spare reuse across transactions; global lane
quota across engines + deferred GC), differential 85 statements × 4 seeds,
23 Python + 10 Node + 11 Go driver tests, C ABI examples and header identical,
tmpfs soak (8 workers × 2 s: 13,202 commits, balance conserved), `perf_gate`
PASS (**7,242 req/s** vs min 600), site build unchanged.


### Pass 7 phase 2 (2026-12-30): framed page compression for lane and WAL-direct payloads

**Target:** reduce WAL/lane write amplification — pages are mostly zero padding
(B-tree/leaf/index pages use a small prefix; ~79% zero bytes in sampled lane
payloads), yet every dirty page previously wrote a full 4 KiB.

**Changes:**

- **Page frame codec** (`sqlpp_page_encode`/`sqlpp_page_decode` in `engine/native/shm_lock.c`,
  pure memory): 8-byte frame header (`magic`, stored `payload_len`) + PackBits-
  style RLE payload. Runs >= 3 bytes become 2-byte repeat tokens; literal runs
  up to 128 bytes use 1-byte control. If the compressed payload is not smaller
  than 4096 bytes, a raw frame stores the original page (header + 4096).
- **Lane staging (`LANE_VERSION` 2→3):** dirty pages are encoded into frames in
  the per-engine lane file; version offsets/WAL lane records point at frame
  starts, so WAL/idx/ring formats are unchanged. `Engine.lane_cursor` tracks
  physical frame bytes while `lane_logical` preserves logical (uncompressed)
  quota/API accounting (`Engine.lane_bytes`, global shm quota) so checkpoint
  frequency stays stable. Checkpoint compaction re-encodes retained versions
  into the consolidated lane; reads decode frames via `read_frame_page` (single
  read) and verify CRC on the reconstructed full page.
- **WAL-direct (`WAL_FORMAT_VERSION` 1→2):** shared WAL-direct prebuilt/fallback
  page records and non-shared `publish_tx` page records now carry framed page
  payloads; scanners accept variable `KIND_PAGE` lengths for format >= 2 and
  verify record CRCs over the frame bytes. Legacy format 0/1 WALs still open
  and replay raw 4096-byte page records (engine tracks `wal_format`; writes on a
  legacy WAL stay raw until the next checkpoint writes format 2).
- Tests updated/added: incompressible lane growth test, lane frame
  compressed/raw round-trip + reopen, WAL-direct frame round-trip/WAL size, and
  dynamic crash-injection cuts over compressed record boundaries; lane CRC
  corruption test flips a frame payload byte.

**Results (tmpfs, 12-core host, 4 workers, seed 42):**

| metric | Pass 7 phase 1 | Pass 7 phase 2 | change |
|---|---:|---:|---:|
| 10 s lane file bytes (2 runs) | 49.0 / 40.8 MB | **12.8 / 11.8 MB** | **~3.5–3.8× smaller** |
| 10 s run directory (2 runs) | 69–77 MB | **41–42 MB** | ~1.7× smaller |
| 10 s req/s (2 runs) | 5,449 / 5,366 | 5,262 / 5,234 | ~−3.0% (encode/decode CPU) |
| 10 s combined p95 | 5.16–5.41 ms | 5.48–5.51 ms | within ~6% |
| 10 s max latency | 25.4–25.9 ms | 28.5–30.0 ms | +3–4 ms (checkpoint decode) |
| Paired 60 s req/s | 2,473 vs 2,187 (SQLite, 1.13×) | **2,604 vs 2,266 (1.15×)** | throughput recovered/noise |
| Paired 60 s max latency | 39.6 vs 49.0 ms | **29.4 vs 66.3 ms** | still better than SQLite |
| Paired 60 s combined p95 | 11.78 vs 15.41 ms | **12.48 vs 14.66 ms** | better |
| WAL-direct unit fixture (2 pages: zero-heavy + incompressible) | 64 + 2×(32+4096) + 32 = 8,288 B | **< 5,200 B** (one compressed frame + one raw frame) | ~1.6×+ |
| Zero-heavy page lane slot | 4,096 B | ~8 + RLE (typically < 200 B) | ~20× per page |

**Trade-off noted:** compression costs ~3% tmpfs throughput in the short 10 s
run due to encode/decode CPU; the 60 s paired run remains ahead of SQLite3
(1.15×) with lower tail latency. NVMe WAL-direct framing is covered by unit
tests and uses the same frame codec; an NVMe paired rerun is the honest next
measurement (NVMe spread ±15%).

**Verification:** `blood check`, `blood lint` (0 findings), **157/157
Blood tests**, differential 85 statements × 4 seeds, 23 Python + 10 Node + 11 Go
driver tests, C ABI examples and header identical, tmpfs soak (8 workers × 2 s:
29,373 commits, balance conserved), `perf_gate` PASS (**7,701 req/s** vs min
600), site build unchanged.


#### Pass 7 phase 2 NVMe validation (2026-12-30)

Quick paired rerun on the local encrypted-btrfs NVMe workspace
(`/home/hmh/sqlpp-nvme-bench`, 12-core host; NVMe spread/noise is high, VM/fsync
stalls produce multi-second max outliers in both engines):

- **WAL-direct write amplification (`SQLPP_QUOTA=0`, 12 workers × 10 s, seed
  42):** pre-phase-2 binary (raw 4 KiB page records) wrote **214.9 MB** WAL for
  9,227 writes = **23.3 KB/write**; current framed/compressed binary wrote
  **76.0 MB** for 8,404 writes = **9.0 KB/write** (**~2.6× fewer WAL bytes per
  write**). Host throughput on these short runs varied (~1,850–2,050 req/s), so
  the per-write ratio is the meaningful number.
- **Paired mixed OLTP vs SQLite3 WAL (12 workers × 30 s, seed 42, startup
  excluded):** Sqlite++ **1,468 req/s** vs SQLite3 **306 req/s = 4.80×**;
  combined p50/p95 5.71/19.17 ms vs 2.65/26.77 ms; max latency 4,107 ms vs
  10,754 ms; read p50/p95 0.36/6.78 ms vs 0.04/2.81 ms; write p50/p95
  12.68/23.64 ms vs 4.81/236.51 ms; retries/conflicts 57 vs 8 busy retries;
  0 failures, invariants OK. This confirms no real-disk regression from framed
  WAL-direct compression; absolute rates remain noisy on this host (documented
  ±15% NVMe spread).


### Pass 8 follow-up (2026-12-30): post-Pass-7/8 60-second NVMe app panel refresh

Re-ran the three 60-second application panels on main after Pass 7 phase 2 and
Pass 8 (local encrypted-btrfs NVMe workspace `/home/hmh/sqlpp-nvme-bench`,
12-core host, seed 42, same methodology as the 2026-12-28 panel; checkpoints,
backup/restore and invariants verified):

- **Python mixed OLTP (12 workers × 60 s, startup-excluded):** Sqlite++
  **1,552 req/s** (93,208 requests; 51,285 reads / 41,923 writes; retries 91;
  failures 0; combined p50/p95 7.93/16.72 ms; read p50/p95 0.45/16.36 ms; write
  p50/p95 11.35/16.95 ms; max 3,003 ms; invariants OK, orders 46,923) vs SQLite3
  WAL **343 req/s** (20,684 requests; 11,345 reads / 9,339 writes; retries 0;
  combined p50/p95 3.74/95.46 ms; read p50/p95 0.05/4.31 ms; write p50/p95
  4.91/432.97 ms; max 4,541 ms; orders 14,339) = **4.52× throughput**
  (previous 2026-12-28: 1,074/276 = 3.89×; P1c 1,104/306 = 3.61×). Sqlite++
  has lower p95/write-tail/max; SQLite keeps lower combined p50 and read p95.
- **Go direct stress (16 writers × 3,000 client goroutines × 60 s, NVMe):**
  Sqlite++ **1,706 req/s** (106,123 requests; 58,143 reads / 47,980 writes;
  retries 4,231; 0 failures; p50 1.69 s, p95 **2.40 s**, p99 3.72 s, max
  **5.18 s**; invariants OK) vs SQLite3 Go **291 req/s** (20,255 requests;
  retries 6; p50 7.13 s, p95 27.88 s, p99 40.56 s, max 67.97 s) = **5.86×
  throughput / 11.62× lower p95 / 13.11× lower max** (previous 2026-12-28:
  857/322 = 2.67×).
- **FastAPI strong stress (16 uvicorn workers × 3,000 k6 VUs × 60 s, 10,000
  accounts, mixed, `SQLPP_LANE_QUOTA=8388608`, NVMe):** Sqlite++
  **145,045 requests / 2,351 req/s** (0 failed checks; avg 1.24 s, p95 2.26 s,
  max 4.74 s; 29,382 orders) vs SQLite3 WAL **21,545 requests / 291 req/s**
  (0 failed; avg 9.32 s, p95 24.18 s, max 48.37 s; 4,814 orders) = **8.07×
  throughput / 6.73× more requests / 10.7× lower p95 / 10.2× lower max**;
  balance 10,000,000,000 conserved, checkpoint during traffic Done,
  backup/restore PASS (previous 2026-12-28: 1,580/280 = 5.64×). Both stacks
  crossed the k6 p95<1.5 s threshold because 3,000 VUs saturate the 12-core
  host; contention stress example, not a latency SLO.


### Pass 9 (2026-12-30): hot-key commutative leaf merges and retry-tail observability

**Target:** the remaining Snapshot conflicts on a hot key. The base three-way
leaf merge only combined *disjoint* keys or *new* keys, so two concurrent
updates to the same hot account/product row, or two concurrent inserts
extending the same secondary-index rowid list, still conflicted and retried the
whole transaction.

**Changes:**

- **Secondary-index rowid-list union:** `index_insert_tree` marks the final-level
  index leaf pages it writes; `btree_merge_leaf_values` may merge a same-key
  change there only when all three inline values decode as strictly sorted
  `u64` rowid lists and both sides are pure additions relative to `base` with
  disjoint new rowids (sorted union). Removals, malformed/unsorted lists,
  overflow values (`>1024 B`, i.e. >128 rowids) and overlapping rowids still
  return `.Conflict`. Table-row pages are never eligible for this path.
- **Commutative additive row updates:** SQL `UPDATE t SET c = c ± ? WHERE pk = ?`
  (single assignment, integer target column, `RETURNING` absent) records a
  `RowDelta { page, key, col, delta, check bounds }` intent with the target
  leaf page. Eligibility requires the target column not to be any PK/index
  column, the table to have no FK constraints in or out, and every CHECK
  referencing the target column to reduce to simple column-vs-integer-literal
  bounds (compound/subquery/complex checks disable the optimization; bounds
  from multiple updates intersect). Merge succeeds only when `dirty` row bytes
  equal `base` row bytes changed by exactly the summed delta for that key, and
  `latest[col] + delta` stays inside the CHECK bounds; otherwise conflict.
  Multiple deltas on one row/transaction are summed; savepoint rollback
  restores both delta and index-leaf hint state. Serializable transactions
  remain strict page-level, and same-key table changes that are not additive
  deltas (including non-additive `SET c = ?`) still conflict.
- **Retry-tail benchmark surface:** `sqlpp --bench-writers` adds a `delta`
  phase (16 workers increment one hot row with `val = val + ?` and CHECK
  `val >= 0`, verifying the final sum) and reports per-transaction `p50`/`p99`
  latency on every multiwriter line (mean worker p50, worst worker p99).
  Existing auto-commit/driver retry policies are unchanged.
- **Tests:** 6 new Blood tests (index rowid-list concurrent inserts vs overlap
  and removal, commutative integer UPDATE merge + CHECK-bound conflict,
  complex-CHECK/DELETE/Serializable rejection, savepoint stale-intent drop,
  concurrent two-account transfers preserving the sum); suite **166 Blood
  tests**.

**Results (tmpfs `/dev/shm`, 12-core host; baseline = `ea6e901` in a clean
worktree, same benchmark harness copied to both):**

- **Hot-row delta (`SQLPP_BENCH_DIR=/dev/shm sqlpp --bench-writers 16 2000`,
  median-of-3 paired runs):** baseline delta committed 32,000 tx with
  **71,241 conflicts / 103,241 attempts** and **p99 15.7 ms**; Pass 9 committed
  the same 32,000 tx with **0 conflicts / 32,000 attempts** and **p99 8.3 ms**
  (**−47% p99**, no retry work). Throughput stayed in the single-hot-page
  commit-lock band (~14–22k tx/s paired; noise dominated by commit
  serialization), while `disjoint`/`ranges`/`hot` modes were within noise
  (median 166k / 147k / 14k tx/s vs 167k / 144k / 13k).
- **Concurrent balance transfers (`benchmarks/soak_test.py --workers 8 --seconds
  3 --accounts 2 --kill-every 0`, 3 runs, tmpfs):** median baseline
  **20,936 commits / 3 s (~6,979 tx/s)** with **17,122 conflicts**, exact sum
  2,000, min ≥ 0; Pass 9 **101,533 commits / 3 s (~33,844 tx/s)** with
  **0 conflicts**, **4.85× commits**, exact sum 2,000, min ≥ 0. Transfers
  update a hot account pair on one leaf with additive `-?`/`+?` deltas, so both
  sides merge without retrying.
- **32-account kill/respawn soak (`--workers 8 --seconds 3 --accounts 32
  --kill-every 0.4`, single verification run):** baseline 37,645 commits /
  13,024 conflicts; Pass 9 38,213 commits / 0 conflicts; 7 kills, 29
  checkpoints done, 0 busy, row count 32 sum 32,000 preserved.
- **No mixed-workload regression:** Go direct stress (`--writers 16 --clients
  3000 --duration 10s --seed 42`, median-of-3): baseline 5,728 req/s /
  6,047 retries / p95 779 ms vs Pass 9 5,653 req/s / 5,992 retries / p95
  789 ms (within host noise; structural leaf splits on append-heavy orders
  still dominate remaining retries). Python mixed (`--workers 4 --duration
  10 --seed 42`, 2 runs): baseline 4,880/5,241 req/s with 33/17 retries vs Pass
  9 5,151/5,311 req/s with 10/9 retries (p95 5.6–5.7 vs 5.3–5.5 ms, failures
  0, invariants OK).

**Verification:** `blood check`, `blood lint` (0 findings), **166/166
Blood tests**, differential 85 statements × 4 seeds, 24 Python + 10 Node + 11
Go driver tests, C ABI examples and header identical, tmpfs soak (8 workers ×
3 s, exact sum/min), `perf_gate` PASS (~7k req/s vs min 600), site build green.

**Limits:** commutative merge applies only to Snapshot transactions and only to
inline leaves; structural changes (leaf/root splits, catalog/freelist writes,
DDL, VACUUM), DELETE of a base key, rowid-list removals/overlap/overflow,
tables with FKs, target columns that are indexed, complex CHECKs, and
non-additive assignments still conflict and retry. Explicit-transaction callers
continue to own retry budgets/backoff; auto-commit keeps its 16-attempt
jittered exponential backoff.


### Pass 10 (2026-12-30): freelist-only page-0 commits no longer block leaf merges

**Target:** false structural conflicts in insert-heavy workloads. `resolve_conflicts`
rejected *every* leaf merge when the competing commit had also rewritten catalog
page 0 (`latest_tx(p) == latest_tx(0)`), including commits whose only page-0
change was freelist bookkeeping (shared freelist claims/pushes and non-shared
freelist flushes write just the free-list head at bytes 8..16). Hot indexed
inserts claim freed pages constantly, so otherwise-mergeable disjoint leaf
updates conflicted and retried.

**Changes:**

- **Freelist-head-only page-0 relaxation:** when the competing commit touched
  page 0, leaf merge is now allowed iff page 0 at `baseline` and at the
  competing txid differ *only* in bytes 8..16 (the free-list head;
  `page0_free_head_only_change`). Any other byte difference — DDL, catalog/root
  rewrites, VACUUM — still conflicts exactly as before. All existing leaf-merge
  validations (inline leaves, key-set/order checks, disjoint/additive/rowid-list
  rules, free-version and structural-txid guards) are unchanged.
- **VACUUM structural marker:** `exec_vacuum` bumps a trailing u64 marker in
  page 0 (last 8 bytes, only when `catalog_logical_len <= PAGE_SIZE - 8`, so
  logical catalog bytes are never overwritten) so a concurrent VACUUM whose
  rebuilt catalog happens to byte-match the baseline catalog can never be
  mistaken for a freelist-only commit. New `catalog_logical_len` helper in
  `storage.blood` (logical encoding factored out of `encode_catalog`).
- **Tests:** 1 new Blood test (freelist claim commit + concurrent disjoint leaf
  insert merges; the pre-existing VACUUM-conflict test still passes via the
  marker). Suite **167 Blood tests**.
- **Evaluated and reverted:** right-edge leaf-split shape changes (parking only
  the new entry, or the old maximum + new entry, in the fresh right leaf),
  concurrent right-edge internal-split coalescing, and split-rebase of insert
  conflicts onto a latest split were prototyped. They intermittently lost rows
  under the 16-writer `queue` workload (`DELETE` affecting 0 rows for a
  previously committed row, ~1 in 20 runs) and regressed Go stress, so none of
  them shipped; the shipped change is only the page-0 guard relaxation above.

**Results (tmpfs `/dev/shm`, 12-core host; baseline = `bbcca71` clean worktree):**

- **`mw_probe.py` (`--workers 8 --txns 300 --per-tx 8 --repeat 2`, median):**
  `ins_indexed` conflicts/tx **0.32 → 0.18 (−44%)** (776 → 435 conflicts per
  repeat); `upd_disjoint` 0.00 both; `ins_auto`/`ins_autoinc`/`queue` within
  noise (0.12→0.15 / 0.18→0.19 / 0.13→0.20). Indexed inserts claim freelist
  pages per row, so they benefit most from the relaxation.
- **Hot Python mixed (`real_workload_bench.py --workers 4 --duration 5
  --accounts 1 --products 2 --seed-orders 100`, 2 runs):** retries/conflicts
  **3,233/3,737 → 1,925/2,186 (−42%)**, req/s 2,189/3,031 → 2,331/3,187
  (+5–6%), failures 0, invariants OK. Normal mixed (5,000 accounts): parity
  (4,120/4,171 → 4,223/4,154 req/s, retries ≤15).
- **`--bench-mw2 16 300` (median-of-3):** parity within noise overall
  (ids conflicts 162→135; auto/indexed/queue/mixed rates within ~5%).
- **Go direct stress (`16 writers × 3,000 clients × 10 s`, median-of-3):**
  parity (4,260 → 4,266 req/s; retries 4,334 → 4,419; p95 1,206 → 1,231 ms).
  Append-heavy order inserts still split leaves/internal pages, which remain
  the dominant remaining conflict class there. One of six paired runs (new)
  had 3 exhausted-retry failures with balance/stock/order invariants exact
  (writer-starvation flake under load; the same class was observed on the
  baseline historically).
- **Stability:** 25 consecutive `--bench-mw2 16 300` runs on the new binary
  with 0 worker failures.

**Verification:** `blood check`, `blood lint` (0 findings), **167/167
Blood tests**, differential 85 statements × 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak, site build green.

**Limits:** the relaxation only unblocks leaf merges when the competing
commit's page-0 change is exclusively the free-list head. True structural
changes (leaf/internal/root splits that move base keys, DDL, VACUUM — now
marker-guarded — catalog/root rewrites) still conflict. If a VACUUM catalog
logically fills page 0 (`catalog_logical_len > PAGE_SIZE - 8`) the marker is
skipped and the byte-identical-catalog corner is treated as a freelist-only
change (leaf key-set/order checks and the free-version guard still apply).


### Pass 11 (2026-12-30): dirty-side delete merging on a shared leaf

**Target:** the steady-state insert+delete queue conflict class. The three-way
leaf merge previously rejected any base key missing from the dirty page, so a
transaction that deleted old queue rows could not commit if a concurrent
transaction inserted disjoint new rows into the same leaf. `DELETE` therefore
serialized with inserts in hot leaves.

**Changes:**

- **Leaf delete intents:** `delete_node` records `LeafDelete { page, key }` in
  `WriteTx.leaf_deletes` (savepoint snapshots clone/restore the list).
- **Delete-aware three-way merge:** when a base key is absent from `dirty` and
  still present *unchanged* in `latest`, and a real delete intent for that page
  and key exists, the merge applies the dirty deletion while combining latest
  additions/updates on the same leaf. If latest changed that key, if there is no
  delete intent (a key merely moved by a split/rebalance), if both sides
  removed/moved the key, or if a delete races an update/move on the same key,
  the merge still returns `.Conflict`. Split layout and page allocation are
  unchanged.
- **Tests:** 2 new Blood tests (`disjoint deletes merge with concurrent inserts
  and updates`; `split-moved keys conflict and deletions preserve sibling
  rows`), suite **169 Blood tests**.

**Results (tmpfs `/dev/shm`, Pass10 head `32e6293` vs Pass 11):**

- **`mw_probe.py --workload queue --workers 8 --txns 300 --per-tx 8 --repeat 2`
  (two paired runs):** conflicts/tx **0.23 → 0.06** (560 → 149 conflicts) and
  **0.21 → 0.06** (494 → 144), ~**−72% conflicts**; throughput **9,508 →
  14,279 tx/s** and **11,153 → 12,917 tx/s** (+16–50%, host spread).
- **`--bench-mw2 16 300` queue (base n=3 vs Pass11 n=5 valid runs):** conflicts
  **362 → 312 (−14%)**, attempts **5,162 → 5,112**, throughput **28.0k → 29.8k
  tx/s (+6%)**; ids/auto/indexed phases within host noise. One Pass11 `--bench-mw2`
  run hit the pre-existing queue worker failure also reproduced on the baseline
  (`DELETE` rowcount 0 under high-concurrency Python driver timing); the two new
  Blood tests pin the merge safety rules deterministically.
- **Normal Python mixed (4 workers × 5 s):** parity (6,362 → 6,576 req/s;
  retries 10 both; p95 4.07 → 4.02 ms).

**Verification:** `blood check`, `blood lint` (0 findings), **169/169
Blood tests**, differential 85 statements × 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak (32-account kill/respawn + 2-account hot transfers), site build green.

**Limits:** only dirty-side deletes of keys unchanged in latest merge. Latest-
side deletes (a delete committed by the competing transaction while the dirty
side adds/updates other keys) still conflict, as do delete-vs-update on the
same key, split/rebalance-moved keys, and structural split/root conflicts.


### Pass 12 (2026-12-30): split-aware leaf merge within latest parent bounds

**Target:** `la_missing` conflicts where a competing commit split a leaf,
moving some base keys to the new right sibling, while the dirty transaction
updated/added lower-range keys on the left leaf. The old merge rejected the
whole page as soon as any base key was absent in latest, even if all dirty
changes belonged safely to the left leaf's new range.

**Changes:**

- **Parent hints:** `insert_rec` records each visited page's immediate parent
  page id (0 for root) in `WriteTx.leaf_parents` (savepoint snapshots
  clone/restore).
- **Split-aware three-way merge:** a base key present unchanged in `dirty` and
  absent from `latest` is now dropped (accepted latest split/move) only when
  the leaf has a non-root parent, the dirty side did not record a delete intent
  for that key, and every merged key fits the latest parent's separator bounds.
  Parent bounds are read from the latest version only when the parent changed
  after the snapshot; root-leaf splits still conflict (catalog root changes).
  Additions outside the left leaf's new range, latest-side deletes, dirty
  delete-vs-update races, `la_full` merged-page overflow and all structural
  split/internal/root conflicts still return `.Conflict`. Split layout and page
  allocation are unchanged.
- **Tests:** 2 new Blood tests (`split-aware merge keeps dirty updates and
  rejects moved additions`; `root-leaf split still conflicts`), suite **171
  Blood tests**.

**Results (main `b3752d3` = Pass 11 vs Pass 12, tmpfs `/dev/shm`):**

- **`mw_probe.py` (8×300×8, repeat-2):** `queue` conflicts **0.06 → 0.05**
  (148 → 125, −16%) with 10,380 → 13,102 tx/s; `ins_indexed` conflicts
  **0.19 → 0.18** (457 → 438, −4%) with 2,521 → 3,360 tx/s (host variance);
  auto/autoinc/explicit within noise; `upd_disjoint` 0 both.
- **Go direct stress (16×3000×10 s, median-of-3):** parity — 5,169 → 5,145
  req/s, retries 5,571 → 5,536, p95 896 → 902 ms, p99 1,312 → 1,384 ms;
  balance/stock/order invariants exact, and the three Pass 12 runs had 0
  failures while baseline runs 2/3 hit the pre-existing retry-starvation flake
  (2 and 5 exhausted transactions).
- **Limits:** split-aware dropping only helps when dirty additions stay inside
  the left leaf's new range and the parent is non-root; additions that belong to
  the new right sibling still conflict, as do `la_full` merged-page overflow and
  index/root structural splits.

**Verification:** `blood check`, `blood lint` (0 findings), **171/171
Blood tests**, differential 85 statements × 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak (32-account kill/respawn + 2-account hot transfers), site build green.


### Pass 13 (2026-12-30): route split-out-of-range dirty additions to the right sibling

**Target:** remaining split-aware conflicts where dirty new keys exceed the
left leaf's new latest parent separator and belong to the newly created right
sibling. Pass 12 conflicted to avoid placing out-of-range keys in the left leaf.

**Changes:**

- **Right-sibling redirection:** `merge_leaf_parent_redirect` partitions merged
  entries by the latest parent bounds. Keys below the lower bound conflict; keys
  at/above the upper separator are merged into the latest immediate right
  sibling leaf (`parent` next child / rightmost) when they fall inside that
  sibling's own upper bound, do not duplicate existing sibling keys, and the
  combined sibling leaf still fits `PAGE_SIZE`. The updated sibling is written
  into the transaction's dirty map and marked `tx.merge_extra_pages`; parent
  pages are not rewritten and split layout/allocation are unchanged.
- **Publish accounting:** `publish_lane_tx` includes all `tx.dirty` pages and
  recomputes CRCs only when `merge_extra_pages` is set (normal merged commits
  keep precomputed CRCs); `np` respects `trim_pages` so VACUUM compaction is
  unaffected (caught by the existing freelist/VACUUM test).
- **Tests:** updated split-aware test verifies key 11 redirects into the sibling
  and survives reopen/integrity check; new duplicate-sibling test rejects a
  redirected duplicate key; suite **172 Blood tests**.

**Results (main `1fc34de` = Pass 12 vs Pass 13, tmpfs `/dev/shm`):**

- **Go direct stress (16×3000×10 s, median-of-3):** throughput 5,643 → **5,834
  req/s (+3.4%)**, retries 5,841 → **5,276 (−9.7%)**, p95 874 → **709 ms
  (−19%)**, p99 1,249 → **1,185 ms (−5%)**; balance/stock/order invariants exact
  and 0 failures in all three paired runs.
- **`mw_probe.py` (8×300×8, repeat-2):** within host noise (queue 0.04→0.05,
  indexed 0.18→0.18, auto/autoinc/upd parity); no regressions.
- **Limits:** sibling full/duplicate keys, keys outside the sibling's own upper
  bound, keys below the left lower bound, root splits and `la_full` merged-page
  overflow still conflict.

**Verification:** `blood check`, `blood lint` (0 findings), **172/172
Blood tests**, differential 85 statements × 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak (32-account kill/respawn + 2-account hot transfers), site build green.


### Pass 14 (2026-12-30, experimental trade-off): la_full table-leaf split merge

**Target:** `la_full` conflicts where dirty and latest each fit a full leaf, but
their merged table rows exceed `PAGE_SIZE` by one or more entries.

**Changes:**

- **Overflow split in resolve:** after split-aware redirection, an overflowing
  merged **table** leaf (index leaves still conflict) is split into balanced
  left/right leaves. The new right page id comes from the transaction's attached
  shared allocator spare batch (engine spare cursor advanced; no shm lock taken
  under the commit lock). The latest parent internal page is updated with the
  new separator/child and published with the new page via `merge_extra_pages`.
  Root leaves, full parents, missing spare pages, quota violations, duplicates
  and index leaves fall back to `.Conflict`.
- **Publish accounting:** `merge_extra_pages` is now an id list; `publish_lane_tx`
  keeps the original staged `dirty_pages` order/CRCs and appends only the new
  parent/right pages so normal merged commits keep precomputed CRCs; `np` still
  respects `trim_pages`.
- **Tests:** new overflow split test (near-full right table leaf, two concurrent
  large inserts -> split + parent update + reopen/integrity/later insert); suite
  **173 Blood tests**.

**Results (main `c682f26` = Pass 13 vs Pass 14 table-only split, tmpfs):**

- **Go direct stress (16×3000×10 s, median-of-3):** retries **4,680 → 1,726
  (−63%)**, p99 **1,387 → 1,288 ms (−7%)**, but throughput **5,071 → 4,721
  req/s (−7%)**, p50 **544 → 587 ms (+8%)**, p95 856 → 873 ms (+2%); invariants
  exact, 0 failures both.
- The retry reduction is real, but the extra parent/right page work happens
  inside the global commit lock (whereas baseline conflicts/retries run outside
  the lock in parallel), so this is a **trade-off** rather than a net throughput
  win. Kept as an experimental branch; default `main` remains Pass 13 optimized
  for throughput.

**Verification:** `blood check`, `blood lint` (0 findings), **173/173
Blood tests**, differential 85 statements × 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak, site build green.


### Pass 15 (2026-12-30): stability correctness hardening (deferred-free page conflicts)

**Target:** rare lost committed rows on the 16-writer insert+delete `queue`
workload: a previously committed 8-row transaction vanished entirely between
checks, surfacing as `DELETE ... rowcount=0` on old-row cleanup (and matching
the historical "queue count flake" noted in Pass 4 B1).

**Root cause:** shared mode defers stamping freed pages into `tx.dirty` until
`prepare_shared_freelist`, which runs *after* `resolve_conflicts`. When a
transaction deleted a key, underfilled a leaf, merged its right sibling into the
left leaf and queued the freed right page in `tx.free_pending`, a concurrent
writer could modify that right page after the transaction's snapshot. Conflict
validation only inspected `tx.dirty` pages, then the deferred FREE stamp
overwrote the newer right leaf while the merged sibling still held the stale
pre-change content, dropping the newer committed rows. The fix was proven by
instrumenting a failing database's WAL/tx page history: a tx merged/freed page
`P` with stale contents, another tx committed new rows to `P`, and the freeing
tx committed with `P` stamped FREE.

**Changes:**

- **Deferred-free conflict guard:** in `resolve_conflicts`, before returning
  `.Clean`, any `tx.free_pending` page whose latest committed txid is newer than
  the snapshot baseline now aborts the transaction with `.Conflict`. A page
  being freed cannot be value-merged or rebased onto newer contents; the caller
  retries from a fresh snapshot. No WAL/on-disk format change.
- **Go stress retry classification:** the Go stress harness now uses
  `sqlpp.IsRetryable` for writes (also covering `SQLPP_TOO_MANY_SNAPSHOTS`) and
  retries transient retryable read statuses instead of counting them as hard
  worker failures; hard errors still fail the run.
- **Tests:** deterministic shared SQL regression test: 15 x 250-byte rows split
  into two sibling leaves; tx1 deletes `id=1` triggering right-sibling merge and
  free; tx2 inserts `id=16` into that right leaf and commits; tx1 must conflict,
  keep `id=16`, and a fresh retry delete + reopen/integrity check must succeed
  (fails on pre-fix code, passes now); suite **174 Blood tests**.

**Results (Pass 14 `4039bab` baseline vs Pass 15, tmpfs `/dev/shm`, 12-core
host):**

- **Python 16-process queue probe (16 x 300 tx/run, 8 inserts/tx + 8 deletes/tx
  after tx 60, explicit begin/commit, retry only on CONFLICT):** pre-fix failed
  within 1-2 runs with a whole 8-row transaction missing; Pass 15 passed
  **150/150 consecutive runs** (30 outer runs x 5 invocations, 720,000
  transactions) with 0 lost rows, 0 errors, exact retained windows on both the
  writer connection and a second shared connection.
- **`mw_probe.py` (`queue`, 8 x 300 x 8, repeat-2):** conflicts/tx **0.06 -> 0.05**
  (143 -> 109 conflicts), 12,521 -> 13,301 tx/s (host noise, no regression);
  full workload pass (upd_disjoint 0, ins_explicit 0.03, ins_auto 0.15,
  ins_autoinc 0.19, ins_indexed 0.18, queue 0.04 on the final single repeat).
- **Go direct stress (16 x 3000 x 10 s, median-of-5):** 5,394 req/s, retries
  1,944, p50 538 ms, p95 762 ms, p99 1,162 ms, max 1,566 ms, **failures 0**,
  invariant exact; one 60 s run: 174,285 requests, 78,748 writes, 4,001
  retries, **failures 0**, invariant exact. Go stress has no DELETE path, so
  these are stability/regression runs rather than a paired speed comparison;
  Pass 14's trade-off remains as documented.
- **Retry starvation audit:** the historical occasional stress failures (2 and
  5 exhausted transactions) did not reproduce on the fixed build across the
  60 s + five 10 s runs (0 failures) and all `mw_probe` workloads passed;
  retryable read/snapshot-pressure statuses are now retried by the stress
  harness, while hard errors remain failures.

**Verification:** `blood check`, `blood lint` (0 findings), **174/174
Blood tests**, differential 85 statements x 4 seeds, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS (8,012
req/s vs floor 600), tmpfs soak (8x5 s 32-account kill/respawn 22,296 commits
sum 32,000; 8x3 s 2-account hot transfers 99,607 commits sum 2,000), site build
green.

**Limits:** the conflict guard is deliberately conservative: a shared write
transaction that deletes/rebalances a page modified after its snapshot now
aborts instead of attempting stale sibling/free rebasing, so delete-heavy
conflicting workloads may retry more than before. Client retry policies remain
the caller's responsibility under unbounded contention (the Go stress write loop
still caps at 200 write attempts); no starvation condition was observed in this
pass.


### Pass 16 (2026-12-30): Blood 0.0.28 + Windows x64 platform support

**Target:** Windows x86-64 support alongside Linux, using the experimental
Blood 0.0.28 Windows toolchain archive.

**Changes:**

- **Toolchain:** `package.blood`/`package.lock` pin Blood **0.0.28**
  (`verify` tag `v0.0.28`, commit `c3b7430d`); CI `BLOOD_VERSION`, docs and site
  updated. Linux verification on 0.0.28: check, lint 0, 174/174 Blood tests,
  cdylib build.
- **Portable shm mapping:** `sqlpp_shm_map_path` maps the shm sidecar by path
  on both platforms (POSIX `open`+`mmap`; Windows UTF-8→UTF-16 `CreateFileW` +
  `CreateFileMappingW` + `MapViewOfFile`, `UnmapViewOfFile`); engine and shared
  tests use `shm_map_path` because Blood's Windows raw `i32` descriptor is a
  WinFd table index, not a Win32 HANDLE.
- **Win32 shim:** `OpenProcess`/`GetExitCodeProcess` PID liveness,
  `BCryptGenRandom`, `GetSystemTimePreciseAsFileTime`/`QueryPerformanceCounter`
  clocks, `Sleep`-based polling lock/sync waits with dead-owner reclaim (no
  futex), `YieldProcessor`; `Ffi.windows` links `bcrypt`; `Ffi.linux` keeps
  `-pthread`.
- **Portability fixes:** C ABI examples accept portable DB/backup paths;
  `mw_probe.py` passes the DB path explicitly to spawned Windows workers (the
  global `PATH` is not inherited across Windows spawn).

**Windows CI results (`.github/workflows/windows.yml`, windows-latest, Clang
20.1.8 from Blood 0.0.28 archive):**

- `blood check` pass; **174/174 Blood tests** pass (with the default 30 s test
  timeout raised to 120 s for Windows disk-heavy tests).
- CLI `sqlpp.exe` and C ABI shared library `libsqlpp.dll` + `libsqlpp.lib` build.
- Python driver: **24 tests** pass against `libsqlpp.dll`.
- Differential SQL smoke seed 42 passes against `sqlpp.exe`.
- Cross-process `mw_probe.py queue`: 4 workers × 40 txns × 4 pass.
- C ABI examples compile with `clang` and run against the import library.

**Windows driver follow-up (completed in Pass 20):** Node addon packaging and Go
cgo MinGW linker setup were finished in Pass 20. Linux verification for
this pass remains the full local matrix: check, lint 0, 174/174 tests,
differential 85 statements × 4 seeds, header identical, C examples, 24 Python
+ 10 Node + 11 Go drivers, `perf_gate` PASS, tmpfs soak, site build green.


### Pass 17 (2026-12-31): event-driven Windows shm lock/sync waits

**Target:** Windows commit lock handoff and group-commit waits previously fell
back to `Sleep(10)` / `Sleep(1)` polling after the atomic fast path; contended
writers could wait up to a full timeout before noticing an unlock.

**Changes:**

- **Named auto-reset events per shm mapping:** `sqlpp_shm_map_path` hashes the
  canonical Windows final path (`GetFinalPathNameByHandleW`) into two local
  session events (`Local\SqlppL_<hash>` for the main commit lock and
  `Local\SqlppS_<hash>` for group-sync sequence wakeups), registered in a
  fixed 512-entry SRW-locked table keyed by the mapping address; unmap closes
  and unregisters them. Event creation failure or table pressure falls back to
  timed `Sleep` polling transparently.
- **Wait/wake integration:** `sqlpp_shm_lock` waits on the lock event with a
  10 ms timeout (preserving periodic dead-owner reclaim); `sqlpp_shm_unlock`
  calls `SetEvent` after clearing `locked`/`owner`; `sqlpp_shm_sync_register`,
  `sync_done`, `sync_fail` and `sync_complete_all` wake the sync event;
  `sqlpp_shm_sync_wait` waits on the sync event while polling the sequence.
  Linux keeps futex wake/wait semantics unchanged.
- **Windows CI verification:** same Windows workflow (Blood 174 tests, CLI/DLL,
  Python 24, differential seed 42, C examples, cross-process `mw_probe queue`).

**Windows result (CI `windows-latest`, single `mw_probe queue` run, 4 workers ×
40 txns × 4):** **305 → 633 tx/s (2.08×)** versus the Pass 16 run on the same
workflow step (`queue conflicts/tx 0.01 → 0.07`, 0 errors, row counts exact).
Hosted-runner single samples are noisy; the structural win is replacing fixed
10 ms polling misses with immediate event wakeups on lock release and sync
completion. Linux behavior is unchanged (174 unit tests + all benchmarks/gates
pass); no on-disk format change.


### Pass 19 (2026-12-31): stability and SQL conformance hardening

**Target:** broaden SQLite differential coverage, close discovered ordering
mismatches, document the supported SQL surface and verify stability across the
crash/fault/soak suites before 0.1.0.

**Changes:**

- **ORDER BY ordinals:** `ORDER BY 1`/`2` integer literals now sort by the
  projected output column (with range validation 1..N) in non-aggregate and
  grouped/aggregate SELECTs, matching SQLite and the existing compound-query
  path. Added a Blood regression test.
- **Differential expansion:** `tools/differential_test.py` grows from 85 to
  **126 statements/seed** (extra joins, CTE, compound, functions, rowid/DDL/DML
  and randomized expressions); mismatch collection now reports all failures and
  handles SQL errors cleanly. CI runs **8 seeds** (1/7/42/99/2/3/5/8), Windows
  CI runs seed 42.
- **Documentation:** new `docs/SQL_CONFORMANCE.md` feature matrix, intentional
  semantic differences and explicit unsupported/limited syntax (recursive CTE,
  `GLOB`, `LIKE ... ESCAPE`, `GROUP BY` ordinal, window functions, triggers,
  FK `ON UPDATE`/deferred constraints, `ALTER ADD COLUMN DEFAULT`, etc.).
- **Tests:** new `Pass 19 ORDER BY column ordinals resolve projected columns`
  Blood test; suite **175 Blood tests**.

**Verification:** `blood check`, `blood lint` (0 findings), **175/175 Blood
tests**, differential **126 statements × 8 seeds**, C ABI header identical +
examples, 24 Python + 10 Node + 11 Go driver tests, `perf_gate` PASS, tmpfs
soak (32-account kill/respawn + 2-account hot transfers), crash/fault/model
suites included in Blood, site build green.


### Pass 20 (2026-12-31): Windows Node + Go driver parity

**Target:** complete the Windows x64 driver matrix left pending after Pass 16.

**Changes:**

- **Node N-API on Windows:** added tracked `node/binding.gyp` (links the MSVC
  import library copied to `node/libsqlpp.lib`) and `node/build.ps1` helper
  (`node-gyp rebuild`, copies `libsqlpp.dll` beside
  `node/build/Release/sqlpp.node`); `node/sqlpp.js` searches the Release path;
  `node/libsqlpp.lib` is git-ignored. Windows CI installs Node 22 and runs the
  **10** Node tests against the built addon.
- **Go cgo on Windows:** Windows CI installs/uses MinGW-w64 `gcc` (the Clang
  archive used by Blood is MSVC-targeted and can't consume Go's GNU linker
  scripts), passes `CGO_CFLAGS` include path and
  `CGO_LDFLAGS=-L... -l:libsqlpp.lib`; `go test ./...` passes **11** Go tests.
  `go/README.md` documents the Windows setup.
- **Windows CI** now runs Blood 174/175 tests, CLI/DLL, 24 Python, 10 Node,
  11 Go, differential smoke, cross-process queue probe and both C ABI examples.

**Verification:** Windows CI green (Node `10/10`, Go `ok sqlpp`, Python 24,
C ABI examples, 175 Blood tests); Linux local checks/tests/drivers/header/site
remain green; no engine/on-disk behavior changes.


### Pass 21 (2026-12-31): site + benchmark presentation refresh

Reworked the Astro landing site around the same black/red typographic language
as blood-lang.org (Anton lockup, ink grain, stamped highlights, rail-sectioned
ledger layout). Benchmark metadata now lives in `site/src/data/benchmarks.ts`
with explicit `vs SQLite3` and `same-engine` groups, recorded dates, sample
caveats, strongest numbers first and the honest 1.15× mixed-tmpfs weak spot kept
visible. No new benchmark numbers were invented; existing documented runs are
labeled single-sample/median and dated. Linux + Windows support, 175/175 tests,
45 driver tests, 126×8 differential and SQL conformance matrix are now reflected
on the site; limits copy was corrected (Windows is supported, SQL gaps match
`docs/SQL_CONFORMANCE.md`). Also added a strict-type comparison table against
SQLite3 (`site/src/data/types.ts` + `TypeCompare.astro`) covering BOOLEAN, UUID,
DATE/TIME/TIMESTAMP, JSON and DECIMAL with honest scope caveats. Promoted the
direct multi-writer write comparison (`benchmarks/compare_sqlite3.py`, 16
workers × 2,000 explicit tx, disjoint / ranges / hot leaf: NVMe single-sample
788 / 668 / 698 vs 158 / 159 / 156 tx/s = 4.20–4.99×, 0 conflicts vs 158–161M
SQLite busy retries) to the wide featured headline card and default benchmark
panel, labeled with the single-sample caveat and the much closer tmpfs history
(1.4–1.7× historical, 1.02–1.10× later paired run).



### Pass 24 (2027-01-02): Blood 0.0.30 toolchain upgrade

Upgraded the pinned Blood toolchain **0.0.28 → 0.0.30** (`package.blood`
toolchain, `verify` lock tag `v0.0.30` commit `c28f0905`, CI/release
`BLOOD_VERSION`, CONTRIBUTING, bug template, site quickstart). Blood 0.0.29
tightens capability wiring: `std.os.from_raw` now requires
`needs { std.os.Libc }`. Raw-descriptor helpers in `engine/engine.blood`
(`file_size_raw`, `read_into_raw`, `write_at_raw`, `truncate_raw`,
`sync_raw`, `lock_raw`, `unlock_quiet_raw`, `try_lock_raw`,
`rollback_tail_raw`, `close_raw`, ...) and their call chains through
`engine/`, `sql/`, `api/` and `cli/` now declare `std.os.Libc`; roots provide
it explicitly (`main` in `cli/main.blood`, every `@export` body in
`api/c_api.blood`/`api/c_api_state.blood`, and test `provide` blocks).
Blood 0.0.30 itself is a point release with no public `std`/`pkg` signature
changes (api-diff 0/0/0): staged-build constant-digest layout binding,
ownership tightening for rebinding lent locals, and a Clang 18+ floor only
for non-Windows AArch64 (our Linux x86_64 / Windows x64 targets keep the
Clang 16+ floor). No engine, SQL-dialect or on-disk format changes.

**Verification (Linux, Blood 0.0.30):** `blood check` ok, `blood lint` 0
findings, **175/175** Blood tests, release cdylib build with generated
header byte-identical to `include/sqlpp.h`, CLI build ok. Differential,
driver, perf-gate, soak and site verification run in CI (Linux + Windows).


### Pass 25 (2027-01-02): Blood 0.0.29/0.0.30 feature adoption audit

Audit of the Blood 0.0.29 + 0.0.30 (Pass 24 pin) language/toolchain surface
against this codebase, adopting what applies and recording why the rest does
not. No engine semantics, SQL dialect, or on-disk format changes.

**Adopted**

| Item | Adoption |
|---|---|
| `Ffi.links` (0.0.29) | `package.blood` migrated with the official `blood rewrite --pass ffi-links --apply` pass: unconditional `common` C source/flags plus per-target `linux` (`-pthread`) and `windows` (`bcrypt`) entries. Linux build verified locally; Windows link verified by CI. |
| `@sealed` struct (0.0.29) | `Engine` is now `@sealed` (constructed only in `open_engine`; all fields were already `priv`). Check + 175/175 tests pass. |
| `std.os.Libc` wiring (0.0.29) | Done in Pass 24 (compiler-verified propagation). |
| Scoped `check`/`test`/`build` (0.0.29), `OLDEST_CHECKOUT_PIN` floor 0.0.30, `BLOOD_ALIGNAS` header emission, preserved host allocator in cdylib | Automatic with the 0.0.30 pin; generated `include/sqlpp.h` byte-identical (Pass 24). |
| Lexicon lint rules (0.0.29) | Enabled `lexicon: true` in `blood-lint.json`. Fixed its two code findings properly: `enum_none_variant` (`SubEval.None` → `SubEval.Absent`) and `default_boilerplate` (`DEFAULT_LANE_QUOTA` is now package-`priv`). Lint stays at 0 findings. |

**Evaluated and rejected (with reason)**

| Item | Reason |
|---|---|
| `@sealed` on `ShmLockSys` | Compiler rejects it: "`@sealed` is not allowed on an `extern service`" (tried, reverted). |
| `bool_param_flag` / `too_many_params` advice (7 + 11 findings, all on priv hot-path helpers such as `exec_select_ctx`, `publish_lane_tx`) | Refactoring into parameter structs is large churn on the commit/execute hot paths for advice-level signal; allow-listed in `blood-lint.json` and recorded here instead. |
| `forwarding_twin` advice (`Db.schema_sql`, `run_benchmark`) | Deliberate stable convenience APIs (2 internal callers of `run_benchmark`, driver-facing `schema_sql`); dropping them would churn callers for no behavior gain. Allow-listed. |
| `Vec.sorted_by_key` | No key-extraction site: `sort_full_rows` already uses std `sort_by` with the custom full-row comparator, which is the ORDER BY hot path. |
| `std.hash.crc32c_raw_u64` | CRC-32C (Castagnoli) is a different polynomial from the WAL/checksum CRC-32 (IEEE) used on disk; substituting it would break the format. The existing `std.hash.crc32`/`crc32_from` calls already use the std implementation. |
| `std.test.assert_contains` / `wait_until` mass adoption | Zero current uses and no polling sites in Blood tests; cosmetic churn across 175 tests for no behavior gain. Helpers remain available for new tests. |
| `std.mem.offset_of` | Engine offsets are documented file-format byte constants, not in-memory struct field offsets. |
| `Ffi.archives` (musl triples) / Android staticlib | No prebuilt native archives or Android target today; the C shim is built from source per platform. Revisit with arm64/musl artifacts. |

**Not applicable**

| Item | Reason |
|---|---|
| `std.Log.Sim` / logging | Engine uses no `std.Log`; diagnostics are `.stats` text. Adding a logging subsystem is a feature, not a migration. |
| `Poller` move-only, `CStr` scope-bound, `pal_watch_*` Libc rules | Grep-verified: none of these APIs are used in `engine/ sql/ api/ cli/`. |
| New first-party packages (`s3.sigv4`, `epub`, `bibtex`, html/xml/pdf), RSA/ECDSA crypto, UI/HTTP/gRPC packages | Not used by an embedded single-node database; adopting them would add dependency surface without benefit. |
| Traits (`@sealed` trait/service forms) | Codebase declares no traits. |

**Verification:** `blood check` ok, `blood lint` 0 findings (lexicon on),
175/175 Blood tests; release cdylib/CLI builds and header diff in CI
(Linux + Windows, plus release-artifact workflow). No benchmark numbers are
claimed for this pass: Pass 24's paired same-source measurement showed the
toolchain bump itself is performance-neutral within host variance.
