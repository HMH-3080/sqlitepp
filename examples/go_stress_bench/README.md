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
connection count. Max request latency is client-side queue wait + service time.
With ~900 req/s service rate and 3,000 clients, Little's law gives seconds of
queue delay; lowering clients to 300 drops p95/max sharply while throughput is
similar. The earlier FastAPI sample also had a module-level
`threading.RLock()` serializing DB calls inside each worker, and both Node/Go
server paths paid HTTP/k6/host-CPU overhead on a 12-core host. SQLite's single
writer simply produces an even longer queue (worse tail).

## Local NVMe results (encrypted btrfs, zstd:3, ~88% full; 12 logical cores)

16 writers × **3,000** client goroutines, 2 s requested window, median of 3,
alternating engine order; all invariants OK, 0 failures, temp files removed
(0 leftover; peak ~68 MiB per Sqlite++ run; ~28 GiB free unchanged):

| engine | req/s | reads/writes | retries | p50 | p95 | p99 | max |
|---|---:|---:|---:|---:|---:|---:|---:|
| Sqlite++ | **911** (881/911/932) | 2,916 / 2,375 | 953 | 2.31 s | **4.86 s** | 5.60 s | **5.74 s** |
| SQLite3 Go | 429 (429/429/389) | 2,134 / 1,739 | 3 | 4.13 s | 8.33 s | 8.71 s | 8.96 s |
| ratio | **2.12×** | | | | **1.72× lower** | | **1.56× lower** |

(All cells are medians over the 3 repeats; `requests` 5,274 vs 3,869.)

**Queueing proof — same 16 writers, only 300 client goroutines (single 2 s run):**

| engine | req/s | p50 | p95 | max | invariant |
|---|---:|---:|---:|---:|---|
| Sqlite++ | **1,160** | 228 ms | **470 ms** | **1.04 s** | OK |
| SQLite3 Go | 307 | 415 ms | 2.11 s | 3.94 s | OK |

So max latency at 3,000 clients (~5.7 s / ~9.0 s) is dominated by waiting for
one of 16 connections, not by Sqlite++ writer serialization: with 300 clients
Sqlite++ max falls to ~1 s. On tmpfs (`/tmp`) where fsync is nearly free, Go
SQLite3 wins small CRUD (4 writers × 20 clients: 13,733 vs 1,089 req/s) because
Sqlite++'s SQL/cgo path costs more per statement; on real NVMe with FULL sync
SQLite's per-commit fsync serializes and Sqlite++ group commit wins. This is a
stress/queueing example, not an SLO result; host is LUKS+btrfs with zstd:3
compression, noisy and 88% full.
