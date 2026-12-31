# Examples & benchmark walkthroughs

Build the CLI + native library first:

```sh
blood build sqlpp.main -o /tmp/sqlpp
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
```

## 1) Rich SQL demo

```sh
rm -f demo.db demo.db-*
/tmp/sqlpp demo.db < examples/sql/demo.sql
```

Creates an accounts/products/orders/order_items shop schema using `AUTOINCREMENT`,
`DEFAULT`, `CHECK`, `FOREIGN KEY`, `UNIQUE`, secondary indexes, a `VIEW`, `UPSERT`,
a transaction, scalar/correlated subqueries, a CTE, `FULL JOIN`, aggregate expressions,
`GROUP BY`/`HAVING`/`ORDER BY` expressions, `EXCEPT`, `LIKE`/`BETWEEN`/scalar `WHERE`,
`UPDATE` expressions and `VACUUM`. It prints account lifetime summaries, a view report,
CTE per-account spend, featured products (FULL JOIN), product search, grouped totals,
EXCEPT result and final summary rows.

## 2) Interactive REPL (stats, integrity, dump / backup / restore)

```sh
rm -f notes.db notes.db-* demo_dump.sql demo_backup.db
/tmp/sqlpp --repl notes.db < examples/sql/repl_demo.txt
```

Exercises `AUTOINCREMENT`, `DEFAULT`, `CHECK`, `UPSERT`, explicit transaction,
`.tables`, `.schema`, `.stats`, `.integrity_check`, `.dump`, `.backup`,
`.checkpoint`, `.restore` and `.quit`. `.stats` shows txids, pages, WAL/lane bytes,
sync mode and WAL-direct flag; `.integrity_check` scans tables/indexes and prints
`ok: tables=... rows=... indexes=... index_entries=...`.

## 3) Realistic mixed OLTP + analytics workload benchmark

`benchmarks/real_workload_bench.py` runs the same explicit schema + dataset on Sqlite++
and SQLite3 with separate worker processes. Default dataset: **5,000 accounts,
1,000 products, 5,000 seeded orders** (override with `--accounts`, `--products`,
`--seed-orders`). Mix: point lookups, joins, correlated subqueries, grouped
analytics scans, and explicit order transactions (read account + product, update
balance + stock, insert order, commit) with conflict/retry handling. Parent
verifies balance/stock/order invariants and prints throughput/latency.

**Methodology (startup-excluded):** each worker performs `--warmup` (default 20)
iterations of the 4 read query shapes plus a full order transaction that is always
**rolled back**, using a separate RNG so the measured request sequence is identical
regardless of warmup. Workers then signal a ready file; the parent releases a shared
`go` barrier once all workers are ready. Each worker records `start_ns` immediately
after the barrier and `end_ns` right after the measured loop. Throughput uses
`max(end_ns) - min(start_ns)` across workers, excluding interpreter startup,
imports, connection open/close, warmup and result serialization. Latencies are
reported separately for reads and writes/transactions (including skipped/aborted
write attempts), alongside combined p50/p95/max. `--json-out PATH` writes a
machine-readable summary; `--dir` controls where temporary databases live.

```sh
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
python3 benchmarks/real_workload_bench.py --workers 4 --requests 5000 --warmup 20 \
  --seed 42 --repeat 2 --order alternate --dir /tmp --json-out /tmp/bench.json
```

For a real-disk run pass `--dir /path/on/your/SSD` (the script creates/removes its temp
dir there). Latest local **`/dev/shm` tmpfs** 60-second run after the read-path
pass with the enlarged dataset (4 workers for 60 s each, `--duration 60`,
`--accounts 5000 --products 1000 --seed-orders 5000`, `seed=42`, `warmup=20`;
duration mode verifies per-engine balance/stock/order invariants; the `orders`
table grows from 5,000 to 75,353 rows for Sqlite++ during the run; latest 2026-12-30 Pass 7 phase 2 refresh):

| engine | req/s (60 s) | reads | writes | retries/conflicts | read p50 / p95 | write p50 / p95 | invariant |
|---|---:|---:|---:|---:|---:|---:|---|
| **Sqlite++** | **2,604** | 85,941 | 70,353 | 23 | 0.12 / 15.12 ms | 0.19 / 0.40 ms | OK |
| SQLite3 WAL (`BEGIN IMMEDIATE`, FULL) | 2,266 | 74,814 | 61,242 | 0 | 0.02 / 19.53 ms | 0.05 / 0.35 ms | OK |
| ratio | **1.15×** | | | | | | |

Enlarging the dataset cut conflicts from 2,371 (100/100/500 dataset) to 17. On
the earlier small-dataset fixed 20,000-request paired comparison (median of 3),
the read-path pass delivered **~2.02× Sqlite++ throughput** (2,965→5,988 req/s;
read p50 0.65→0.14 ms, read p95 8.48→5.15 ms, write p50 0.31→0.19 ms). Pass 6
(2026-12-30) added a parsed-statement cache for `Db.exec`, cross-transaction
version-validated catalog cache reuse, and streaming GROUP BY aggregation over
raw leaf pages; Pass 7 phase 1 fixed allocator batch gaps, made the lane quota
global and moved lane GC off the main lock (max latency 131→31 ms, main file
518→38 MB); phase 2 added framed RLE page compression for lane and WAL-direct
payloads (10 s lane bytes ~4× smaller), holding **1.15× SQLite3 WAL** at
**2,604 vs 2,266 req/s** and max **29.4 vs 66.3 ms**; see
[../docs/BENCHMARKS.md](../docs/BENCHMARKS.md).

In fixed-request mode cross-engine final `accounts`/`products`/`orders` tables
are compared row-for-row after every repeat and must be identical (all passed);
duration mode verifies each engine's balance/stock/order invariants instead.
Older numbers produced by the pre-fix harness (which included spawn time and ran on
encrypted btrfs NVMe) are marked historical in [../docs/BENCHMARKS.md](../docs/BENCHMARKS.md)
and are not directly comparable to the startup-excluded results above.

Caveat: this is Python driver-level (ctypes vs native sqlite3): on tmpfs with tiny
queries SQLite3 is much faster because read cost dominates and fsync is nearly free;
on durable NVMe FULL-fsync workloads SQLite serializes order commits while Sqlite++
wins throughput and tail max latency (though its per-request p50/p95 include Python
ctypes/optimistic-retry overhead). Shared hosts are noisy: treat single runs as
directional, not SLOs.

### Performance gate (`benchmarks/perf_gate.py`)

```sh
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so python3 benchmarks/perf_gate.py \
  --min-rate 600 --workers 4 --requests 5000 --warmup 20
```

Stdlib-only wrapper that runs the benchmark in a fresh temp directory (`/dev/shm`
when writable with >64 MiB free, else `tempfile.gettempdir()`), requires exit 0,
both engines' invariants OK, 0 worker failures, identical cross-engine final data,
and Sqlite++ `req/s >= --min-rate`, then cleans up. `--min-rate 600` is a
conservative floor (the enlarged default dataset measured ~3,100 req/s locally on
a single gate run; earlier 100/100/500 CI runs observed ~1,921 req/s on
`ubuntu-latest` at 20,000 requests): a catastrophic regression fails while
ordinary runner noise passes. CI runs this gate as the `Performance gate` job.

## 4) Multi-writer microbenchmark vs SQLite3 WAL

Same `disjoint`/`ranges`/`hot` explicit transactions (`?` prepared, values bound),
16 worker processes × 2000 transactions each. SQLite3: stdlib `sqlite3`, WAL,
`synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0`, immediate retry on
`SQLITE_BUSY`.

```sh
python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
/tmp/sqlpp --bench-scaling 300
```

Latest exact workload on local **NVMe** (explained in [../docs/BENCHMARKS.md](../docs/BENCHMARKS.md)):

| phase | Sqlite++ | SQLite3 WAL | ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| disjoint | **788 tx/s** | 158 tx/s | **4.99×** | 0 | 158,899,371 |
| ranges | **668 tx/s** | 159 tx/s | **4.20×** | 0 | 159,304,671 |
| hot leaf | **698 tx/s** | 156 tx/s | **4.47×** | 0 | 161,321,984 |

Tmpfs historical headline (`16 × 2000` on `/tmp`): 39,279 / 42,118 / 33,043 tx/s vs
SQLite3 26,220 / 24,738 / 23,118 (1.50×/1.70×/1.43×); full history/caveats in
[../docs/BENCHMARKS.md](../docs/BENCHMARKS.md).

Pass 5 phase 2 tmpfs (`--bench-scaling 2000`, median-of-3, adaptive lane staging
default on tmpfs): 1 writer **89.0k tx/s**, 16 writers **147.6k tx/s** (**1.66×**
scaling), `--bench-profile 16` **141.2k tx/s** with a **4 µs** refresh+publish
critical section; `--bench-writers 16 2000` disjoint/ranges/hot
**145.9k / 138.0k / 21.5k tx/s**. Pass 9 adds a fourth `delta` phase (workers
increment one hot row with `val = val + ?`) and prints per-tx `p50`/`p99`:
median-of-3 paired against base `ea6e901` on tmpfs, `delta` drops **71,241 →
0 conflicts** / **103,241 → 32,000 attempts** and **p99 15.7 → 8.3 ms**.
Durable filesystems keep WAL-direct page records (framed/compressed since Pass 7 phase 2)
(`SQLPP_WAL_DIRECT=1` forces it on tmpfs; `0` forces lane staging). A
cross-process publish batch queue was prototyped and reverted; explicit
leader/follower WAL fsync group commit batching remains.

### Multi-writer conflict probes: `--bench-mw2`, `mw_probe.py`, `ckpt_probe.py`

The sections above use UPDATE-only phases that rarely conflict. These probes
exercise the workloads that do — inserts that let the engine pick the rowid,
indexed inserts, a steady-state insert+delete queue (freelist traffic), and
writers sharing the global lock with readers:

```sh
/tmp/sqlpp --bench-mw2 16 300        # ids / auto / indexed / queue / mixed phases
python3 benchmarks/mw_probe.py --workers 16 --txns 300 --per-tx 8
python3 benchmarks/ckpt_probe.py       # checkpoint ms vs database size
```

`mw_probe.py` runs explicit transactions per worker process and retries a
transaction whose COMMIT aborts with a conflict, reporting conflicts/tx,
throughput, and a row-count check per workload (`upd_disjoint`, `ins_explicit`,
`ins_auto`, `ins_autoinc`, `ins_indexed`, `queue`); a writer that loses
`RETRY_LIMIT` (1000) commits in a row on one transaction is reported as
`FAIL errors=['too many conflicts']` (writer starvation, see the Pass 4
baseline in [../docs/BENCHMARKS.md](../docs/BENCHMARKS.md)). `--max-conflicts RATE` turns
it into a gate (exit 1 above that median conflicts/tx). Pass 10 (freelist-only page-0 relaxation): `ins_indexed` conflicts/tx drops **0.32 → 0.18 (−44%)** in `mw_probe` (8×300×8, repeat-2 median vs base `bbcca71`); other workloads within noise. Pass 14 (experimental la_full table-leaf split): Go stress retries −63% and p99 −7%, but throughput −7% (split work inside commit lock); trade-off only. Pass 13 (right-sibling redirect): Go stress median-of-3 conflicts/retries −9.7%, p95 −19%, throughput +3.4% vs Pass 12 (`1fc34de`); mw_probe parity. Pass 12 (split-aware leaf merge within latest parent bounds): `mw_probe queue` conflicts 148 → 125 (−16%), indexed 457 → 438 (−4%); Go stress parity. Pass 11 (dirty-side delete merging): `mw_probe queue` conflicts/tx drops **0.22 → 0.06 (−72%)** with +16–50% throughput (8×300×8, repeat-2, vs Pass10 `32e6293`); `--bench-mw2 16 300` queue conflicts 362 → 312 and throughput +6%. Pass 15 deferred-free conflict guard: rare 16-writer queue lost rows eliminated (`150/150` probe runs clean, 720k tx), `mw_probe queue` conflicts/tx 0.06 → 0.05, Go stress 0 failures (60 s + 10 s median-of-5), harness retries safe read statuses and `SQLPP_TOO_MANY_SNAPSHOTS` via `sqlpp.IsRetryable`. Pass 16 Windows: `.github/workflows/windows.yml` runs Blood 174 tests, CLI/C ABI/Python drivers, differential smoke and cross-process `mw_probe queue` on Windows x64; `mw_probe.py` now passes the DB path to spawned workers. Pass 17 Windows event waits: lock/sync handoff now wakes immediately via named auto-reset events; Windows cross-process `mw_probe queue` **305 → 633 tx/s (2.08×)** single CI sample, Linux unchanged. `ckpt_probe.py` grows
one table in batches and times an explicit checkpoint after every second
batch, showing whether checkpoint time tracks database size or only the pages
changed. The comparison scripts (`compare_sqlite3.py`, `compare_heavy.py`)
also accept `--busy-timeout MS` for SQLite's `busy_timeout`; the default `0`
keeps the behavior behind the recorded results.

## 5) Realistic read-modify-write app test vs SQLite3 WAL

Each worker owns a row, runs `SELECT → sleep think_us → UPDATE balance+1 → COMMIT`,
and verifies no lost updates. SQLite3 uses `BEGIN IMMEDIATE`, `busy_timeout=5000`,
`synchronous=FULL`.

```sh
/tmp/sqlpp --bench-app 8 50 2000
python3 benchmarks/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
```

Latest local NVMe run (8 writers × 100 tx, 1,000 µs think inside transaction, 16
shared accounts): Sqlite++ **442 tx/s** vs SQLite3 **172 tx/s** (**2.57×**), avg
latency 17.53 vs 26.63 ms, max latency **62.2 ms** vs **4.138 s**, 0 conflicts/retries.
Tmpfs historical (`8 × 50 × 2000 µs`): 3,593 vs 294 tx/s (12.22×), avg 2.18 vs 13.40 ms.

## 6) Heavy batched writes vs SQLite3 WAL

```sh
/tmp/sqlpp --bench-heavy 16 300 32
python3 benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
```

16 workers × 300 tx × 32 rows/tx on tmpfs historical: `batch_tables` 29,268 vs 24,980 tx/s
(1.17×), `batch_shared` 24,505 vs 20,309 (1.21×), `batch_insert` 7,510 vs 6,623 (1.13×).
On local NVMe the same harness with `4 × 100 × 16` gave 242/293/247 vs SQLite3
251/229/220 tx/s (0.96×/1.28×/1.12×) in lane mode; WAL-direct shared default on durable filesystems (introduced
later; tmpfs now defaults to compact lane staging) measured `--bench-heavy 4 60 16` at **410/433/427 tx/s** vs lane 250/282/249 tx/s.
See [../docs/BENCHMARKS.md](../docs/BENCHMARKS.md) for raw outputs and caveats.

## 7) Web samples + k6 load tests vs ordinary SQLite

End-to-end FastAPI and Express apps (`examples/web/fastapi`, `examples/web/express`) plus
ordinary SQLite3 equivalents (`examples/web/fastapi_sqlite`, `examples/web/express_sqlite`),
same schema/endpoints/transactions and k6 scripts. Runner verifies balance conservation,
checkpoint during traffic, binary backup + restore verification.

Prerequisites: Python FastAPI venv (`examples/web/fastapi/requirements.txt`), Node
`npm install` in `examples/web/express`, k6 v2.x, native lib `/tmp/libsqlpp.so`, Node
addon built via `SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh`.

```sh
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16 --dir /path/on/SSD
python3 examples/web/loadtest.py --app express --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
# Ordinary SQLite equivalents: --app fastapi-sqlite / express-sqlite
# Write-heavy: --mix transfers --accounts 256
```

8 workers × 32 VUs × 5s tmpfs historical: mixed FastAPI **3,739** vs SQLite3 3,115
req/s (1.20×), Express **9,075** vs 6,993 (**1.30×**); transfers-only FastAPI 3,333 vs
1,577 (2.11×), Express 5,850 vs 4,083 (1.43×); all 0 HTTP failures, balance conserved,
checkpoint Done, backup/restore PASS. At 2 workers SQLite wins simple CRUD
(FastAPI 2,296 vs 1,907; Express 6,373 vs 2,674) due native driver/library maturity.
Full tables and caveats: [examples/web/README.md](web/README.md).

### Strong stress test: 16 writers × 3,000 virtual clients (Express + k6, local NVMe)

Pre-seeds accounts once (10,000 for the latest FastAPI 60 s run; 3,000 for the
historical Express 5 s run), runs 16 Express cluster/uvicorn workers and k6 with
3,000 VUs of mixed read/order/transfer traffic on local NVMe
(`--dir /path/on/NVMe`), same app for SQLite3:

```sh
SQLPP_LIBRARY=/tmp/libsqlpp.so SQLPP_LANE_QUOTA=8388608 \
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 16 --vus 3000 --duration 60s --accounts 10000 --mix mixed --dir /path/on/NVMe
python3 examples/web/loadtest.py --app fastapi-sqlite --python /tmp/sqlpp-web-venv/bin/python \
  --workers 16 --vus 3000 --duration 60s --accounts 10000 --mix mixed --dir /path/on/NVMe
# historical Express 5 s run:
python3 examples/web/loadtest.py --app express --workers 16 --vus 3000 --duration 5s \
  --accounts 3000 --mix mixed --dir /path/on/NVMe
```

Recorded NVMe runs:
- Express: Sqlite++ **13,199 requests / 2,028 req/s**, 0 failed checks, avg 1.15 s, p95 5.16 s, 2,637 orders, PASS; SQLite3 5,225 requests / 601 req/s, 12 failed checks (0.22%), avg 3.33 s, p95 5.97 s, 1,042 orders, PASS.
- FastAPI (latest 2026-12-30 60 s run, 10,000 accounts): Sqlite++ **145,045 requests / 2,351 req/s**, 0 failed, avg 1.24 s, p95 2.26 s, max 4.74 s, 29,382 orders, PASS; SQLite3 21,545 requests / 291 req/s, 0 failed, avg 9.32 s, p95 24.18 s, max 48.37 s, 4,814 orders, PASS. Previous 2026-12-28 run: 99,050 / 1,580 vs 20,678 / 280 (5.64×). Express above is the earlier 5 s recorded run.
Both exceed k6's p95<1.5s threshold because 3,000 VUs saturate the 12-core host
(stress/contention example, not latency SLO).

## 7b) Go direct stress benchmark (16 writers × 3,000 client goroutines)

`examples/go_stress_bench` measures the mixed read/order workload directly from
Go (goroutines + cgo, no HTTP/k6 server layer), comparing the Sqlite++ Go
driver against `github.com/mattn/go-sqlite3` with WAL/FULL/`busy_timeout=5000`/
`BEGIN IMMEDIATE`, 16 pooled connections, 3,000 virtual-client goroutines,
invariant verification and medians of repeats:

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cd examples/go_stress_bench
CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go run . --engine both \
  --writers 16 --clients 3000 --duration 60s --repeat 1 --order alternate \
  --seed 42 --dir /path/on/NVMe
```

Latest NVMe run (2026-12-30, post-Pass-7/8), 60 s window with enlarged dataset (5,000
accounts / 1,000 products / 5,000 seed orders): Sqlite++ **1,706 req/s**
(106,123 requests), p50 1.69 s, p95 **2.40 s**, p99 3.72 s, max 5.18 s,
retries 4,231 vs SQLite3 Go 291 req/s (20,255 requests), p50 7.13 s, p95
27.88 s, p99 40.56 s, max 67.97 s (5.86× throughput / 11.62× lower p95 /
13.11× lower max); all invariants OK, 0 failures, temp files cleaned up.
Previous 2026-12-28 run recorded 857 vs 322 (2.67×); 2026-12-27 975 vs 325 (3.00×). Earlier shorter refreshes recorded 1,914–2,364 vs 410–452 req/s
(4.28–5.77×); variance is host noise.
Before pass 1 the same harness gave 911 req/s / p95 4.86 s. Composite prefix
join micro read 151 µs → 17.7 µs; the read-path pass (`perf/read-gap`) later cut
the benchmark join query 520→51 µs at 10k orders and raised paired 20k tmpfs
mixed throughput ~2.0× (fixed-request median of 3). On tmpfs small CRUD SQLite3 Go still wins because fsync is
free and SQLite's native C path is cheaper per statement.
Details/caveats: [go_stress_bench/README.md](go_stress_bench/README.md).

## 8) Differential SQL check

```sh
python3 tools/differential_test.py --seed 42 --sqlpp /tmp/sqlpp
```

Random deterministic rows/WHERE expressions (including scalar arithmetic/function/CASE
predicates and GROUP BY/HAVING/ORDER expressions) plus CTE, set operations, views,
correlated scalar subqueries, DEFAULT and UPSERT statements compared against SQLite3
(seeds 1/7/42/99 matched 72 statements, including ordered composite prefix/range/ORDER BY/LIMIT/OFFSET; intentional AVG integer-division difference documented).

## 9) Multi-process durability soak (kill/respawn workers)

```sh
SQLPP_LIBRARY=/tmp/libsqlpp.so python3 benchmarks/soak_test.py --workers 8 --seconds 5 --accounts 32 --kill-every 0.4
```

Spawns shared-connection workers doing explicit atomic balance transfers with conflict
retries, checkpoints concurrently from the parent, SIGKILLs/respawns random workers,
then reopens and verifies exact balance sum and row count. Latest NVMe run
8 workers × 8 s: 755 commits, 141 conflicts, 15 kills, 74 checkpoints, exact sum 32000,
0 leftover temp files. For a real-disk run set `TMPDIR=/path/with/space`.
Pass 9 tmpfs hot-transfer check (`--workers 8 --seconds 3 --accounts 2
--kill-every 0`, median-of-3): **20,936 → 101,533 commits** (**4.85×**),
**17,122 → 0 conflicts**, exact sum 2,000/min ≥ 0 (commutative additive balance
deltas merge on both hot accounts; base `ea6e901` vs Pass 9). 32-account kill
soak still passes with exact sum 32,000.

## 10) C API examples

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cc -Iinclude examples/c/c_api_example.c /tmp/libsqlpp.so -Wl,-rpath,/tmp -o /tmp/c_api_example
cc -Iinclude examples/c/c_api_state_example.c /tmp/libsqlpp.so -Wl,-rpath,/tmp -o /tmp/c_api_state_example
/tmp/c_api_example
/tmp/c_api_state_example /tmp/sqlpp_state_example.db
```

- `sqlpp_query(db_path, sql, out)` one-shot TSV API (`>=0` bytes written, `-1` error, `-(needed+2)` small buffer).
- `sqlpp_open/close/exec/prepare/bind/step/columns/changes/errmsg/begin/commit/rollback/checkpoint/backup/lane_quota/sync_mode` stateful handle API (see `include/sqlpp.h`).

## 11) Docs & drivers

- `examples/web/README.md` — FastAPI/Express + SQLite samples, runner args, k6 scripts, results and limits.
- `python/README.md` — Python DB-API 2.0 driver (`python/sqlpp`).
- `node/README.md` — Node N-API addon + `node/sqlpp.js`.
- `go/README.md` — Go cgo package `go/sqlpp`.
- `../docs/BENCHMARKS.md` — full methodology, raw outputs, NVMe/NVMe-encrypted caveats.
