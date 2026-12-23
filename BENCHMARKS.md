# Sqlite++ Benchmarks — Methodology and Results

This document records the built-in benchmarks, the cross-process multi-writer
benchmark and scaling mode, and the SQLite3 comparison harness, with exact
commands, workload details, raw outputs observed on the development machine,
and their limitations.

Snapshot date: **2026-12-23**  
Environment: Linux `7.2.5-3-omarchy`, 12 logical cores, 13 GiB RAM, `/tmp` tmpfs
(~6.3 GiB free), Blood 0.0.19, Python 3.14.7 with SQLite **3.53.4**.  
Latest optimization state: prepared statements + parameter binding, header-only
incremental WAL refresh, in-place SQL `UPDATE` via `btree_put`, Snapshot
row-level leaf merge, and `--bench-scaling`.

## 1. Environment and build

```sh
blood build sqlpp.main -o /tmp/sqlpp
blood check
blood lint *.blood
blood test
```

Verification at this snapshot: `blood check` ok, `blood lint *.blood` **0
findings**, **79 tests passing**. All benchmark databases are temporary and
removed before/after phases.

## 2. Quick command reference

```sh
# Single-process built-in workload (400 rows, 10 stages)
/tmp/sqlpp --bench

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
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp

# Compare the same short multi-writer phases against SQLite3 WAL
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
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
bulk_insert: 400 ops in 18660 us (21436 ops/s)
ipk_point_select: 200 ops in 1773 us (112757 ops/s)
text_index_equality: 200 ops in 3106 us (64372 ops/s)
text_index_range: 50 ops in 22721 us (2200 ops/s)
composite_index_equality: 50 ops in 1479 us (33784 ops/s)
auto_commit_update: 100 ops in 10320 us (9689 ops/s)
join_group_aggregate: 5 ops in 2146 us (2328 ops/s)
subquery_derived_aggregate: 10 ops in 1305 us (7660 ops/s)
delete_range: 200 ops in 9866 us (20271 ops/s)
vacuum: 1 ops in 193 us (5159 ops/s)
```

Interpretation/limits:
- 400-row synthetic workload; useful for stage-level regression/smoke checks,
  not SQLite parity.
- `auto_commit_update` improved with in-place `btree_put` (was ~7,283 ops/s
  before this optimization on the same host/session; current ~9,689 ops/s).
- Each auto-commit statement opens/commits its own transaction; per-WriteTx
  page cache does not persist across statements.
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
   - Per attempt: bind values with `Prepared.bind` (no per-transaction SQL
     parsing), `Db.begin_tx(.Snapshot)` → `SqlTx.exec_prepared` (asserts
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

Fresh observed output (`TXNS=300`, M4y):

```text
scaling_disjoint: workers=1 txns=300 committed=300 conflicts=0 attempts=300 in 5826 us (51490 tx/s, speedup=100% vs 1 worker)
scaling_disjoint: workers=2 txns=300 committed=600 conflicts=0 attempts=600 in 10081 us (59515 tx/s, speedup=115% vs 1 worker)
scaling_disjoint: workers=4 txns=300 committed=1200 conflicts=0 attempts=1200 in 23099 us (51948 tx/s, speedup=100% vs 1 worker)
scaling_disjoint: workers=8 txns=300 committed=2400 conflicts=0 attempts=2400 in 72085 us (33293 tx/s, speedup=64% vs 1 worker)
scaling_disjoint: workers=16 txns=300 committed=4800 conflicts=0 attempts=4800 in 240514 us (19957 tx/s, speedup=38% vs 1 worker)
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
50, 2000) and `examples/compare_real_app.py`.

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
bench_app: workers=8 txns=50 think_us=2000 committed=400 conflicts=0 attempts=400 in 110520 us (3619 tx/s, avg_tx_latency=2169 us, max_tx_latency=2903 us)
real_app_sqlite3(immediate): committed=400 conflicts=0 attempts=400 in 1357620 us (294 tx/s, avg_tx_latency=13888 us, max_tx_latency=1232678 us)
```

| Metric | Sqlite++ | SQLite3 WAL | Advantage |
|---|---:|---:|---:|
| Throughput | 3,619 tx/s | 294 tx/s | 12.31× |
| Average transaction latency | 2,169 µs | 13,888 µs | 6.40× lower |
| Max transaction latency | 2,903 µs | 1,232,678 µs | 425× lower |
| Wall time | 110.5 ms | 1,357.6 ms | 12.3× |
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
  short, SQLite's single-writer cost is smaller. The earlier no-think short
  transaction benchmark still shows SQLite3 ~1.4–1.5× faster and Sqlite++ not
  yet scaling positively with worker count due its global commit lock.
- SQLite3 uses `busy_timeout=5000`, so lock waits are hidden inside
  `BEGIN IMMEDIATE` and reported latency includes queue waiting; Sqlite++
  workers use optimistic Snapshot transactions and merge/blocks only at commit.

Caveats: synthetic `usleep` think time; tmpfs; 16 workers on 12 cores; single
sample; SQLite3 `BEGIN IMMEDIATE` best practice vs optimistic snapshot
transaction; row count per worker=1 with shared leaf; forked Python startup vs
CLI exec; not measuring RSS or disk I/O.

## 6. Shared commit-path profiling (`--bench-profile`)

Command: `sqlpp --bench-profile [WORKERS] [TXNS]` (defaults 16 / 200). It runs
the `disjoint` explicit-update workload and times, per attempt, the three Db API
layers inside each worker:

- `begin_tx`: `Db.begin_tx(.Snapshot)` (shared lock + WAL refresh + snapshot slot)
- `exec_prepared`: `SqlTx.exec_prepared` (AST bind + SQL UPDATE execution)
- `commit_tx`: `Db.commit_tx` (shared lock wait + refresh/validate + WAL append/sync + publish)

Parent output also reports total wall time/tx/s. Fresh observed runs (after M4y: buffered header scan, adaptive spin-then-block
lock, snapshot registry protected by the main lock instead of its own extra
flock):

```text
=== 1 worker × 500 tx ===
bench_profile: workers=1 txns=500 committed=500 conflicts=0 attempts=500 in 8761 us (57064 tx/s)
  begin_tx: avg=3 us (22%)
  exec_prepared: avg=4 us (28%)
  commit_tx: avg=7 us (49%)
=== 4 workers × 300 tx ===
bench_profile: workers=4 txns=300 committed=1200 conflicts=0 attempts=1200 in 25457 us (47136 tx/s)
  begin_tx: avg=27 us (36%)
  exec_prepared: avg=6 us (8%)
  commit_tx: avg=42 us (55%)
=== 8 workers × 300 tx ===
bench_profile: workers=8 txns=300 committed=2400 conflicts=0 attempts=2400 in 72758 us (32985 tx/s)
  begin_tx: avg=63 us (28%)
  exec_prepared: avg=7 us (3%)
  commit_tx: avg=150 us (67%)
=== 16 workers × 300 tx ===
bench_profile: workers=16 txns=300 committed=4800 conflicts=0 attempts=4800 in 248300 us (19331 tx/s)
  begin_tx: avg=172 us (21%)
  exec_prepared: avg=10 us (1%)
  commit_tx: avg=613 us (76%)
```

| Workers | tx/s (parent) | begin_tx avg | exec_prepared avg | commit_tx avg |
|---:|---:|---:|---:|---:|
| 1 | 57,064 | 3 µs (22%) | 4 µs (28%) | 7 µs (49%) |
| 4 | 47,136 | 27 µs (36%) | 6 µs (8%) | 42 µs (55%) |
| 8 | 32,985 | 63 µs (28%) | 7 µs (3%) | 150 µs (67%) |
| 16 | 19,331 | 172 µs (21%) | 10 µs (1%) | 613 µs (76%) |

Before M4y (`1×500`: 45,627 tx/s, commit 9 µs; `16×300`: 17,126 tx/s,
commit 802 µs): single-worker throughput rose ~25%, 16-worker ~13%, and
2-worker disjoint scaling reached 115% vs one worker; 8/16 still degrade
because the remaining `<path>-lock` serialization/wakeup cost is cross-process
and still dominates (`commit_tx` 55–76%).

Interpretation:
- At one worker the path is balanced: commit ~49%, begin ~22%, SQL execution
  ~28%.
- Adding workers leaves `exec_prepared` tiny (1–8%) while `commit_tx` and
  `begin_tx` waiting grow; at 16 workers commit is 613 µs (76%) and begin
  172 µs (21%), mostly queueing on the shared lock.
- Buffered header scan (one ~128 KiB pread instead of per-record preads) and
  removing the extra `<path>-snaps` flock helped absolute latency; adaptive
  spin-handoff helps 2–4 workers but cannot remove serialization at 8–16.
- Remaining work: eliminate serialized `<path>-lock` commit ownership via
  mmap shared directory / blocked-wait / WAL lanes (prior file-syscall
  prototype regressed and was reverted).

## 7. SQLite3 WAL comparison

Harness: `examples/compare_sqlite3.py`. Same three phases, table names, seed
rows and transaction counts against SQLite 3.53.4 via Python stdlib `sqlite3`;
both sides use constant parameterized `UPDATE` SQL with `?` placeholders bound
per transaction (Sqlite++ prepares once per worker; Python `sqlite3` reuses its
connection statement cache for the constant SQL text).

```sh
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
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

### Paired fresh results (`16 workers × 2,000 tx`, 32,000 tx per phase)

SQLite++ output from the paired run:

```text
multiwriter_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1648748 us (19408 tx/s)
multiwriter_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1793043 us (17846 tx/s)
multiwriter_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 1901289 us (16830 tx/s)
```

SQLite3 WAL output:

```text
sqlite3_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=466785 attempts=498785 in 1177846 us (27168 tx/s)
sqlite3_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=505768 attempts=537768 in 1237990 us (25848 tx/s)
sqlite3_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=580382 attempts=612382 in 1296220 us (24687 tx/s)
```

| Phase | Sqlite++ tx/s | SQLite3 tx/s | Sqlite++ / SQLite3 | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `disjoint` | 19,408 | 27,168 | 0.71× | 0 | 466,785 |
| `ranges` | 17,846 | 25,848 | 0.69× | 0 | 505,768 |
| `hot` | 16,830 | 24,687 | 0.68× | 0 | 580,382 |

### Progress from optimization rounds (`16 × 2,000` paired snapshots)

| Phase | Pre-prepared baseline | Prepared statements | + header-only refresh, in-place UPDATE, leaf merge |
|---|---:|---:|---:|
| disjoint | 11,494 tx/s | 13,938 | 19,408 |
| ranges | 10,715 tx/s | 13,074 | 17,846 |
| hot | 4,783 tx/s | 5,710 | 16,830 |
| Sqlite++ conflicts (disjoint/ranges/hot) | 0 / 72 / 129,287 | 0 / 63 / 116,911 | **0 / 0 / 0** |
| Sqlite++ / SQLite3 ratio | 0.44/0.45/0.20 | 0.51/0.53/0.23 | **0.71/0.69/0.68** |

The latest combined round raised Sqlite++ throughput ~39% on disjoint
(13,938→19,408), ~37% on ranges (13,074→17,846) and ~195% on hot
(5,710→16,830) while eliminating all measured conflicts.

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

## 8. Reproducing and extending

```sh
blood check
blood lint *.blood
blood test

blood build sqlpp.main -o /tmp/sqlpp
/tmp/sqlpp --bench
/tmp/sqlpp --bench-writers 4 50
/tmp/sqlpp --bench-writers 16 2000
/tmp/sqlpp --bench-scaling 300

/tmp/sqlpp --bench-app 8 50 2000
/tmp/sqlpp --bench-profile 1 500
/tmp/sqlpp --bench-profile 16 300
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

Recommended next measurements after engine changes: repeat runs for
median/spread, physical-disk path, prepared plan/bind without AST clone,
persistent per-connection page/schema cache, shared-memory version directory
and per-writer WAL lanes to make disjoint throughput scale with workers, and
RSS/WAL-size tracking.
