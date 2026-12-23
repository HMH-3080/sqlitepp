# Examples & benchmark walkthroughs

Build the CLI and native library first:

```sh
blood build sqlpp.main -o /tmp/sqlpp
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
```

## 1) Script walkthrough

```sh
rm -f demo.db demo.db-*
/tmp/sqlpp demo.db < examples/demo.sql
```

Creates constrained tables, bulk inserts, single/composite/unique indexes, moves an `INTEGER PRIMARY KEY`, runs LEFT JOIN + GROUP BY + ORDER BY, TEXT ranges, composite equality, derived-table join, IN subquery, UPDATE/DELETE and VACUUM.

## 2) Interactive REPL (dump / backup / restore)

```sh
rm -f notes.db notes.db-* demo_dump.sql demo_backup.db
/tmp/sqlpp --repl notes.db < examples/repl_demo.txt
```

Uses SQL then `.tables`, `.schema`, `.dump`, `.backup`, `.checkpoint`, `.restore`, `.quit`.

## 3) Built-in tiny benchmark

```sh
/tmp/sqlpp --bench
```

Single-process prototype timing (`ops in us (ops/s)`) over insert/select/index/join/aggregate/delete/VACUUM stages. Not a SQLite parity benchmark — see [../BENCHMARKS.md](../BENCHMARKS.md).

## 4) Multi-writer engine vs SQLite3 WAL

Same `disjoint`/`ranges`/`hot` explicit transactions (`?` prepared, values bound), 16 worker processes × 2000 transactions each, tmpfs. SQLite3: stdlib `sqlite3`, WAL, `synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0`, immediate retry on `SQLITE_BUSY`.

```sh
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
/tmp/sqlpp --bench-scaling 300
```

Latest recorded run:

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| disjoint | **39,279 tx/s** | 26,220 tx/s | **1.50×** | 0 | 466,139 |
| ranges | **42,118 tx/s** | 24,738 tx/s | **1.70×** | 0 | 531,797 |
| hot | **33,043 tx/s** | 23,118 tx/s | **1.43×** | 0 | 641,965 |

SQLite3's "conflicts" are writer-lock retries, not optimistic snapshot conflicts. Full history/caveats: [../BENCHMARKS.md](../BENCHMARKS.md).

## 5) Realistic read-modify-write app test vs SQLite3 WAL

Each worker owns a row, runs `SELECT → sleep think_us → UPDATE balance+1 → COMMIT`, and verifies no lost updates. SQLite3 uses `BEGIN IMMEDIATE`, `busy_timeout=5000`, `synchronous=FULL`.

```sh
/tmp/sqlpp --bench-app 8 50 2000
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
```

Latest recorded `8 × 50 × 2000 µs`:

| metric | Sqlite++ | SQLite3 WAL | Ratio |
|---|---:|---:|---:|
| throughput | **3,593 tx/s** | 294 tx/s | **12.22×** |
| average latency | **2,179 µs** | 13,398 µs | **6.15× lower** |
| max latency | **2,463 µs** | 1,232,510 µs | ~500× lower |
| conflicts/retries | 0 | 0 | — |

The think time intentionally sits inside the transaction: SQLite3 holds its writer lock across it; Sqlite++ overlaps transactions and merges disjoint rows sharing a leaf.

## 6) Heavy batched writes vs SQLite3 WAL

```sh
/tmp/sqlpp --bench-heavy 16 300 32
python3 examples/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
```

16 workers × 300 tx × 32 rows/tx. Latest recorded run:

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `batch_tables` | **29,268 tx/s** (936,591 row-writes/s) | 24,980 tx/s | **1.17×** | 0 | 72,638 |
| `batch_shared` | **24,505 tx/s** (784,189 row-writes/s) | 20,309 tx/s | **1.21×** | 0 | 110,906 |
| `batch_insert` | **7,510 tx/s** (240,323 row-writes/s) | 6,623 tx/s | **1.13×** | 0 | 404,473 |

## 7) Web samples + k6 load tests vs ordinary SQLite

End-to-end FastAPI and Express apps (`examples/web/fastapi`, `examples/web/express`) plus equivalent ordinary SQLite3 apps (`examples/web/fastapi_sqlite` using stdlib `sqlite3`, `examples/web/express_sqlite` using Node built-in `node:sqlite`), same schema/endpoints/transactions, same k6 scripts. Runner verifies balance conservation, checkpoint during traffic, binary backup + restore verification.

Prerequisites: Python FastAPI venv (`examples/web/fastapi/requirements.txt`), Node `npm install` in `examples/web/express`, k6 v2.x, native lib `/tmp/libsqlpp.so`, Node addon built via `SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh`.

```sh
# FastAPI / Express Sqlite++
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
python3 examples/web/loadtest.py --app express --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
# Ordinary SQLite3 equivalents
python3 examples/web/loadtest.py --app fastapi-sqlite --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
python3 examples/web/loadtest.py --app express-sqlite --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
# Write-heavy: every request is an atomic transfer
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix transfers --accounts 256
# (same for express, fastapi-sqlite, express-sqlite)
```

### 8 workers × 32 VUs × 5s — mixed traffic (16 accounts)

| stack | Sqlite++ | SQLite3 | Sqlite++ ratio | Sqlite++ p95 | SQLite3 p95 | Sqlite++ max | SQLite3 max |
|---|---:|---:|---:|---:|---:|---:|---:|
| FastAPI 8w | **3,739 req/s** | 3,115 | **1.20×** | **20.30 ms** | 35.62 ms | **111 ms** | 630 ms |
| Express 8w | **9,075 req/s** | 6,993 | **1.30×** | **7.37 ms** | 14.37 ms | **45 ms** | 137 ms |

### 8 workers × 32 VUs × 5s — write-heavy transfers only (256 accounts)

| stack | Sqlite++ | SQLite3 | Sqlite++ ratio | Sqlite++ p95 | SQLite3 p95 | Sqlite++ max | SQLite3 max |
|---|---:|---:|---:|---:|---:|---:|---:|
| FastAPI 8w | **3,333 req/s** | 1,577 | **2.11×** | **20.17 ms** | 83.72 ms | **67.5 ms** | 1,130 ms |
| Express 8w | **5,850 req/s** | 4,083 | **1.43×** | **10.78 ms** | 27.50 ms | **44.2 ms** | 207 ms |

All runs: **0 HTTP failures**, balance conserved (`16,000,000` for 16 accounts, `256,000,000` for 256 accounts), checkpoint during load returned `Done`, backup/restore **PASS**.

For reference, the earlier **2 workers × 16 VUs × 5s** run on mixed traffic is SQLite-favored: FastAPI Sqlite++ 1,907 vs SQLite 2,296 req/s (0.83×), Express 2,674 vs 6,373 req/s (0.42×), because the low-contention CRUD workload is dominated by mature C driver/library overhead. At 8 workers the single-writer lock queue becomes visible and Sqlite++ leads throughput/tail latency. Full analysis and caveats: [examples/web/README.md](examples/web/README.md) and [../BENCHMARKS.md](../BENCHMARKS.md).

## 8) Differential SQL check

```sh
python3 examples/differential_test.py --seed 42 --sqlpp /tmp/sqlpp
```

Random deterministic rows/WHERE expressions (including scalar arithmetic/function/CASE predicates and GROUP BY/HAVING/ORDER expressions) plus CTE, set operations, views, correlated scalar subqueries, DEFAULT and UPSERT statements compared against SQLite3 (seeds 1/7/42/99 matched 61 statements; intentional AVG integer-division difference documented).

## 8b) Multi-process durability soak (kill/respawn workers)

```sh
SQLPP_LIBRARY=/tmp/libsqlpp.so python3 examples/soak_test.py --workers 8 --seconds 5 --accounts 32 --kill-every 0.4
```

Spawns shared-connection workers doing explicit atomic balance transfers with
conflict retries, checkpoints concurrently from the parent, SIGKILLs/respawns
random workers, then reopens and verifies exact balance sum and row count.
For a real-disk run set `TMPDIR=/path/with/space` before the command.

## 9) C API examples

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cc -Iinclude examples/c_api_example.c /tmp/libsqlpp.so -Wl,-rpath,/tmp -o /tmp/c_api_example
cc -Iinclude examples/c_api_state_example.c /tmp/libsqlpp.so -Wl,-rpath,/tmp -o /tmp/c_api_state_example
/tmp/c_api_example
/tmp/c_api_state_example /tmp/sqlpp_state_example.db
```

- `sqlpp_query(db_path, sql, out)` one-shot TSV API (`>=0` bytes written, `-1` error, `-(needed+2)` small buffer).
- `sqlpp_open/close/exec/prepare/bind/step/columns/changes/errmsg/begin/commit/rollback/checkpoint/backup` stateful handle API (see `include/sqlpp.h`).

## 10) Web app docs & drivers

- `examples/web/README.md` — full FastAPI/Express + SQLite samples, runner args, k6 scripts, results and limits.
- `python/README.md` — Python DB-API 2.0 driver (`python/sqlpp`).
- `node/README.md` — Node N-API addon + `node/sqlpp.js`.
- `go/README.md` — Go cgo package `go/sqlpp`.
