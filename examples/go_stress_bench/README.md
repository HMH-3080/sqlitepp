# Go high-concurrency stress benchmark (goroutines, 16 writers, 3,000 clients)

Direct Go/cgo DB benchmark, no HTTP server or k6 in the measured path:
16 Sqlite++ connections / 16 SQLite pooled connections, 3,000 virtual-client
goroutines, mixed reads + explicit order transactions, latency percentiles and
invariant verification. SQLite comparison uses `github.com/mattn/go-sqlite3`
(WAL, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE`, pool 16).

```sh
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
cd examples/go_stress_bench
CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go run . --engine both \
  --writers 16 --clients 3000 --duration 2s --repeat 3 --order alternate \
  --seed 42 --dir /path/on/NVMe
```

## Why max latency is still high at 3,000 clients

3000 goroutines share only 16 DB connections. Multi-writer removes the
writer-vs-writer lock convoy; it does **not** make queueing disappear at a fixed
connection count. Request latency is client queue wait + service time + retry
time. With 3,000 clients and ~2,300 req/s service rate, p95 is dominated by
connection-pool queueing; reducing to 300 clients drops p95 to ~146 ms. In the
worst case a hot-key write transaction can retry many times and stretch max
latency (post-pass 300-client max 2.13 s is such a tail); jittered backoff /
better conflict resolution is a planned next step. The earlier FastAPI sample
also had a module-level `threading.RLock()` serializing DB calls inside each
worker, and both Node/Go server paths paid HTTP/k6/host-CPU overhead on a 12-core
host. SQLite's single writer produces an even longer queue.

## Local NVMe results after performance pass 1

Encrypted btrfs, zstd:3, ~88–89% full; 12 logical cores. 16 writers × **3,000**
client goroutines, 2 s requested window, median of 3, alternating engine order;
all invariants OK, 0 failures, temp files removed (0 leftover; ~28 GiB free;
peak ~103 MiB per Sqlite++ run):

| engine | req/s | requests | reads/writes | retries | p50 | p95 | p99 | max | invariant |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **2,284** (2,181/2,284/2,307) | 7,953 | 4,330 / 3,623 | 274 | 1.17 s | **1.43 s** | 2.40 s | **3.51 s** | OK |
| SQLite3 Go | 436 (365/436/442) | 3,893 | 2,136 / 1,757 | 3 | 4.08 s | 8.05 s | 8.49 s | 8.88 s | OK |
| ratio | **5.23×** | | | | | **5.63× lower** | | **2.53× lower** | |

Before performance pass 1 the same harness measured Sqlite++ **911 req/s**,
p95 4.86 s, max 5.74 s, retries 953 (2.12× over SQLite3 Go 429 req/s). The pass
added persistent catalog/session caches, join predicate pushdown + PK lookup
join, and three-way leaf merge for disjoint inserts/index buckets.

**Control run — same 16 writers, 300 client goroutines (median of 3, post-pass):**

| engine | req/s | p50 | p95 | max | invariant |
|---|---:|---:|---:|---:|---|
| Sqlite++ | **2,332** | 121 ms | **146 ms** | 2.13 s (hot-key retry tail) | OK |
| SQLite3 Go | 326 | 429 ms | 1.73 s | 3.54 s | OK |

On tmpfs (`/tmp`, cheap fsync) post-pass 4 writers × 20 clients gave Sqlite++
**5,896 req/s** (p95 6.23 ms, retries 58) vs SQLite3 Go 14,019 req/s (p95
3.34 ms): the gap narrowed from ~12.6× to ~2.4×, but native SQLite still wins
small CRUD when fsync is free. On NVMe FULL sync, SQLite's single writer
serializes on per-commit fsync while Sqlite++ group commit wins. Host is
LUKS+btrfs with zstd:3 compression, noisy and ~89% full; this is a stress
example, not an SLO result.
