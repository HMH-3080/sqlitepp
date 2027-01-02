<p align="center">
  <img src="assets/sqlitepp-logo.png" alt="Sqlite++ logo" width="220">
</p>

<h1 align="center">Sqlite++</h1>

<p align="center">
  <b>An optimistic multi-writer, embedded SQL database for single-server apps — built in Blood.</b><br>
  Multiple processes write to the same local database concurrently, without SQLite WAL's single-writer bottleneck.
</p>

<p align="center">
  <img alt="Blood" src="https://img.shields.io/badge/language-Blood-blue">
  <img alt="Tests" src="https://img.shields.io/badge/tests-175%20Blood%20%2B%2045%20driver%20tests-brightgreen">
  <img alt="Drivers" src="https://img.shields.io/badge/drivers-C%20%C2%B7%20Python%20%C2%B7%20Node%20%C2%B7%20Go-informational">
  <img alt="CI" src="https://github.com/HMH-3080/sqlitepp/actions/workflows/ci.yml/badge.svg">
  <img alt="License" src="https://img.shields.io/badge/license-Apache--2.0-blue">
  <img alt="Status" src="https://img.shields.io/badge/status-prototype%20%E2%86%92%20v1.0-orange">
</p>

<p>
  <a href="https://hmh-3080.github.io/sqlitepp/"><b>Landing page and benchmark explorer</b></a>
  · built with Astro in <code>site/</code>
</p>

> **Scope:** local, embedded, single-server database. It targets SQLite WAL's real pain points — one writer at a time, `SQLITE_BUSY` retries, and transaction locks held across app work — not distributed systems and not SQLite byte-format compatibility.

---

## ✨ Why Sqlite++?

SQLite WAL allows many readers, but **only one writer at a time** per database. Even writers touching completely independent tables or rows serialize behind the writer lock.

Sqlite++ takes the optimistic route:

- **Snapshot transactions** + optimistic page-level conflict validation.
- **Row-level leaf merge** for disjoint inline row updates and inserts on the same leaf page, plus Snapshot commutative merges for same-key secondary-index rowid-list additions and additive integer `UPDATE` deltas (guarded by simple `CHECK` bounds and exact dirty-row validation).
- **Adaptive commit staging** — compact lane references on memory-backed filesystems, WAL-direct framed pages (RLE-compressed when smaller, raw fallback) on durable disks — published through a short process-shared spin/futex lock with explicit leader/follower WAL fsync group commit. Recent commits mirror into a shm ring with a seqlock-published frontier; snapshot claim/release and read/begin fast paths are lock-free.
- **Online incremental checkpoint** at the oldest active snapshot horizon, with WAL compaction, lane GC, incremental CRC sidecar updates, split materialization outside the main lock, and a global WAL auto-checkpoint quota (try-lock elected).
- **Embedded drivers**: stateful C ABI, Python DB-API 2.0, Node (N-API), Go (cgo).

---

## 🚀 Performance highlights

Latest paired benchmarks on one Linux host (12 logical cores, 13 GiB RAM, temp files on `/tmp` tmpfs; full history and methodology in [BENCHMARKS.md](docs/BENCHMARKS.md)).

### Parallel scaling — tmpfs, Pass 5 phase 2 (median-of-3)

| metric | Phase 1 (`63e0885`) | Phase 2 |
|---|---:|---:|
| `--bench-scaling 2000` 16 writers | 70,411 tx/s (73% of 1w) | **147,575 tx/s (166% of 1w, 1.66×)** |
| `--bench-profile 16 2000` | 73,036 tx/s; refresh 6 + publish 6 µs | **141,226 tx/s; refresh 2 + publish 2 µs = 4 µs critical** |
| `--bench-writers 16 2000` disjoint / ranges / hot | 49,294 / 56,623 / 17,678 | **145,850 / 137,974 / 21,458 tx/s** |
| `--bench-mw2 16 300` mixed writers / readers | 21,382 tx/s / 253,169 sel/s | **44,734 tx/s / 543,967 sel/s** |

Pass 5 phase 2 shortens the publish hull (shm commit ring + seqlock frontier, prebuilt WAL page batches outside the lock, deferred WAL-index sidecar writes, snapshot release/lane GC outside the lock, lock spin tuned 8192→2048) and makes shared staging adaptive: tmpfs/ramfs defaults to compact lane staging, durable filesystems keep WAL-direct page records (framed RLE-compressed pages since Pass 7 phase 2; `Engine.set_wal_direct` / `SQLPP_WAL_DIRECT` override). The existing explicit leader/follower WAL fsync group commit batching remains; a cross-process publish batch queue was prototyped and reverted after measuring slower and unstable. Hot/ranges/queue/auto/indexed/mixed all improved or stayed within noise.

### Hot-key commutative updates — Pass 9 (tmpfs, base `ea6e901` vs Pass 9)

| workload | baseline | Pass 9 | change |
|---|---:|---:|---:|
| `--bench-writers 16 2000 delta` (single hot row) | 71,241 conflicts / 103,241 attempts; p99 15.7 ms | **0 conflicts / 32,000 attempts; p99 8.3 ms** | **−100% retries / −47% p99** |
| balance-transfer soak `8 workers × 3 s, 2 accounts` | 20,936 commits / 17,122 conflicts | **101,533 commits / 0 conflicts** | **4.85× commits**, invariant exact |
| Go stress `16 × 3000 × 10 s` (median-of-3) | 5,728 req/s; 6,047 retries; p95 779 ms | 5,653 req/s; 5,992 retries; p95 789 ms | parity (no regression) |

Pass 9 lets Snapshot transactions merge same-key secondary-index rowid-list additions (pure additions of disjoint rowids) and same-row additive integer deltas (`balance = balance - ?`, `stock = stock - ?`) when the target column is unindexed, the table has no FKs, and simple `CHECK` bounds still hold; exact base→dirty row bytes are verified, so non-additive changes still conflict. `--bench-writers` now includes the `delta` phase and per-tx p50/p99 latency. Concurrent transfers on hot accounts no longer retry; explicit transactions keep their retry loops, and Serializable stays strict page-level. Structural splits/removals/DDL/complex CHECKs still conflict.

### Multi-writer engine vs SQLite3 WAL — 16 workers × 2000 short explicit transactions (historical paired run)

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| disjoint (worker-owned tables) | **39,279 tx/s** | 26,220 tx/s | **1.50×** | 0 | 466,139 |
| ranges (disjoint rows in shared table) | **42,118 tx/s** | 24,738 tx/s | **1.70×** | 0 | 531,797 |
| hot leaf (different rows, same page) | **33,043 tx/s** | 23,118 tx/s | **1.43×** | 0 | 641,965 |

> **Real-disk check:** repeating this exact `16 × 2000` workload on the local NVMe (encrypted btrfs, full fsync) measured **788 / 668 / 698 tx/s** vs SQLite3 **158 / 159 / 156 tx/s** (**4.20–4.99×**), 0 conflicts; see [BENCHMARKS.md](docs/BENCHMARKS.md) for environment and caveats.

### Realistic read-modify-write app — 8 workers × 50 tx, 2 ms work inside transaction

| metric | Sqlite++ | SQLite3 WAL (`BEGIN IMMEDIATE`) | Ratio |
|---|---:|---:|---:|
| throughput | **3,593 tx/s** | 294 tx/s | **12.22×** |
| average latency | **2.18 ms** | 13.40 ms | **6.15× lower** |
| max latency | **2.46 ms** | 1.23 s | ~500× lower |
| conflicts / retries | 0 | 0 | — |

SQLite3 holds its single writer lock for the whole transaction including application think time; Sqlite++ overlaps work and commits optimistically.

### Heavy batched writes — 16 workers × 300 tx × 32 rows/tx

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `batch_tables` | **29,268 tx/s** (936,591 row-writes/s) | 24,980 tx/s | **1.17×** | 0 | 72,638 |
| `batch_shared` | **24,505 tx/s** (784,189 row-writes/s) | 20,309 tx/s | **1.21×** | 0 | 110,906 |
| `batch_insert` | **7,510 tx/s** (240,323 row-writes/s) | 6,623 tx/s | **1.13×** | 0 | 404,473 |

### Strong web stress — 16 writers × 3,000 virtual clients, local NVMe

3,000 pre-seeded users/accounts for the historical Express 5 s run; **10,000** for the latest FastAPI 60 s run, 16 cluster/uvicorn workers, k6 3,000 VUs mixed read/order/transfer traffic; same schema/API for SQLite3 WAL:

| stack | metric | Sqlite++ | SQLite3 WAL | ratio |
|---|---|---:|---:|---:|
| Express | req/s | **2,028** | 601 | **3.38×** |
| Express | failed checks | **0** | 12 (0.22%) | — |
| Express | avg / p95 latency | **1.15 s / 5.16 s** | 3.33 s / 5.97 s | avg 2.90× lower |
| FastAPI | req/s | **2,351** | 291 | **8.07×** |
| FastAPI | failed checks | **0** | 0 | — |
| FastAPI | avg / p95 latency | **1.24 s / 2.26 s** | 9.32 s / 24.18 s | avg 7.5× / p95 10.7× lower |

Latest NVMe run (2026-12-30, post-Pass-7/8): FastAPI 16 workers × 3,000 VUs × **60 s** with 10,000 accounts, measured **145,045 requests / 2,351 req/s vs 21,545 / 291 req/s (8.07×)**, avg/p95/max **1.24/2.26/4.74 s vs 9.32/24.18/48.37 s**, 29,382 vs 4,814 orders, 0 failed checks, balance/checkpoint/backup PASS. Express row is the earlier 5 s recorded NVMe run.

Balance conserved (`10,000,000,000` for the 10,000-account FastAPI run), checkpoint during load and backup/restore PASS; high VU load exceeds the p95<1.5s k6 threshold on the 12-core host (this is a contention stress example). Full tables/caveats in [BENCHMARKS.md](docs/BENCHMARKS.md).

**Go direct stress (no HTTP layer):** 16 writers × 3,000 client goroutines, 5,000 accounts / 1,000 products / 5,000 seed orders, mixed reads/order transactions on local NVMe, **60-second window** per engine. Latest NVMe run (2026-12-30, post-Pass-7/8): Sqlite++ **1,706 req/s** (106,123 requests), p50 1.69 s, p95 **2.40 s**, p99 3.72 s, max 5.18 s, retries 4,231, 0 failures, invariants OK vs SQLite3 Go 291 req/s (20,255 requests), p50 7.13 s, p95 27.88 s, p99 40.56 s, max 67.97 s = **5.86× throughput / 11.62× lower p95 / 13.11× lower max**. Previous 2026-12-28 run recorded 857 vs 322 (2.67×); earlier 2026-12-27 975 vs 325 (3.00×); run-to-run NVMe spread is ~±7–15% on this noisy encrypted host. Composite prefix join micro read dropped 151 µs → **17.7 µs**; the later read-path pass (`perf/read-gap`) cut the benchmark join query from 520→51 µs at 10k orders and raised paired 20k tmpfs mixed throughput ~2.0× (on the earlier 100/100/500 dataset). See [examples/go_stress_bench/README.md](examples/go_stress_bench/README.md) and [BENCHMARKS.md](docs/BENCHMARKS.md).

**Python mixed OLTP (NVMe, 12 workers × 60 s, startup-excluded):** latest 2026-12-30 run measured Sqlite++ **1,552 vs 343 req/s (4.52×)** (93,208 vs 20,684 requests), combined p50/p95 7.93/16.72 ms vs 3.74/95.46 ms, write p95 16.95 ms vs 432.97 ms, retries 91 vs 0, failures 0, invariants OK; previous 2026-12-28 was 1,074 vs 276 (3.89×), P1c 1,104 vs 306 (3.61×). See [examples/README.md](examples/README.md).

### Realistic mixed OLTP + analytics workload — `/tmp` tmpfs (steady-state, startup-excluded)

`benchmarks/real_workload_bench.py`: 4 worker processes for **60 seconds** each
(55% point/join/correlated-subquery/grouped-scan reads, 45% explicit order
transactions with balance+stock updates and insert; 5,000 accounts / 1,000
products / 5,000 seeded orders; the orders table grows during the run),
`--warmup 20` rolled back behind a ready/go barrier so interpreter
startup/import/connect/shutdown are excluded from timing; Python driver layer,
SQLite3 WAL FULL + `BEGIN IMMEDIATE` + `busy_timeout=5000`, `--seed 42`
(duration mode verifies per-engine invariants):

| engine | req/s (60 s) | reads | writes | retries/conflicts | read p50 / p95 | write p50 / p95 | invariant |
|---|---:|---:|---:|---:|---:|---:|---|
| Sqlite++ | **2,604** | 85,941 | 70,353 | 23 | 0.12 / 15.12 ms | 0.19 / 0.40 ms | OK |
| SQLite3 WAL | 2,266 | 74,814 | 61,242 | 0 | 0.02 / 19.53 ms | 0.05 / 0.35 ms | OK |
| ratio | **1.15×** | | | | | | |

On the earlier 100/100/500-dataset fixed 20,000-request paired comparison
(median of 3), the read-path pass delivered **~2.02× Sqlite++ throughput**
(2,965→5,988 req/s; ratio vs SQLite3 0.24×→0.49×; read p50 0.65→0.14 ms, read
p95 8.48→5.15 ms, write p50 0.31→0.19 ms). Enlarging the dataset cut conflicts
2,371 → 17; in 60-second duration mode the growing orders table makes later
grouped/correlated scans heavier for both engines (latest 2026-12-30 Pass 7 phase 2 run: 2,604 vs 2,266 req/s, **1.15×**; max latency **29.4 vs 66.3 ms**; orders 75,353 vs 66,242, retries 23 vs 0; phase 1 was 2,473/2,187 = 1.13×, Pass 6 was 2,491/2,172 = 1.15× and pre-Pass-6 1,461/2,202 = 0.66×). In fixed-request mode
cross-engine final tables are identical; duration mode verifies per-engine
balance/stock/order invariants. The read-path pass adds correlated index planning,
ordered PK-join LIMIT early stop, hash/simple-column aggregate fast paths with
streaming leaf-page accumulation, simple single-table SELECT/B-tree leaf/insert
fast paths, unchanged-index UPDATE skipping, connection-local parsed-statement
and version-validated catalog caches across transactions, decode_row_selected
streaming, and Python schema-version metadata caching + packed row fetch. Pass 6
moved tmpfs mixed to 1.15× SQLite3 (max latency still shows checkpoint spikes,
127.5 ms vs 64.4 ms). On durable
NVMe FULL-fsync workloads Sqlite++ wins throughput and tail latency (historical
pre-fix NVMe numbers: 924 vs 383 req/s / 2.41×, startup time included — see
[BENCHMARKS.md](docs/BENCHMARKS.md) for full methodology and caveats).
CI enforces a catastrophic-regression guard via `benchmarks/perf_gate.py
--min-rate 600` (the enlarged default dataset measured ~3,100 req/s locally on a
single gate run; the threshold remains a conservative noise-tolerant floor).

### Web app samples — FastAPI + Express under k6, 8 workers × 32 VUs × 5s

Equivalent apps on **ordinary SQLite3** (WAL, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE`) run the exact same k6 workload and checks.

**Mixed traffic (reads + order inserts + transfers, 16 accounts):**

| stack | Sqlite++ | SQLite3 | Sqlite++ ratio | Sqlite++ p95 | SQLite3 p95 | Sqlite++ max | SQLite3 max |
|---|---:|---:|---:|---:|---:|---:|---:|
| FastAPI 8 workers | **3,739 req/s** | 3,115 | **1.20×** | **20.30 ms** | 35.62 ms | **111 ms** | 630 ms |
| Express 8 workers | **9,075 req/s** | 6,993 | **1.30×** | **7.37 ms** | 14.37 ms | **45 ms** | 137 ms |

**Write-heavy — atomic transfers only, 256 accounts:**

| stack | Sqlite++ | SQLite3 | Sqlite++ ratio | Sqlite++ p95 | SQLite3 p95 | Sqlite++ max | SQLite3 max |
|---|---:|---:|---:|---:|---:|---:|---:|
| FastAPI 8 workers | **3,333 req/s** | 1,577 | **2.11×** | **20.17 ms** | 83.72 ms | **67.5 ms** | 1,130 ms |
| Express 8 workers | **5,850 req/s** | 4,083 | **1.43×** | **10.78 ms** | 27.50 ms | **44.2 ms** | 207 ms |

All runs: **0 HTTP failures**, balance conserved, checkpoint during traffic `Done`, backup/restore verification **PASS**.

> **Honest note:** at low concurrency (2 workers) on simple CRUD traffic, ordinary SQLite is faster at the app layer (FastAPI 2,296 vs 1,907 req/s; Express 6,373 vs 2,674) because its mature C/C++ library and native drivers dominate per-request overhead. As worker concurrency and write contention rise (8 workers), SQLite's single-writer lock queues requests and Sqlite++'s optimistic multi-writer design leads throughput and tail latency. Both comparisons are on tmpfs, single sample.

<details>
<summary><b>Reproduce benchmarks & fairness caveats</b></summary>

```sh
blood build sqlpp.main -o /tmp/sqlpp

# Engine-level paired comparisons
python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
python3 benchmarks/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
python3 benchmarks/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp

# Web samples (Sqlite++ and ordinary SQLite equivalents)
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh
python3 examples/web/loadtest.py --app fastapi --python /path/to/venv/bin/python --workers 8 --vus 32 --duration 5s
python3 examples/web/loadtest.py --app fastapi-sqlite --python /path/to/venv/bin/python --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
python3 examples/web/loadtest.py --app fastapi --python /path/to/venv/bin/python --workers 8 --vus 32 --duration 5s --mix transfers --accounts 256
# same with --app express / express-sqlite
```

- Numbers are tmpfs, single sample, 16 workers on 12 logical cores; includes process spawn/HTTP overhead.
- SQLite3 runs `synchronous=FULL`, `wal_autocheckpoint=0` (engine tests) and `busy_timeout=0` with immediate retry; SQLite's "conflicts" are lock retries, not Sqlite++ stale-snapshot conflicts.
- Web load-test servers use synchronous Python/Node handlers and app-level retry loops; SQLite apps use `busy_timeout=5000`. Real-disk results (fsync-dominated, noisy on this host) are recorded in [BENCHMARKS.md](docs/BENCHMARKS.md).

</details>

---

## ⚡ Quick start

```sh
# CLI
blood build sqlpp.main -o sqlpp

./sqlpp app.db "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO users VALUES (1, 'Alice'); SELECT * FROM users;"
./sqlpp app.db < examples/sql/demo.sql          # schema/indexes/joins/aggregates/subqueries/VACUUM
./sqlpp --repl notes.db < examples/sql/repl_demo.txt
./sqlpp --bench                            # single-process timed stages
./sqlpp --bench-writers 16 2000            # cross-process optimistic writers
```

```sh
# Run all checks
blood check
blood lint
blood test          # 175 Blood tests

# Stateful C ABI library + header
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
```

**Drivers** (tests: 24 Python + 10 Node + 11 Go):

```sh
# Python DB-API 2.0
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so python3 -m unittest discover -s python/tests

# Node N-API addon + sync wrapper
SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh
node --test node/test/sqlpp.test.mjs

# Go cgo package
(cd go/sqlpp && CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go test ./...)
```

**Web samples + k6 load tests:** [examples/web/README.md](examples/web/README.md) (`FastAPI`, `Express`, ordinary SQLite equivalents, `loadtest.py` runner).

## 📦 Release artifacts

Tagged `v*` releases are built by [`.github/workflows/release.yml`](.github/workflows/release.yml)
with release-mode binaries and smoke-tested before publishing:

- `sqlpp-<version>-linux-x86_64.tar.gz` — `bin/sqlpp`, `lib/libsqlpp.so`, `include/sqlpp.h`, C examples, docs.
- `sqlpp-<version>-windows-x86_64.zip` — `bin/sqlpp.exe`, `bin/libsqlpp.dll`, `lib/libsqlpp.lib`, header, C examples, docs.
- `sqlpp-<wheel-version>-py3-none-linux_x86_64.whl` / `sqlpp-<wheel-version>-py3-none-win_amd64.whl` — Python DB-API wheels with the native library bundled (`python -m pip install <wheel>`; wheel versions are PEP 440 normalized, e.g. `0.1.0-rc.1` → `0.1.0rc1`).
- `SHA256SUMS` — verify with `sha256sum -c SHA256SUMS`.

Release candidates use tags such as `v0.1.0-rc.1` (marked pre-release); the
packaging policy, local dry-run commands and limits (unsigned artifacts,
generic Linux wheel tag, Node/Go source-first) are in
[docs/RELEASING.md](docs/RELEASING.md).

---

## 🧩 What works today

### Engine & storage
- 4096-byte pages, WAL v2 with per-record CRC-32 + commit records, torn-tail/header recovery, snapshot reads; a readable WAL header from an unsupported WAL version, page size or format stamp is refused with an explicit error instead of being reset.
- Optimistic multi-writer commits (`Snapshot` / `Serializable`), first-committer page validation, Snapshot leaf merge for disjoint inline row updates/inserts and dirty-side deletes on a shared leaf (including commits whose only page-0 change is the free-list head, Pass 10), and Pass 9 commutative merges: same-key inline secondary-index rowid-list additions and single-row PK-equality additive integer `UPDATE` deltas guarded by exact dirty-row bytes and simple `CHECK` bounds (`Serializable` and complex/FK/indexed cases stay conflict-strict).
- Main-file checksum sidecar (`-sum`, per-page CRC), poisoned-handle state on IO failures, directory fsync on open.
- Online/incremental checkpoint at the oldest active snapshot horizon, compact WAL tail + consolidated lane file, snapshot-epoch lane GC, global WAL quota with try-lock elected automatic checkpoint (default 64 MiB). Checkpoint materializes horizon pages outside the main lock (`-sum` updated incrementally from written pages, tables checksummed), then takes the lock only for the `(H0, H]` delta + fsync + WAL reset; `.stats` reports `ckpt_lock_ns`.
- **Pass 25 Blood 0.0.29/0.0.30 adoption audit (2027-01-02):** migrated the FFI manifest to `Ffi.links` (official rewrite pass), sealed `Engine` with `@sealed`, enabled lexicon lint and fixed its `enum_none_variant`/`default_boilerplate` findings (`SubEval.Absent`, package-`priv` quota constant); `@sealed` on the extern `ShmLockSys` service was evaluated and rejected by the compiler. Remaining 0.0.29 surface (Log.Sim, sorted_by_key, crc32c, new pkgs, musl archives, test helpers) is audited with reasons in BENCHMARKS.md Pass 25. No engine/SQL/format changes.
- **Pass 24 Blood 0.0.30 toolchain upgrade (2027-01-02):** upgraded the pinned Blood toolchain **0.0.28 → 0.0.30** (`package.blood` toolchain + `verify` lock `v0.0.30` commit `c28f0905`; CI/release workflows, CONTRIBUTING, bug template and site quickstart follow). Blood 0.0.29 tightens capability wiring — `std.os.from_raw` now requires `std.os.Libc` — so raw-descriptor helpers and their call chains now declare `std.os.Libc` in `needs`, and roots (`main`, C ABI exports, tests) `provide` it explicitly; semantics unchanged. 0.0.30 is a point release with no public `std`/`pkg` signature changes (staged-build digest layout fix, ownership tightening, Clang 18+ floor only for non-Windows AArch64). Verified: `blood check`, lint 0, **175/175** Blood tests, generated `include/sqlpp.h` unchanged. See BENCHMARKS.md Pass 24.
- **Pass 21 site + benchmark refresh (2026-12-31):** rebuilt the Astro landing page in the black/red editorial style of blood-lang.org (huge Anton wordmark, ink grain, red stamp highlights, rail sections, mono ledger tables), centralized benchmark data in `site/src/data/benchmarks.ts`, led with the strongest verified numbers while keeping the weak mixed-tmpfs result and single-run caveats visible, separated SQLite comparisons from same-engine scaling/engineering panels, **featured the direct multi-writer write comparison against SQLite3 WAL** (`compare_sqlite3.py`, 16 workers × 2,000 tx, disjoint / ranges / hot leaf, 4.2–5.0× NVMe single sample with tmpfs caveat) as the first benchmark panel and wide headline card, added a Windows event-wait sample, added a strict-type comparison table against SQLite3 (BOOLEAN, UUID, DATE/TIME/TIMESTAMP, JSON, DECIMAL with honest caveats), updated platform/SQL limits and fixed runnable driver quickstarts (including Windows/Node). See [site/README.md](site/README.md).
- **Pass 20 Windows Node + Go driver parity (2026-12-31):** Windows x64 CI now builds and runs the Node N-API addon (`node/binding.gyp`, `node/build.ps1`, node-gyp; **10/10** tests) and the Go cgo driver (MinGW-w64 `gcc`, explicit `libsqlpp.lib` link; **11/11** tests) alongside Python 24, C ABI examples, differential smoke and cross-process queue probe. Windows driver matrix parity with Linux achieved; docs updated. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 20.
- **Pass 19 stability/conformance hardening (2026-12-31):** fixed `ORDER BY` 1-based column ordinals for non-aggregate and grouped aggregate queries (previously treated as constant keys); expanded differential coverage from 85 to **126 statements** per seed and CI now runs **8 seeds** (1/7/42/99/2/3/5/8); added `docs/SQL_CONFORMANCE.md` feature matrix/known differences and **175 Blood tests**. See [BENCHMARKS.md](BENCHMARKS.md) Pass 19.
- **Pass 17 Windows event-driven lock waits (2026-12-31):** Windows shared engines now use canonical-path-hashed named auto-reset events for commit-lock handoff (`SetEvent`/`WaitForSingleObject`) and group-sync wakeups instead of fixed 10 ms `Sleep` polling, with polling fallback when event registration is unavailable. Windows cross-process `mw_probe queue` **305 → 633 tx/s (2.08×)** single CI sample; Linux futex paths unchanged. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 17.
- **Pass 16 Blood 0.0.28 + Windows x64 support (2026-12-30):** upgraded pinned Blood toolchain to **0.0.28** (Windows x86_64 archive, per-OS `Ffi.linux`/`Ffi.windows`); shared-memory sidecars now map by path (`sqlpp_shm_map_path`, Win32 `CreateFileMappingW`/`MapViewOfFile` on Windows), with Win32 PID-liveness (`OpenProcess`), `BCryptGenRandom`, QueryPerformanceCounter timers, polling lock/sync waits and `bcrypt` link libs. C ABI examples are portable; Windows CI runs **174/174** Blood tests, CLI build, differential SQL smoke, Python 24 tests, C examples and cross-process `mw_probe queue`. Node/Go Windows driver parity was completed in Pass 20. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 16.
- **Pass 15 stability correctness hardening (2026-12-30):** shared mode now conflicts when a transaction frees a page modified after its snapshot, closing a rare 16-writer queue lost-row/`DELETE rowcount=0` bug caused by deferred FREE stamping overwriting newer rows while the merged sibling kept stale contents. Deterministic shared regression test added (**174 Blood tests**); 16-process queue probe **150/150** runs clean (720k tx), Go stress 60 s + median-of-5 10 s **0 failures**, `mw_probe` all workloads PASS (`queue` conflicts/tx **0.06 → 0.05**), and Go stress now retries typed retryable reads plus `SQLPP_TOO_MANY_SNAPSHOTS` via `sqlpp.IsRetryable`. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 15.
- **Pass 14 experimental trade-off (2026-12-30):** table-leaf `la_full` overflow split merge cuts Go stress retries **63%** and p99 **7%** but costs ~7% throughput (split work inside commit lock); kept experimental, not a default throughput win. 173 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 14.
- **Pass 13 right-sibling redirect (2026-12-30):** when dirty additions exceed the left leaf's new parent separator after a competing split, merge routes them into the latest right sibling leaf (bounds/duplicate/fit checked) without rewriting the parent or changing page layout; publish includes the extra page only for redirected merges. Go stress (median-of-3): throughput **+3.4%**, retries **−9.7%**, p95 **−19%**, p99 **−5%**, 0 failures. 172 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 13.
- **Pass 12 split-aware leaf merge (2026-12-30):** `insert_rec` records parent hints; when a competing commit splits a leaf, unchanged dirty base keys that moved to the new sibling are dropped as long as every merged key stays inside the latest parent separator range (root splits and out-of-range additions still conflict; page layout unchanged). `mw_probe queue` conflicts **148 → 125 (−16%)**, indexed −4%; Go stress parity with invariants exact. 171 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 12.
- **Pass 11 dirty-side delete merging (2026-12-30):** `btree_delete` records per-leaf delete intents so a transaction deleting old queue rows can merge with concurrent disjoint inserts/updates on the same leaf when latest still has those keys unchanged; delete/update races, latest-side deletes and split-moved keys still conflict. `mw_probe queue` conflicts/tx **0.22 → 0.06 (−72%)** with **+16–50%** throughput; `--bench-mw2 16 300` queue conflicts **362 → 312 (−14%)**, throughput **+6%**. 169 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 11.
- **Pass 10 freelist-only page-0 merge relaxation (2026-12-30):** leaf merge is no longer blocked when a competing commit rewrote catalog page 0 *only* in its free-list head (bytes 8..16); DDL/VACUUM/structural page-0 rewrites still conflict (VACUUM bumps a trailing page-0 marker when catalog padding allows). `mw_probe` ins_indexed conflicts/tx **0.32 → 0.18 (−44%)**; hot Python mixed retries **−42%** (+5–6% req/s); Go stress/bench-mw2 parity. Split-shape/coalescing prototypes were reverted after intermittent queue row loss. 167 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 10.
- **Pass 9 hot-key commutative merges/retry observability (2026-12-30):** `btree_merge_leaf_values` same-key merge now union-adds sorted inline secondary-index rowid lists (pure additions, disjoint rowids; removals/overlap/overflow conflict) and applies recorded additive integer row deltas (`SET c = c ± ? WHERE pk = ?`, non-indexed integer column, no FKs, simple CHECK bounds intersected, exact dirty-row equality) for Snapshot transactions; savepoint rollback restores delta/index-leaf state and Serializable stays page-level. Hot delta bench (`--bench-writers 16 2000 delta`) conflicts **71,241 → 0**, attempts **103,241 → 32,000**, p99 **15.7 → 8.3 ms**; hot-account transfer soak (8×3 s, 2 accounts) **20.9k → 101.5k commits (4.85×)**, **17,122 → 0 conflicts**, exact sum. `--bench-writers` now prints per-tx p50/p99 and includes `delta`. 166 Blood tests. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 9.
- **Pass 8 phase 2 resource limits/backpressure:** snapshot registry expanded to 16,384 shm slots (1,024 file fallback) with `Error.TooManySnapshots`; configurable transaction dirty-page and database page quotas (`set_tx_quota_pages`/`set_page_quota_pages`, C ABI/Python/Node/Go) reject over-quota commits with `Error.Quota`/`SQLPP_QUOTA` after clean snapshot/free-claim release; `.stats` exposes quota settings and `snapshot_capacity`.
- **Pass 8 phase 1 online backup:** `Db.backup_to`/C ABI/driver `backup()` pins a read snapshot and streams pages + checksum sidecar to temporary files then atomically renames them, so backup works while other connections have active read/write transactions (no checkpoint/idle-horizon requirement).
- **Pass 7 phase 2 framed page compression:** PackBits RLE page frames (raw fallback) now back lane staging (`LANE_VERSION` 3; logical quota/API bytes preserved separately) and WAL-direct format-2 `KIND_PAGE` payloads (legacy format 0/1 raw WAL still replays). tmpfs 10 s lane bytes **49→13 MB**, run dir **~73→41 MB** (~3% short-run CPU cost); paired 60 s mixed **2,604 vs 2,266 req/s = 1.15× SQLite3 WAL**, max latency **29.4 vs 66.3 ms**. See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 7 phase 2.
- **Pass 7 phase 1 checkpoint/allocator/lane GC:** connection-local reuse of shared page-id batches removes 32-id sparse gaps (60 s main file 518→38 MB), global lane-byte footprint in shm makes the auto-checkpoint quota global across writers, and lane GC runs lock-free/deferred instead of truncating ~50 MB lanes under the main lock (60 s max latency 131→31 ms; paired vs SQLite3 1.13× with max 39.6 vs 49.0 ms). See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 7 phase 1.
- **Pass 6 read/CPU caches:** connection-local parsed-statement ring cache for `Db.exec`/`exec_script`, version-validated catalog cache reused across session and explicit transactions (no per-transaction catalog decode/CHECK re-parse), and streaming single-table GROUP BY aggregation over raw B-tree leaf pages with a reusable selected-column row decoder; mixed tmpfs 60 s **1.15×** SQLite3 WAL (was 0.66×). See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 6.
- **Lock-free snapshots + shortened commit hull (Pass 5):** CAS snapshot slots with epoch/checkpoint guards, lock-free `begin_read`/`begin_write` fast paths when current, a 256-entry shm commit ring + seqlock-published `(last_txid, wal_end)` frontier, prebuilt WAL page batches outside the publish lock, and a best-effort deferred WAL-index sidecar (WAL is authoritative on recovery). See [BENCHMARKS.md](docs/BENCHMARKS.md) Pass 5 for G2 numbers.
- **Shared commit staging (adaptive default):** on durable filesystems shared commits default to WAL-direct framed page records (PackBits RLE-compressed with 8-byte frame header when smaller, raw fallback; `WAL_FORMAT_VERSION` 2 still reads legacy format 0/1 raw records) covered by one group WAL fsync; on memory-backed filesystems (tmpfs/ramfs) they default to compact lane staging (`LANE_VERSION` 3 frames, logical quota accounting preserved, 56-byte WAL lane records) to minimize lock hold time. `Engine.set_wal_direct` / `SQLPP_WAL_DIRECT=1|0` overrides. Recent commits are mirrored in a shm ring and the published frontier is seqlock-protected, so refresh/begin paths avoid file syscalls; WAL-index sidecar writes are deferred outside the publish lock and WAL is authoritative on recovery. Process-shared hybrid spin/futex lock (`-shm` expanded snapshot registry 16,384 slots + 1,024-slot file fallback, shared freelist/returned-page stacks, lane-bytes counter, commit ring/checkpoint state; shm layout magic bumped, 1,260,000 bytes) with flock fallback on virtual FS; shared freed pages are linked and published under the commit lock instead of as validated page-0 writes.
- **Explicit cross-process leader/follower WAL group commit**: writers register WAL ends under the publish lock; one elected process fsyncs for all pending writers and wakes followers via a shm futex; sync failures poison callers; checkpoints flush pending WAL durability before rotating the WAL inode. Dead-owner recovery treats zombie PIDs as dead (`/proc/<pid>/stat` state `Z`). Sync modes are configurable via Engine/Db/C ABI/Python (`FULL` default, `NORMAL` skips per-commit WAL fsync, `OFF` skips commit fsyncs; checkpoints still sync main/WAL/sum); `--bench-profile` reports per-stage commit breakdown (lane write/sync, lock, refresh, publish, WAL sync).

### SQL layer
- B+tree tables keyed by hidden rowid / `INTEGER PRIMARY KEY`; per-table/per-index `TMET` root metadata pages; overflow chains; leaf merges; freelist reuse; `VACUUM`. **Ordered single/composite secondary indexes** use nested B-trees (one level per indexed column) with leading-column equality/range scans, full-tuple equality/UNIQUE, and ordered `ORDER BY` scans for all-INT indexes (same direction) with LIMIT early stop; `EXPLAIN QUERY PLAN` is supported via CLI/SQL, prepared statements and drivers (columns `id,parent,notused,detail`). Prepared statements keep the parsed AST immutable and resolve `?` values at runtime (no AST clone/bind per execution); `Prepared.bind` remains available for API compatibility.
- SQL DDL: `CREATE TABLE` with `NOT NULL`/`UNIQUE`/`DEFAULT`/`AUTOINCREMENT`/column & table `CHECK`/`REFERENCES` and table `FOREIGN KEY`, `CREATE [UNIQUE] INDEX` (with `IF NOT EXISTS`), `CREATE VIEW`/`DROP VIEW` (`IF NOT EXISTS`/`IF EXISTS`), `DROP TABLE/INDEX` (`IF EXISTS`), `ALTER ADD COLUMN`, `ALTER RENAME TO`, `ALTER RENAME [COLUMN] ... TO ...`, `VACUUM`, session `BEGIN/COMMIT/ROLLBACK`.
- Strict declared types (F2): `BOOLEAN` (strict 0/1 with `TRUE`/`FALSE` literals), `UUID` (canonical text parsed to 16-byte BLOB, canonical lowercase text projection, UUID equality with text literals), `DATE`/`TIME`/`TIMESTAMP` (fixed-width UTC text with strict calendar validation and offset-to-UTC normalization; lexical order = chronological), `JSON` (strict RFC 8259 validation on every write), and exact `DECIMAL(p,s)` (i64 scaled by 10^s, scale packed in catalog flags, precision stored per column, exact text/int input, strict overflow/scale errors, exact SUM/MIN/MAX and ordered indexes). Scalar functions include `uuidv4()`, `uuidv7()` (v7 monotonic with clock-rollback clamp), `date/time/datetime/julianday/unixepoch/strftime`, and `json_valid/json_extract/json_type/json_array_length`; dynamic defaults `DEFAULT (uuidv4())` / `DEFAULT (uuidv7())` / `DEFAULT CURRENT_TIMESTAMP` evaluate per inserted row and survive dump/restore.
- Scalar expressions across WHERE/JOIN ON/HAVING/GROUP BY/ORDER BY/SELECT projections/UPDATE SET (M7a-4): arithmetic `+ - * / %`, unary `-`, string concat `||`, parentheses, searched and simple-form `CASE [expr] WHEN ... THEN ... ELSE ... END`, `CAST(expr AS INTEGER|TEXT|REAL|BLOB)`, `COALESCE`/`IFNULL`/`NULLIF`, and functions `lower/upper/length/substr/trim/ltrim/rtrim/abs/round` plus `last_insert_rowid()`, `uuidv4()`, `uuidv7()`, date/time functions and JSON functions; aggregate expressions like `SUM(x) + 1` in SELECT/HAVING/ORDER BY; `IN`/`BETWEEN`/`LIKE` with scalar left operands; `?` parameters bind inside expressions; arithmetic/string/comparison SQL NULL semantics (division/modulo by zero → NULL).
- Queries: `SELECT [DISTINCT]`, virtual `rowid`/`oid`/`_rowid_` column for single tables (SELECT/WHERE/ORDER BY, UPDATE/DELETE WHERE), `INNER/LEFT/RIGHT/FULL/CROSS JOIN`, comma joins and `USING(...)`, `WHERE` with three-valued NULL logic, uncorrelated & correlated `IN`/`EXISTS` and scalar subqueries (arbitrary scalar left sides), derived tables, non-recursive CTEs (`WITH`, multiple, column lists), views, `UNION`/`INTERSECT`/`EXCEPT` (`ALL`/`DISTINCT`), `GROUP BY`/`HAVING` over expressions, `COUNT/SUM/AVG/MIN/MAX` over columns or scalar expressions (e.g. `SUM(x + 1)`, `COUNT(CASE WHEN ... THEN 1 END)`), aggregate expressions, `ORDER BY` expressions/aggregates/aliases/ordinals and `LIMIT/OFFSET`, aliases/qualified columns.
- DML: `INSERT` with column defaults/explicit `DEFAULT`, `INSERT OR IGNORE`/`INSERT OR REPLACE`, `INSERT ... SELECT`, `ON CONFLICT ... DO NOTHING` / `DO UPDATE SET ... [WHERE ...]` using `excluded.col`, and `RETURNING` on INSERT/UPDATE/DELETE/UPSERT; `UPDATE` supports expressions/IPK moves; `DELETE` supports scalar/correlated predicates and immediate `ON DELETE CASCADE`/`SET NULL`/`RESTRICT` foreign-key actions; `SAVEPOINT`/`RELEASE`/`ROLLBACK TO`; constraints (`CHECK`, `FOREIGN KEY`, `NOT NULL`, `UNIQUE`) enforced on writes; `ALTER TABLE DROP COLUMN` for unreferenced columns.
- Prepared statements with `?` bind parameters in values (including `DEFAULT`), `UPDATE`/UPSERT assignments/WHERE, `DELETE`/`SELECT` predicates, `IN`/`BETWEEN`, correlated/scalar subqueries, CTEs/views, JOIN `ON`, `LIKE` patterns and `LIMIT`/`OFFSET`; parameters are resolved at runtime against the borrowed parsed AST (identifiers/DDL remain literal-only; a cost-based plan cache is roadmap).
- Constraints: `NOT NULL`, `UNIQUE` (auto single-column indexes), `DEFAULT`, `AUTOINCREMENT` (persistent monotonic sequence), column/table `CHECK`, immediate `FOREIGN KEY`/`REFERENCES` restrict enforcement.

### Embedding & tooling
- **Stateful C ABI** (`c_api_state.blood`, declarations in `include/sqlpp.h`): opaque connection/statement handles, `prepare/bind/step/reset/columns`, transactions, error codes/messages, checkpoint/backup, lane quota and sync-mode config (`sqlpp_set_sync_mode`/`sqlpp_sync_mode`), `sqlpp_last_insert_rowid`, `sqlpp_schema_version` (driver metadata-cache invalidation), and `sqlpp_fetch_row_pack` (packed row fetch that advances the cursor).
- **Python** DB-API 2.0 driver (`python/sqlpp/`): connections/cursors, qmark bindings, transactions, `executemany`/`executescript`, fetch/iteration, `rowcount`/`lastrowid`, adapters for `uuid.UUID`, `decimal.Decimal`, `datetime`/`date`/`time`, exception hierarchy, context manager, `sync_mode`/`set_sync_mode`.
- **Node** N-API addon + synchronous wrapper (`node/sqlpp.js`): `connect`, prepared statements, transactions, backup/checkpoint, `lastInsertRowid()`, `Date` parameter adapter, error classes.
- **Go** cgo package (`go/sqlpp`): `Open/Run/Query/Prepare`, transactions, materialized `Rows`/`Scan`, `LastInsertRowid()`, `time.Time` bind/scan adapters, typed errors.
- Interactive CLI/REPL with `.tables`, `.schema`, `.stats`, `.integrity_check`, `.dump`, `.backup`, `.restore`, `.checkpoint`.
- Benchmark harnesses + differential SQL test + web samples with k6 + multi-process kill/respawn soak harness (`benchmarks/soak_test.py`).

<details>
<summary><b>Detailed limits & roadmap gaps</b></summary>

- **Types:** `NULL`, `INTEGER`, `BOOLEAN` (strict 0/1), `UUID` (16-byte canonical BLOB with text parsing/projection), `DATE`/`TIME`/`TIMESTAMP` (strict UTC text), `JSON` (validated TEXT), `DECIMAL(p,s)` (exact scaled i64, p ≤ 19; AVG on DECIMAL and REAL input to DECIMAL rejected), `TEXT`, `REAL` (f64; integer literals/params are coerced to REAL in REAL columns), `BLOB` (hex `X'...'` literals + bind APIs), including REAL/BLOB compare/order/aggregate (SUM/AVG numeric; integer AVG remains integer division) and hash-based secondary/unique index maintenance (planner falls back to table scan for REAL/BLOB predicates).
- **Not supported yet:** recursive CTEs; `GLOB`; `LIKE ... ESCAPE`; `GROUP BY` ordinals; window functions; triggers; `CREATE VIEW` column lists; deferred FKs and `ON UPDATE` FK actions; table-level composite `UNIQUE(...)`/`PRIMARY KEY(...)` declarations (use `CREATE UNIQUE INDEX` / single-column PK); partial/expression indexes; `ALTER TABLE ADD COLUMN ... DEFAULT`; correlated compound/set-operation subqueries; `alias.*`; `ALTER TABLE DROP COLUMN` on PK/indexed/FK/CHECK-referenced columns; placeholders in identifiers/DDL; binary CAT8 and earlier databases (CAT9 has no migration yet); SQLite byte-format compatibility; multi-node/distributed. See [docs/SQL_CONFORMANCE.md](docs/SQL_CONFORMANCE.md) for the tested feature matrix and intentional differences.
- **Driver limits:** rows materialized on first step; synchronous Python/Node/Go APIs; Python/Node/Go drivers cache prepared statements (64 per connection/db; explicit prepared statements also available). Type adapters are driver-specific: Python binds `uuid.UUID`/`decimal.Decimal`/`datetime`/`date`/`time`, Node binds `Date`, and Go binds/scans `time.Time`; other strict types (BOOLEAN/UUID/date-time/JSON/DECIMAL) pass as canonical text unless a native adapter exists, and the C ABI keeps the five basic value types with documented canonical-text handling for the new types. UPDATE/aggregate expression rules follow the SQL subset above.
- **Durability/performance:** benchmarks include tmpfs and cautious local encrypted-btrfs NVMe (single-sample); `NORMAL`/`OFF` sync modes trade power-loss durability for speed (only `FULL` is power-loss-safe; checkpoints still sync), and WAL-direct shared commits grow the WAL by framed page records until checkpoint (64 MiB default quota); memory-backed filesystems default to compact lane records while durable disks keep WAL-direct. `backup_to` pins a read snapshot and streams the latest committed state to a standalone binary main file plus `<dest>-sum` sidecar at that snapshot, so other connections may keep reading and writing while the backup runs (only the calling connection must be outside a session transaction). `.integrity_check` verifies catalog/table-row/index-tree consistency including nested composite indexes but is not a full page-fault/checkpoint staleness audit; snapshot capacity is 16,384 slots in shm (1,024-slot file fallback) with a typed `TooManySnapshots` error at exhaustion; per-transaction dirty-page and logical database-page quotas are configurable (`set_tx_quota_pages`/`set_page_quota_pages`, 0 disables) and reject over-quota commits with typed `Quota`/`SQLPP_QUOTA` while releasing the transaction cleanly. Each connection keeps a persistent 512-page version-validated LRU cache across statements/transactions, a bounded parsed-statement cache for `Db.exec`/`exec_script`, and a version-validated catalog cache reused across transactions (no cross-process shared page cache or deeper cost-based plan cache yet). Commutative same-key merge is deliberately narrow: Snapshot only, inline index rowid lists (no removals/overlap/overflow) and additive integer single-assignment PK-equality UPDATEs with no FK constraints, an unindexed target column, no RETURNING, and only simple CHECK bounds; structural leaf/root splits, catalog/freelist/DDL writes, DELETE, non-additive assignments, complex CHECKs and Serializable transactions still conflict and retry. Read-path work adds correlated outer-column index planning, ordered PK-join LIMIT early stop, single-INT hash GROUP BY/simple-column aggregate fast paths with raw leaf-page streaming, simple single-table SELECT fast path, B-tree leaf point/scan/insert fast paths, unchanged-index UPDATE skipping, selected-column row decoding, and Python driver schema-version metadata caching + packed row fetch. On the read-heavy mixed workload Pass 7 phase 2 holds **1.15× SQLite3 WAL on 60 s tmpfs** (2,604 vs 2,266 req/s), with max latency **29.4 vs 66.3 ms** (previously 127 ms vs 64 ms) and the 60 s main file **38 MB** (was 518 MB before phase 1) via allocator batch reuse, global lane quota accounting, deferred lock-free lane GC and framed RLE page compression for lane/WAL-direct payloads (10 s lane bytes ~4× smaller, run dir ~1.8× smaller).
- **Scope:** single-server embedded database. See [DESIGN.md](docs/DESIGN.md) for architecture, file formats, protocol and detailed limitations; [BENCHMARKS.md](docs/BENCHMARKS.md) for full results and caveats.

</details>

---

## 🧑‍💻 API at a glance

**Blood**

```blood
let db = sqlpp.Db.open_shared("app.db")?
let _ = db.exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")?
let _ = db.exec("INSERT INTO users VALUES (1, 'Alice')")?
let prepared = sqlpp.prepare_sql("SELECT name FROM users WHERE id = ?")?
let _ = db.exec_prepared(prepared, [sqlpp.Value.Int(1)])?
sqlpp.Db.close(move db)
```

**Python DB-API 2.0**

```python
import sqlpp
conn = sqlpp.connect("/tmp/app.db", shared=True)
conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
conn.execute("INSERT INTO users VALUES (?, ?)", (1, "alice"))
print(conn.execute("SELECT name FROM users WHERE id = ?", (1,)).fetchone())
conn.close()
```

**Node**

```js
const sqlpp = require("./node/sqlpp.js");
const db = sqlpp.connect("/tmp/app.db", { shared: true });
db.exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)");
db.run("INSERT INTO users VALUES (?, ?)", [1, "alice"]);
console.log(db.all("SELECT id, name FROM users WHERE id = ?", [1]));
db.close();
```

**Go**

```go
db, _ := sqlpp.Open("/tmp/app.db")
defer db.Close()
db.Exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
db.Run("INSERT INTO users VALUES (?, ?)", 1, "alice")
rows, _ := db.Query("SELECT id, name FROM users WHERE id = ?", 1)
for rows.Next() {
    var id int64
    var name any
    rows.Scan(&id, &name)
    fmt.Println(id, name)
}
```

**C ABI** (see `include/sqlpp.h`)

```c
uint64_t conn = 0;
sqlpp_open((const uint8_t *)path, strlen(path), SQLPP_OPEN_SHARED, &conn);
sqlpp_exec(conn, (const uint8_t *)sql, strlen(sql));
uint64_t stmt = 0;
sqlpp_prepare(conn, (const uint8_t *)"SELECT name FROM users WHERE id = ?", 34, &stmt);
sqlpp_bind_i64(stmt, 1, 1);
while (sqlpp_step(stmt) == SQLPP_ROW) { /* sqlpp_column_text(...) */ }
sqlpp_stmt_close(stmt);
sqlpp_close(conn);
```

---

## 🗂 Project layout

| Path | What it contains |
|---|---|
| `engine/` | page store, versions/snapshots, optimistic commit, checkpoint/GC, locks, lane staging, WAL v2 codec, row/catalog/overflow codecs, B+tree; `engine/native/shm_lock.c` portable Linux/Windows shim |
| `sql/` | SQL lexer/parser/prepared AST, execution, transactions, drivers-facing `Db`, temporal/JSON/decimal helpers |
| `api/` | one-shot `sqlpp_query` + stateful C ABI |
| `cli/` | CLI/REPL and benchmark harnesses |
| `python/`, `node/`, `go/sqlpp/` | Python DB-API, Node N-API/addon JS wrapper, Go cgo package |
| `include/sqlpp.h` | generated stable C ABI header |
| `examples/` | C ABI examples (`examples/c/`), SQL demos (`examples/sql/`), web samples (`examples/web/`), Go stress bench (`examples/go_stress_bench/`) |
| `benchmarks/` | performance/invariant harnesses (`perf_gate.py`, `real_workload_bench.py`, comparisons, `mw_probe.py`, `ckpt_probe.py`, `soak_test.py`) |
| `tools/` | differential SQL harness (`differential_test.py`) and release packaging/wheel builders (`package_release.py`, `build_wheel.py`) |
| `docs/` | `DESIGN.md`, `BENCHMARKS.md`, `SQL_CONFORMANCE.md`, `RELEASING.md`, release roadmap/plan docs |
| `site/` | Astro landing page and benchmark explorer (deployed to GitHub Pages, built by `.github/workflows/deploy-pages.yml`) |
| `engine/*_tests.blood`, `sql/*_tests.blood`, `api/*_tests.blood`, `cli/*_tests.blood` | 175 Blood tests (engine/SQL/B-tree/storage/cache/shared/crash/fault/model/CLI/C API/prepared runtime) |
| `.github/` | CI workflows (`ci.yml`, `windows.yml`, `release.yml`), issue templates, pull request template, Pages deploy |
| `LICENSE`, `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md` | License, release history, contribution workflow, vulnerability disclosure, community standards |

### CLI commands

| Command | Effect |
|---|---|
| `.tables` | sorted table names |
| `.schema [TABLE]` | `CREATE TABLE`/explicit index SQL |
| `.dump [FILE]` | SQL dump (or to file) |
| `.backup FILE` | consistent snapshot binary backup + checksum sidecar (other connections may be active) |
| `.restore FILE` | restore SQL dump or binary backup |
| `.checkpoint` | run online/checkpoint |
| `--bench`, `--bench-writers`, `--bench-scaling`, `--bench-app`, `--bench-profile`, `--bench-heavy` | built-in benchmarks |

---

## 📚 Documentation

- [DESIGN.md](docs/DESIGN.md) — on-disk formats, protocol, concurrency/checkpoint design, limitations.
- [BENCHMARKS.md](docs/BENCHMARKS.md) — full benchmark methodology, raw results, SQLite3 comparisons, real-disk caveats.
- [SQL_CONFORMANCE.md](docs/SQL_CONFORMANCE.md) — SQL feature matrix, intentional semantic differences and known unsupported constructs.
- [examples/README.md](examples/README.md) — walkthroughs and latest benchmark/load-test tables.
- [examples/web/README.md](examples/web/README.md) — FastAPI/Express samples, SQLite equivalents, k6 load tests.
- [python/README.md](python/README.md) · [node/README.md](node/README.md) · [go/README.md](go/README.md) — driver docs.
- [CHANGELOG.md](CHANGELOG.md) — release history and notable changes.
- [CONTRIBUTING.md](CONTRIBUTING.md) — branch/PR workflow, development setup, testing, and commit rules.
- [RELEASING.md](docs/RELEASING.md) — versioning policy and release checklist.
- [SECURITY.md](SECURITY.md) — private vulnerability reporting and disclosure policy.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — community standards.

## 🙏 Why Blood?

- Ownership/linear descriptors keep page buffers and file handles leak-free without GC.
- Deterministic `std.sys.MemFs`/`std.sim.SimFs` + `pkg/verify` make crash/lock/checkpoint protocols model-checkable.
- Blood already carries `pkg/bsqlite` (a pure-Blood SQLite 3 engine); Sqlite++ keeps its own lighter storage/SQL subset to focus on the multi-writer design first.

---

## 🤝 Contributing

Contributions are welcome! All changes go through a branch and a pull request
against `main` — please do not push directly to `main`. See
[CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing
requirements, commit/DCO rules, and the review workflow. By participating, you
agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## 🔐 Security

Please do not report security vulnerabilities in public issues or pull
requests. Email **hasanmo3080vr@gmail.com** privately following
[SECURITY.md](SECURITY.md).

## 📄 License

Licensed under the [Apache License, Version 2.0](LICENSE). Copyright © 2026
HMH-3080 and contributors.
