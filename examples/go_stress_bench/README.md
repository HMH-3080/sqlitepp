# Go high-concurrency stress benchmark (goroutines, 16 writers, 3,000 clients)

Direct Go/cgo DB benchmark, no HTTP server or k6 in the measured path:
16 Sqlite++ connections / 16 SQLite pooled connections, 3,000 virtual-client
goroutines, mixed reads + explicit order transactions, latency percentiles and
invariant verification. SQLite comparison uses `github.com/mattn/go-sqlite3`
(WAL, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE`, pool 16).
Sqlite++ retries use deterministic exponential backoff with jitter (no RNG
consumption, same workload sequence for both engines).

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cd examples/go_stress_bench
CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go run . --engine both \
  --writers 16 --clients 3000 --duration 2s --repeat 3 --order alternate \
  --seed 42 --dir /path/on/NVMe
```

## Local NVMe results (performance pass 2)

Encrypted btrfs, zstd:3, ~89% full; 12 logical cores. 16 writers × **3,000**
client goroutines, 2 s requested window, median of 3, alternating engine order;
all invariants OK, 0 failures, temp files removed (0 leftover; ~28 GiB free;
peak ~104 MiB per Sqlite++ run):

| engine | req/s | requests | reads/writes | retries | p50 | p95 | p99 | max | invariant |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **2,195** (2,060/2,195/2,305) | 7,535 | 4,114 / 3,436 | 262 | 1.26 s | **1.46 s** | 2.56 s | **3.46 s** | OK |
| SQLite3 Go | 439 (433/439/439) | 3,883 | 2,142 / 1,767 | 5 | 4.10 s | 8.14 s | 8.58 s | 8.95 s | OK |
| ratio | **5.00×** | | | | | **5.59× lower** | | **2.59× lower** | |

History: before pass 1 the same harness gave Sqlite++ **911 req/s**, p95 4.86 s,
retries 953 (2.12× vs SQLite3 Go 429 req/s). Pass 1 (catalog/session caches,
join pushdown + PK lookup join, leaf insert merge) gave 2,284 req/s, p95 1.43 s.
Pass 2 added snapshot-slot hint reuse, linear three-way leaf merge, cached
baseline page reads, and fixed a snapshot-merge lost-update edge case (same key
changed to the same value by two writers must conflict); NVMe is now near the
raw WAL-direct group-commit ceiling (~1,100 writes/s), so run-to-run spread is
~±7% on this noisy host, while tmpfs improved more visibly (below).

**Control run — same 16 writers, 300 client goroutines (median of 3):**

| engine | req/s | p50 | p95 | max | invariant |
|---|---:|---:|---:|---:|---|
| Sqlite++ | **2,345** | 121 ms | **146 ms** | 2.13 s (hot-key retry tail) | OK |
| SQLite3 Go | ~326–348 | ~440 ms | ~1.8 s | ~3.4–3.5 s | OK |

On tmpfs (`/tmp`, cheap fsync) pass 2 with 4 writers × 20 clients gave Sqlite++
**6,739 req/s** (p50 2.74 ms, p95 5.66 ms, p99 7.89 ms, max 15.15 ms, retries
~78) vs SQLite3 Go 13,925 req/s (p50 0.33 ms, p95 3.29 ms): the gap narrowed
from ~12.6× before the pass to ~2.1×, but native SQLite still wins small CRUD
when fsync is free. On NVMe FULL sync, SQLite's single writer serializes on
per-commit fsync while Sqlite++ group commit wins. This is a stress/queueing
example, not an SLO result; host is LUKS+btrfs with zstd:3 compression, noisy
and ~89% full.

## Remaining tail / next work

3,000 clients still queue on 16 connections (p95 dominated by connection-pool
queueing; 300 clients gives p95 146 ms). The 2.13 s max tail comes from a hot-key
transaction retrying many times; jittered backoff reduces retry storms but does
not eliminate same-row optimistic conflicts. Next performance work: persistent
shared page cache across auto-commit snapshots, ordered composite index prefixes
for `(account_id, id)` predicates/ORDER BY, WAL/write-amplification and
checkpoint tuning, plus `EXPLAIN QUERY PLAN`.
