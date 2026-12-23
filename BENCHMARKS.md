# Sqlite++ Benchmarks — Methodology and Results

This document records the built-in benchmarks, the cross-process multi-writer
benchmark, and the SQLite3 comparison harness, with the exact commands, workload
details, raw outputs observed on the development machine, and their limitations.

Snapshot date: **2026-12-23**  
Latest relevant commits: **`eb9d13f`** (`M4t: SQLite3 WAL multi-writer comparison harness`), **`83e2545`** (`M4s: cross-process multi-writer benchmark`), **`617a3c1`** (`M4q: page cache, benchmark, examples`).

## 1. Environment and build

| Item | Value |
|---|---|
| Host | Linux `7.2.5-3-omarchy` |
| CPU | 12 logical cores (`nproc = 12`) |
| RAM | 13 GiB (`free -h`), ~6.8 GiB tmpfs on `/tmp` with ~6.3 GiB free |
| Benchmark database files | `/tmp` (tmpfs, not a physical disk) |
| Blood toolchain | Blood 0.0.19 |
| Python / SQLite comparison | Python 3.14.7, stdlib `sqlite3` linked to SQLite **3.53.4** |
| Build | `blood check` ok · `blood lint *.blood` **0 findings** · **75 tests passing** |

Build the CLI used throughout this document:

```sh
blood build sqlpp.main -o /tmp/sqlpp
```

All benchmark databases are temporary and are deleted before/after phases. No
benchmark command touches a user database.

## 2. Quick command reference

```sh
# Single-process built-in workload (400 rows, 10 stages)
/tmp/sqlpp --bench

# Cross-process optimistic multi-writer benchmark:
#   sqlpp --bench-writers [WORKERS] [TXNS]
#   WORKERS default 4 (clamped to 1..16), TXNS default 50
/tmp/sqlpp --bench-writers 4 50
/tmp/sqlpp --bench-writers 8 1000
/tmp/sqlpp --bench-writers 16 2000

# Compare the same multi-writer phases against SQLite3 WAL
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

## 3. Single-process benchmark (`sqlpp --bench`)

Implemented in `bench.blood` (`run_benchmark` / `benchmark_report`); CLI entry in
`main.blood`. It opens a fresh temporary database `/tmp/sqlpp-bench-<pid>.db`
with `Db.open`, runs a fixed workload, prints integer microsecond timings, and
removes the database, WAL, lock, snapshot-registry and checksum sidecar files.

### Workload

Schema: 10 rows in `bench_groups(id INTEGER PRIMARY KEY, gname TEXT NOT NULL UNIQUE)`,
and `rows` rows (default 400) in
`bench_items(id INTEGER PRIMARY KEY, grp INTEGER NOT NULL, name TEXT NOT NULL, score INTEGER)`
with indexes on `name` and `(score, grp)`.

| Stage | Operations | What it measures |
|---|---:|---|
| `bulk_insert` | `rows` | Single explicit snapshot transaction inserting `bench_items` rows (auto-commit excluded) |
| `ipk_point_select` | 200 | `SELECT score FROM bench_items WHERE id = ?` via INTEGER PRIMARY KEY point lookup (auto-commit snapshot) |
| `text_index_equality` | 200 | TEXT secondary-index equality lookup on `name` |
| `text_index_range` | 50 | TEXT prefix-key range scan (`name >= 'item_10' AND name < 'item_20'`) with full predicate recheck |
| `composite_index_equality` | 50 | Two-column composite index equality (`score = ? AND grp = ?`) |
| `auto_commit_update` | 100 | 100 single-row `UPDATE ... WHERE id = ?`, each auto-commit retry/open/close |
| `join_group_aggregate` | 5 | `JOIN bench_groups` + `GROUP BY` + `COUNT`/`SUM` + `ORDER BY` + `LIMIT` |
| `subquery_derived_aggregate` | 10 | `IN (SELECT ...)` plus a derived table aggregate query |
| `delete_range` | `rows - rows/2` | Range `DELETE FROM bench_items WHERE id > half` |
| `vacuum` | 1 | Full database `VACUUM` rewrite/compaction |

Each stage is timed with `std.sys.Clock.now()` nanoseconds around its loop and
reported as `ops in us (ops/s)` with integer division.

### Observed output (400 rows, fresh run)

```text
bulk_insert: 400 ops in 18733 us (21352 ops/s)
ipk_point_select: 200 ops in 1670 us (119727 ops/s)
text_index_equality: 200 ops in 3174 us (63006 ops/s)
text_index_range: 50 ops in 20391 us (2451 ops/s)
composite_index_equality: 50 ops in 1363 us (36668 ops/s)
auto_commit_update: 100 ops in 13730 us (7283 ops/s)
join_group_aggregate: 5 ops in 1892 us (2641 ops/s)
subquery_derived_aggregate: 10 ops in 1153 us (8669 ops/s)
delete_range: 200 ops in 10577 us (18908 ops/s)
vacuum: 1 ops in 232 us (4291 ops/s)
```

Interpretation and limits:
- The workload is deliberately small (400 rows) and synthetic; it is useful for
  regression smoke checks and relative stage behavior, not SQLite parity.
- `auto_commit_update` is much slower per operation than point selects because
  every statement parses SQL and opens/commits its own transaction.
- A fresh per-WriteTx page cache exists inside each transaction, but auto-commit
  statements do not benefit from a long-lived cache across statements.
- `text_index_range` uses 8-byte order-preserving prefix buckets and rechecks
  full values, so same-prefix entries can cause over-fetch.
- Timings depend on host, `/tmp` filesystem (tmpfs in this environment), and
  CPU scheduling; small stages are noisy and no medians are computed here.

## 4. Cross-process multi-writer benchmark (`sqlpp --bench-writers`)

Implemented in `bench.blood` (`multiwriter_report`, `bench_worker_main`,
`mw_worker_run`, `mw_setup`) and `main.blood` (`--bench-writers`,
`--bench-worker`). It uses real processes and the production shared-mode
locking/snapshot registry (`Db.open_shared`), not in-process fake concurrency.

### Execution model

1. For each phase (`disjoint`, `ranges`, `hot`), the parent creates a fresh
   database at `/tmp/sqlpp-bench-writers-<pid>.db.<phase>` using `Db.open`
   (shared mode disabled for setup) and seeds the schema/rows (untimed).
2. The parent determines its own executable path with
   `std.sys.Process.self_path()` and builds one `std.sys.Command` per worker,
   invoking:
   ```sh
   sqlpp --bench-worker <db-path> <mode> <worker-id> <txns>
   ```
3. Workers are started concurrently with `std.sys.run_batch(cmds, workers)`
   (`width = workers`), capturing stdout/stderr and exit status.
4. Each worker opens `Db.open_shared(path)` and runs `txns` explicit snapshot
   transactions:
   - `Db.begin_tx(.Snapshot)` → `SqlTx.exec("UPDATE ... SET val = ... WHERE id = ...")`
     (fails unless `affected == 1`) → `Db.commit_tx`.
   - On `.Conflict`, the worker rolls into the next attempt (the consumed
     transaction releases its snapshot) and increments `conflicts`; `attempts`
     counts every commit attempt; `committed` is `txns` after all succeed.
   - Workers busy-retry with no backoff and no sleep.
5. Each worker prints a raw stats line `committed conflicts attempts elapsed_ns`;
   the parent validates exit code `0` and parses/aggregates the stats. Parent
   wall time includes process spawn/reap, SQL parsing/execution, locking, WAL
   refresh/append and commits. It does **not** include schema setup or cleanup.
6. Before and after each phase, the parent removes `<path>`, `-wal`, `-lock`,
   `-snaps` and `-sum` sidecars. A failure in any worker fails the benchmark; no
   partial result is printed for a failed phase.

### Phases and schemas

All worker SQL statements are SQL strings built with literal values (no prepared
statements/parameter binding); `tx_index` is 1-based inside each worker.

| Phase | Setup (by parent) | Worker `w` (0-based) updates |
|---|---|---|
| `disjoint` | One table per worker: `bench_mw_w1..bench_mw_wW (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)`, row `(1, 0)` in each | `UPDATE bench_mw_w{w+1} SET val = tx_index WHERE id = 1` — separate tables/B-tree pages |
| `ranges` | One shared table `bench_mw_shared (id INTEGER PRIMARY KEY, val INTEGER NOT NULL)` with rows `id = 1..W*T`, `val = 0` | For `tx_index = 1..T`: id `= w*T + tx_index`, updating each row once to `val = tx_index`; disjoint contiguous row ranges in one table |
| `hot` | One table `bench_mw_hot (...)` with `W` rows `id = 1..W`, `val = 0` | For each `tx_index = 1..T`: `UPDATE bench_mw_hot SET val = tx_index WHERE id = w+1` — each worker repeatedly updates its own row, but all rows occupy the same leaf page |

Key conflict semantics:
- Conflict detection is **page-level first-committer-wins** (`Engine.commit`
  validates the write set; SQL `UPDATE` deletes and re-inserts the row).
- `disjoint` should almost always have zero conflicts because each writer owns
  distinct table pages.
- `ranges` is row-disjoint but **not page-disjoint**: multiple workers can share
  a B-tree leaf page at range boundaries, and small row counts pack many ranges
  into the same leaf. Conflict counts therefore depend strongly on `W * T`
  relative to leaf capacity.
- `hot` intentionally puts disjoint rows on one leaf page, exposing page-level
  conflict amplification: workers conflict even though they update different
  rows.

### Scaling results (separate runs)

Each row is an independent run of one `WORKERS` × `TXNS` configuration on a fresh
temp database per phase. `Attempts / commit = attempts / committed`.

| Workers × txns | Phase | Committed | Conflicts | Attempts | Attempts/commit | Time (µs) | Throughput |
|---|---:|---:|---:|---:|---:|---:|---:|
| 4 × 50 | disjoint | 200 | 0 | 200 | 1.00× | 8,628 | 23,178 tx/s |
| 4 × 50 | ranges | 200 | 231 | 431 | 2.16× | 11,615 | 17,218 tx/s |
| 4 × 50 | hot | 200 | 243 | 443 | 2.22× | 10,591 | 18,883 tx/s |
| 8 × 200 | disjoint | 1,600 | 0 | 1,600 | 1.00× | 90,855 | 17,610 tx/s |
| 8 × 200 | ranges | 1,600 | 10 | 1,610 | 1.01× | 88,780 | 18,021 tx/s |
| 8 × 200 | hot | 1,600 | 4,583 | 6,183 | 3.86× | 189,035 | 8,464 tx/s |
| 8 × 1,000 | disjoint | 8,000 | 0 | 8,000 | 1.00× | 423,929 | 18,871 tx/s |
| 8 × 1,000 | ranges | 8,000 | 17 | 8,017 | 1.00× | 449,500 | 17,797 tx/s |
| 8 × 1,000 | hot | 8,000 | 23,323 | 31,323 | 3.92× | 920,203 | 8,693 tx/s |
| 16 × 1,000 | disjoint | 16,000 | 0 | 16,000 | 1.00× | 1,460,138 | 10,957 tx/s |
| 16 × 1,000 | ranges | 16,000 | 47 | 16,047 | 1.00× | 1,428,797 | 11,198 tx/s |
| 16 × 1,000 | hot | 16,000 | 67,648 | 83,648 | 5.23× | 3,284,829 | 4,870 tx/s |
| 16 × 2,000 | disjoint | 32,000 | 0 | 32,000 | 1.00× | 2,866,662 | 11,162 tx/s |
| 16 × 2,000 | ranges | 32,000 | 67 | 32,067 | 1.00× | 3,025,419 | 10,577 tx/s |
| 16 × 2,000 | hot | 32,000 | 132,166 | 164,166 | 5.13× | 6,745,291 | 4,744 tx/s |

Raw output for the largest standalone load (`16 × 2,000` = 96,000 committed
transactions across the three phases; total wall including process spawning:
~13.5 s):

```text
multiwriter_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 2866662 us (11162 tx/s)
multiwriter_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=67 attempts=32067 in 3025419 us (10577 tx/s)
multiwriter_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=132166 attempts=164166 in 6745291 us (4744 tx/s)
```

Raw output for the fresh `4 × 50` smoke run:

```text
multiwriter_disjoint: 200 tx committed by 4 workers (50 tx/worker), conflicts=0 attempts=200 in 8628 us (23178 tx/s)
multiwriter_ranges: 200 tx committed by 4 workers (50 tx/worker), conflicts=231 attempts=431 in 11615 us (17218 tx/s)
multiwriter_hot: 200 tx committed by 4 workers (50 tx/worker), conflicts=243 attempts=443 in 10591 us (18883 tx/s)
```

Observations:
- All configurations completed with exit code 0 and every transaction
  committed; each worker verified `affected == 1` per update.
- `disjoint` has exactly zero conflicts and confirms page-disjoint optimistic
  commits work across real processes.
- `ranges` at larger sizes (≥8×200) has near-zero conflicts (~0.1–0.2%) because
  contiguous ranges cover separate leaves; at 4×50 the 200-row table packs
  multiple workers' ranges into shared leaves and conflicts jump (scheduler-
  dependent).
- `hot` shows the cost of page-level conflicts: 3.9–5.2 attempts per committed
  transaction and roughly half the throughput of `disjoint` (~42–44% of disjoint
  on the 16-worker runs).
- Scaling from 8 to 16 workers does not raise throughput: 16 workers exceed the
  12 logical cores, and the shared `<path>-lock` commit/refresh critical section
  and WAL tail rescan limit parallelism. Per-phase numbers also include more
  process spawn/reap overhead.
- Conflict counts are sensitive to OS scheduling; the `ranges` phase in
  particular varies between runs as workers cross shared leaf boundaries. Treat
  small-run conflict counts as illustrative rather than fixed benchmarks.

### Multi-writer benchmark coverage and limits

- `WORKERS` is clamped to `1..16`; `TXNS` is at least `1`. Larger worker counts
  require changing the clamp in `multiwriter_report`.
- Worker timing includes SQL parsing/execution for every transaction (no
  prepared statements), SQL UPDATE delete+reinsert, shared-mode WAL refresh and
  lock acquisition, and optimistic retry attempts.
- `hot` busy-spins without backoff or jitter; at high worker counts CPU
  oversubscription and scheduler behavior affect results.
- The parent reports aggregate stats only (no per-worker distribution, median,
  p95, or retry backoff metrics).
- The automated `blood test` suite includes a single-worker `bench_worker_main`
  test on a shared database; the full multi-process CLI runs are verified
  manually, not as part of `blood test`.
- No checkpoints occur during worker phases, so WAL files grow on tmpfs; disk
  footprint, fsync durability cost on a physical disk, and checkpoint behavior
  are not measured by this benchmark.

## 5. SQLite3 WAL comparison

Harness: `examples/compare_sqlite3.py`.

It runs the exact same three phases, table names, seed rows, SQL `UPDATE` strings
and transaction counts against SQLite 3.53.4 via Python's stdlib `sqlite3`, and
prints a side-by-side table with `sqlpp --bench-writers` output.

```sh
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

### SQLite3 configuration

- WAL journal mode (`PRAGMA journal_mode=WAL` set during setup).
- `PRAGMA synchronous=FULL` on every connection.
- `PRAGMA wal_autocheckpoint=0` (no implicit checkpoints during the measured run).
- `PRAGMA busy_timeout=0`; workers call explicit `BEGIN`, `UPDATE ...`, `COMMIT`
  with `rowcount == 1` checked; on `sqlite3.OperationalError` containing
  `locked`/`busy`, the worker rolls back, counts a "conflict"/busy retry, and
  retries immediately.
- Workers are forked with `multiprocessing` `fork` context (one OS process per
  worker), each opening its own `sqlite3` connection. Parent wall time covers
  fork/start through stats receive/join and includes process startup.
- Temp directory `sqlite3-bench-*` and its DB/WAL/SHM files are removed after
  each phase and at exit.

### Paired results (`16 workers × 2,000 tx`, 32,000 tx per phase)

SQLite++ output from that paired run:

```text
multiwriter_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=0 attempts=32000 in 2783884 us (11494 tx/s)
multiwriter_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=72 attempts=32072 in 2986239 us (10715 tx/s)
multiwriter_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=129287 attempts=161287 in 6690071 us (4783 tx/s)
```

SQLite3 WAL output:

```text
sqlite3_disjoint: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=515263 attempts=547263 in 1224201 us (26139 tx/s)
sqlite3_ranges: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=570255 attempts=602255 in 1337563 us (23924 tx/s)
sqlite3_hot: 32000 tx committed by 16 workers (2000 tx/worker), conflicts=604084 attempts=636084 in 1343758 us (23813 tx/s)
```

| Phase | Sqlite++ tx/s | SQLite3 tx/s | Sqlite++ / SQLite3 | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `disjoint` | 11,494 | 26,139 | 0.44× | 0 | 515,263 |
| `ranges` | 10,715 | 23,924 | 0.45× | 72 | 570,255 |
| `hot` | 4,783 | 23,813 | 0.20× | 129,287 | 604,084 |

### Reading the comparison

- SQLite3 currently delivers ~2.3× Sqlite++ throughput on `disjoint` and
  `ranges`, and ~5× on `hot`.
- SQLite3 has a **single writer at a time** in WAL mode: every phase shows
  515k–604k SQLITE_BUSY retries (~16–20 retries per committed transaction) even
  in `disjoint`, because independent tables/processes still serialize on the
  database writer lock. Those busy retries are lock waits/retries, not
  stale-snapshot optimistic aborts like Sqlite++ `.Conflict`.
- Despite all those busy retries, SQLite3 commits much faster per successful
  transaction (compiled C engine, mature SQL/statement cache, optimized WAL
  commit path). Sqlite++ executes a Blood SQL parse+plan per transaction,
  acquires the whole-file `<path>-lock` around refresh/commit, scans newly
  appended WAL records, and pays atomic transaction setup/teardown.
- Sqlite++ genuinely commits disjoint pages optimistically (0 conflicts in
  `disjoint`), but the shared lock/WAL rescan and per-transaction SQL parsing
  currently cost more than SQLite3's serialized single-writer commit path on
  this workload.
- On `hot`, Sqlite++'s page-level conflicts cause 4–5 attempts per committed
  transaction and cut throughput to ~20% of SQLite3; SQLite3's writer lock costs
  busy retries but its per-commit work remains much cheaper.

### Important fairness caveats for the comparison

This is a prototype baseline, not an apples-to-apples production comparison:

- **Engine maturity**: SQLite3 is a decades-old C engine with heavily optimized
  B-tree, pager, WAL and SQL execution; Sqlite++ is a Blood prototype.
- **SQL execution**: both build SQL strings per transaction, but SQLite3 uses its
  own prepared-statement machinery/parser cache; Sqlite++ re-parses SQL in
  Blood every time and lacks bind parameters.
- **Locking mechanism**: SQLite3 uses a single writer lock + WAL write lock and
  BUSY retries; Sqlite++ uses page-level optimistic validation + whole-file
  `flock` for refresh/commit and WAL replay. "Conflicts" in the table count
  different events.
- **Concurrency setup**: 16 workers on 12 logical cores (oversubscription);
  Python forks workers after importing sqlite3, while Sqlite++ execs a fresh CLI
  process per worker. Parent wall includes both startup/teardown costs.
- **Storage**: all files are on `/tmp` tmpfs, so fsync/durable-disk behavior and
  real disk latency are not represented; SQLite3 auto-checkpoint is disabled;
  Sqlite++ does no checkpoint during worker phases.
- **Single sample**: each configuration was run once; no warmup, medians,
  confidence intervals or CPU affinity were used. Small and hot-conflict runs
  can vary noticeably across runs.
- **Not measured**: memory usage/RSS, WAL/main-file size, disk I/O bytes,
  read queries under concurrency, SQL feature coverage, crash safety during
  benchmark, and prepared-statement throughput.

## 6. Reproducing and extending

```sh
# Rebuild and run the full local test/lint gate
blood check
blood lint *.blood
blood test

# Single-process smoke benchmark
blood build sqlpp.main -o /tmp/sqlpp
/tmp/sqlpp --bench

# Multi-writer scaling
/tmp/sqlpp --bench-writers 4 50
/tmp/sqlpp --bench-writers 8 1000
/tmp/sqlpp --bench-writers 16 2000

# SQLite3 WAL comparison (16 workers × 2000 tx)
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

Recommended next measurements after engine changes: run at least 3 repetitions
and report median/spread, try a physical-disk path instead of tmpfs, add
prepared statements/parameter bindings, measure row-level conflict merge on a
hot leaf, and record RSS/WAL size alongside throughput.
