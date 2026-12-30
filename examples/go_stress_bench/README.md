# Go high-concurrency stress benchmark (goroutines, 16 writers, 3,000 clients)

Direct Go/cgo DB benchmark, no HTTP server or k6 in the measured path:
16 Sqlite++ connections / 16 SQLite pooled connections, 3,000 virtual-client
goroutines, mixed reads + explicit order transactions, latency percentiles and
invariant verification. Dataset: **5,000 accounts / 1,000 products / 5,000 seed
orders** (enlarged from 3,000/200/500 to reduce hot-row conflicts). SQLite
comparison uses `github.com/mattn/go-sqlite3` (WAL, `synchronous=FULL`,
`busy_timeout=5000`, `BEGIN IMMEDIATE`, pool 16).
Sqlite++ retries use deterministic exponential backoff with jitter (no RNG
consumption, same workload sequence for both engines).

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cd examples/go_stress_bench
CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go run . --engine both \
  --writers 16 --clients 3000 --duration 60s --repeat 1 --order alternate \
  --seed 42 --dir /path/on/NVMe
```

## Local NVMe results (latest refresh 2026-12-30, post-Pass-7/8)

Encrypted btrfs, 12 logical cores. 16 writers × **3,000** client goroutines,
**60 s** requested window; all invariants OK, 0 failures, temp files removed:

| engine | req/s | requests | reads/writes | retries | p50 | p95 | p99 | max | invariant |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **1,706** | 106,123 | 58,143 / 47,980 | 4,231 | 1.69 s | **2.40 s** | 3.72 s | **5.18 s** | OK |
| SQLite3 Go | 291 | 20,255 | 11,153 / 9,102 | 6 | 7.13 s | 27.88 s | 40.56 s | 67.97 s | OK |
| ratio | **5.86×** | | | | | **11.62× lower** | 10.91× lower | **13.11× lower** | |

Previous 2026-12-28 refresh recorded 857 vs 322 req/s (2.67×, p95 5.78 vs
25.53 s); 2026-12-27 recorded 975 vs 325 (3.00×). Earlier shorter refreshes
recorded 1,914–2,364 vs 410–452 req/s; host variance on this noisy encrypted
btrfs volume is ~±7–15%.

History: before pass 1 the same harness gave Sqlite++ **911 req/s**, p95 4.86 s,
retries 953 (2.12× vs SQLite3 Go 429 req/s). Pass 1 (catalog/session caches,
join pushdown + PK lookup join, leaf insert merge) gave 2,284 req/s, p95 1.43 s.
Pass 2 added snapshot-slot hint reuse, linear three-way leaf merge, cached
baseline page reads, and fixed a snapshot-merge lost-update edge case. Pass 3
(P4) added nested ordered composite indexes, ORDER BY index with LIMIT early
stop, and EXPLAIN QUERY PLAN; composite-prefix join micro read dropped
151 µs → 17.7 µs. NVMe is near the raw WAL-direct group-commit ceiling
(~1,100 writes/s), so run-to-run spread is ~±7–15% on this noisy host.

**Control run — same 16 writers, 300 client goroutines (median of 3, pass 2):**
Sqlite++ 2,345 req/s, p95 146 ms, max 2.13 s (hot-key retry tail) vs SQLite3 Go
~326–348 req/s, p95 ~1.8 s, max ~3.4–3.5 s.

On tmpfs (`/tmp`, cheap fsync) pass 3 with 4 writers × 20 clients median of 2:
Sqlite++ **5,868 req/s** (p50 3.09 ms, p95 6.24 ms, p99 9.89 ms, max 19.36 ms,
retries ~72) vs SQLite3 Go 11,532 req/s (p50 0.38 ms, p95 3.41 ms): SQLite
still wins small CRUD when fsync is free (~2× gap). On NVMe FULL sync, SQLite's
single writer serializes on per-commit fsync while Sqlite++ group commit wins.
This is a stress/queueing example, not an SLO result; host is LUKS+btrfs with
zstd:3 compression, noisy and ~89% full.

## Remaining tail / next work

3,000 clients still queue on 16 connections (p95 dominated by connection-pool
queueing; 300 clients gives p95 146 ms). The 2.13 s max tail comes from a hot-key
transaction retrying many times; jittered backoff reduces retry storms but does
not eliminate same-row optimistic conflicts. Ordered composite prefixes/ORDER BY and EXPLAIN are now implemented in pass 3.
Next performance work: persistent shared page cache across auto-commit
snapshots, WAL/write-amplification and checkpoint tuning, and hot-key retry
fairness; plus CI performance thresholds.
