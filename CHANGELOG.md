# Changelog

All notable changes to Sqlite++ are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While pre-1.0, APIs, SQL behavior, and on-disk formats may change between minor
releases.

## [Unreleased]

### Added

- Pass 25 (Blood 0.0.29/0.0.30 feature adoption audit): migrated `package.blood`
  to the modern `Ffi.links` form via the official `ffi-links` rewrite pass
  (unconditional C source/flags + per-target linux/windows entries); sealed
  the `Engine` struct with `@sealed` (`@sealed` on the `ShmLockSys` extern
  service was tried and rejected by the compiler, recorded in BENCHMARKS.md);
  enabled lexicon lint (`blood-lint.json`) and fixed its code findings
  (`SubEval.None` -> `SubEval.Absent`, `DEFAULT_LANE_QUOTA` now `priv`), with
  `bool_param_flag`/`too_many_params`/`forwarding_twin` advice allow-listed as
  documented structural exceptions. Full adopted/rejected/not-applicable audit
  in `docs/BENCHMARKS.md` Pass 25. No engine, SQL, or format changes.
- Pass 24 (Blood 0.0.30 toolchain upgrade): pinned Blood **0.0.30** in
  `package.blood`/`package.lock` (`verify` tag `v0.0.30`, commit `c28f0905`)
  and in Linux/Windows/release CI, CONTRIBUTING, the bug template and the site
  quickstart. Blood 0.0.29 requires `std.os.Libc` in `needs` for
  `std.os.from_raw`; raw-descriptor helpers and their call chains now declare
  it, and roots (`main`, C ABI exports, tests) provide it explicitly — no
  engine, SQL-dialect or on-disk format changes. Generated `include/sqlpp.h`
  is byte-identical. Verified locally: `blood check`, lint 0, 175/175 tests.
- Pass 23 (site release page): added `/releases/` using the same ink/red
  editorial language as the landing page — giant `v0.1.0` lockup, Linux/Windows
  core archive and Python wheel download cards, `SHA256SUMS` verification,
  tabbed Linux/Windows/Python/C-ABI install snippets with copy support, release
  highlights, verification ledger, and honest scope notes. Linked from the
  landing page navigation/footer and documented in `site/README.md`.

## [0.1.0] - 2026-12-31

### Added

- Pass 22 (release packaging + distribution workflow): added
  `.github/workflows/release.yml` to build release-mode Linux x86_64 and
  Windows x64 CLI/shared-library archives plus Python wheels, smoke-test each
  artifact, generate `SHA256SUMS`, and publish a GitHub Release on `v*` tags
  (`-rc.N` tags marked pre-release). Added `tools/package_release.py`
  (self-contained archives with CLI, library/import lib, header, C examples and
  docs), `tools/build_wheel.py` (platform-specific `py3-none` wheels bundling
  the native library), Windows library discovery in the Python driver, and
  rewrote `docs/RELEASING.md` for the current CAT9/Windows release process.
  Documented artifact scope/limits (unsigned checksums, generic Linux wheel tag,
  Node/Go source-first, no static archives yet) and added `/dist/` + `/build/`
  to `.gitignore`. See `docs/RELEASING.md`.
- Release candidate wheel versioning fix: `tools/build_wheel.py` normalizes
  pre-release versions to PEP 440 for wheel metadata/filenames (`0.1.0-rc.1` →
  `0.1.0rc1`) and the release workflow finds the platform wheel by pattern so
  `-rc.N` tag builds smoke-test and publish correctly.
- Release publish fix: the `publish` job checks out the repository and passes
  `--repo "$GITHUB_REPOSITORY"` to `gh release create`, fixing
  `--generate-notes` failing outside a Git checkout.
- Pass 21 (site + benchmark refresh): redesigned `site/` with a black/red
  editorial lander inspired by blood-lang.org (giant Anton lockup, ink grain,
  stamp highlights, rail sections, mono ledger benchmark panels); centralized
  benchmark metadata in `site/src/data/benchmarks.ts` with explicit
  `vs SQLite3` vs `same-engine` groups, dates/sample caveats and the honest
  mixed-tmpfs weak spot; repositioned strongest numbers (Go stress 5.86×,
  FastAPI 8.07×, Python 4.52×, 147.6k tx/s multi-writer), added Windows
  event-wait panel, added a strict-type comparison table against SQLite3
  (`site/src/data/types.ts` + `TypeCompare.astro`: BOOLEAN, UUID,
  DATE/TIME/TIMESTAMP, JSON, DECIMAL with honest scope caveats), **promoted the
  direct multi-writer write comparison vs SQLite3 WAL** (`compare_sqlite3.py`
  16×2000 disjoint/ranges/hot, 4.2–5.0× NVMe single sample with tmpfs caveat)
  to a wide featured headline card and the default benchmark panel, refreshed
  platform/SQL/limits copy and executable Linux/Windows/Python/Node/Go
  quickstarts. See BENCHMARKS.md Pass 21.
- Pass 20 (Windows Node + Go driver parity): added `node/binding.gyp` and
  `node/build.ps1` plus Release-path loading in `node/sqlpp.js`, so the Windows
  CI builds and tests the N-API addon (10/10 tests) with node-gyp; Go cgo on
  Windows uses MinGW-w64 `gcc` and `-l:libsqlpp.lib` in the workflow (11/11
  tests). Updated Node/Go READMEs, Windows CI and docs; Windows now matches
  Linux's 24 Python + 10 Node + 11 Go driver coverage. See BENCHMARKS.md Pass 20.
- Pass 19 (stability/conformance hardening): fixed `ORDER BY` integer column
  ordinals for non-aggregate and grouped aggregate SELECTs (including range
  validation); expanded `tools/differential_test.py` to **126 statements** and
  made mismatch reporting continue across failures; CI runs 8 seeds
  (1/7/42/99/2/3/5/8); added deterministic ORDER BY ordinal regression test
  (**175 Blood tests**) and `docs/SQL_CONFORMANCE.md` feature matrix/limits.
  See BENCHMARKS.md Pass 19.
- Pass 17 (Windows event-driven shm lock/sync waits): Windows shared engines now
  create canonical-path-hashed named auto-reset events (`Local\SqlppL_*` /
  `Local\SqlppS_*`) and use `WaitForSingleObject`/`SetEvent` for commit-lock
  handoff and group-sync wakeups, falling back to timed polling only when event
  registration is unavailable. Cross-process queue probe on Windows CI:
  **305 → 633 tx/s (2.08×)** single sample; Linux futex paths unchanged.
  See BENCHMARKS.md Pass 17.
- Pass 16 (Blood 0.0.28 + Windows x64 platform support): upgraded the pinned
  Blood toolchain and lock to 0.0.28; added path-based shared-memory mapping
  (`sqlpp_shm_map_path`; Win32 `CreateFileMappingW`/`MapViewOfFile` on Windows),
  Win32 PID-liveness (`OpenProcess`), `BCryptGenRandom`, QueryPerformanceCounter
  timers, initial Sleep-based lock/sync waits (superseded by Pass 17 events) and `Ffi.windows` `bcrypt` link config. C ABI
  examples now use portable paths; `mw_probe.py` passes the DB path explicitly
  to spawned Windows workers. New `.github/workflows/windows.yml` runs 174 Blood
  tests, CLI build, differential SQL smoke, 24 Python driver tests, both C ABI
  examples and cross-process `mw_probe queue` on Windows x64. Node/Go Windows
  driver parity was completed in Pass 20. See BENCHMARKS.md Pass 16.
- Pass 15 (stability correctness hardening: deferred-free page conflicts): shared
  commits now abort with conflict when any `tx.free_pending` page changed after
  the snapshot, preventing deferred FREE stamps + stale sibling merges from
  overwriting newer committed rows (rare 16-writer insert+delete queue lost-row /
  `DELETE rowcount=0` flake). Added deterministic shared SQL regression test
  (suite **174 Blood tests**); 16-process queue probe 150/150 runs clean (720k
  transactions), Go stress 60 s + five 10 s runs 0 failures with exact
  invariants, `mw_probe` all workloads PASS (`queue` conflicts/tx 0.06 -> 0.05).
  Go stress harness now uses `sqlpp.IsRetryable` for writes and retries
  transient retryable reads. See BENCHMARKS.md Pass 15.
- Pass 14 (experimental trade-off: la_full table-leaf split merge): overflowing
  merged table leaves split into balanced left/right pages using a spare page id
  from the transaction allocator batch and update the latest parent via
  `merge_extra_pages` (index leaves/root/full parent/quota fallback conflict).
  Go stress retries **4,680 → 1,726 (−63%)**, p99 **−7%**, but throughput
  **−7%** and p50 +8% because split work runs inside the commit lock; documented
  as a trade-off, not a throughput win. 173 Blood tests. See BENCHMARKS.md.
- Pass 13 (right-sibling redirect for split-out-of-range additions): merge
  partitions entries by latest parent bounds and merges dirty additions that
  exceed the left leaf's upper separator into the latest immediate right sibling
  leaf when bounds, duplicate-key and page-size checks pass; parent pages stay
  untouched and split layout/allocation are unchanged. `merge_extra_pages`
  extends `publish_lane_tx` page/CRC accounting only for redirected merges,
  preserving `trim_pages` for VACUUM. Go stress (median-of-3) throughput
  **+3.4%**, retries **−9.7%**, p95 **−19%**, p99 **−5%**, 0 failures. 172
  Blood tests (1 new + updated split test). See BENCHMARKS.md Pass 13.
- Pass 12 (split-aware leaf merge within latest parent bounds):
  `insert_rec` records immediate parent page ids in `WriteTx.leaf_parents`
  (savepoint-restored); three-way leaf merge now drops latest-moved base keys
  when the dirty side left them unchanged, the leaf is non-root, and every
  merged key fits the latest parent separator range (read only when the parent
  changed after snapshot). Additions belonging to the new right sibling,
  root-leaf splits, `la_full` overflow, latest-side deletes and delete/update
  races still conflict; page layout/allocation unchanged. `mw_probe queue`
  conflicts **148 → 125 (−16%)**; indexed conflicts −4% (throughput +33% host
  variance); Go stress parity with 0 failures in all three runs. 171 Blood
  tests (2 new). See BENCHMARKS.md Pass 12.
- Pass 11 (dirty-side delete-aware leaf merge): `btree_delete` records
  `LeafDelete { page, key }` intents in `WriteTx` (savepoint-restored), and the
  three-way leaf merge now applies a dirty-side deletion when latest still has
  that base key unchanged, combining it with disjoint latest updates/insertions
  on the same leaf. Delete/update races, latest-side deletes, split-moved keys
  and missing intents still conflict; split layout is unchanged. `mw_probe queue`
  conflicts/tx **0.22 → 0.06 (−72%)** with **+16–50%** throughput;
  `--bench-mw2 16 300` queue conflicts **362 → 312 (−14%)**, throughput
  **28.0k → 29.8k tx/s (+6%)**. 169 Blood tests (2 new). See BENCHMARKS.md Pass 11.
- Pass 10 (freelist-only page-0 merge relaxation): Snapshot leaf merge no longer
  conflicts solely because the competing commit rewrote catalog page 0 when the
  only page-0 change is the free-list head (bytes 8..16;
  `page0_free_head_only_change`). Structural page-0 changes (DDL/VACUUM/catalog
  rewrites) still conflict; `exec_vacuum` bumps a trailing page-0 marker (only
  when the logical catalog leaves padding, via new `catalog_logical_len`) so a
  byte-identical rebuilt catalog is never mistaken for freelist bookkeeping.
  `mw_probe` ins_indexed conflicts/tx **0.32 → 0.18 (−44%)**; hot Python mixed
  retries **−42%** with +5–6% req/s; Go stress / bench-mw2 parity within noise.
  Right-edge split-shape and split-coalescing prototypes were evaluated and
  reverted (intermittent queue row loss under concurrency). 167 Blood tests.
- Pass 9 (hot-key commutative leaf merges / retry tail): Snapshot leaf merge now
  combines pure-additions secondary-index rowid lists on the same key (inline
  sorted `u64` lists, disjoint new rowids; removals/overlap/overflow conflict)
  and single-row PK-equality additive integer `UPDATE` deltas
  (`SET c = c ± ?`) validated against exact base→dirty row bytes and extracted
  simple `CHECK` bounds (target column non-indexed, no FKs, no `RETURNING`;
  complex/subquery checks disable; bounds intersect across multiple updates;
  savepoint rollback restores intents). Serializable transactions remain strict
  page-level. Hot-row delta benchmark (`--bench-writers` new `delta` phase plus
  p50/p99 latency fields): conflicts **71,241 → 0**, attempts **103,241 →
  32,000**, p99 **15.7 → 8.3 ms**; hot-account transfer soak (8 workers × 3 s,
  2 accounts) **20,936 → 101,533 commits** (**4.85×**) with **17,122 → 0
  conflicts** and exact sum; 166 Blood tests (6 new). See BENCHMARKS.md Pass 9.
- 60-second NVMe app panel refresh (2026-12-30, post-Pass-7/8, seed 42):
  Python mixed OLTP **1,552 vs 343 req/s = 4.52×** (previous 1,074/276 =
  3.89×; p95 16.72 vs 95.46 ms, 0 failures); Go direct stress **1,706 vs
  291 req/s = 5.86×** (previous 857/322 = 2.67×; p95 2.40 vs 27.88 s, max
  5.18 vs 67.97 s); FastAPI strong stress **145,045 vs 21,545 requests =
  2,351 vs 291 req/s = 8.07×** (previous 1,580/280 = 5.64×; avg/p95/max
  1.24/2.26/4.74 s vs 9.32/24.18/48.37 s; 0 failed, balance/checkpoint/
  backup PASS). README/examples/web/go-stress/site benchmark tabs updated.
- Pass 8 phase 2 (resource limits / backpressure / snapshot capacity):
  expanded lock-free snapshot registry capacity to **16,384** slots in shm
  (fallback file registry expanded to 1,024 slots; shm magic/layout bumped and
  file size 1,260,000 bytes) and added typed **`Error.Quota`** /
  **`Error.TooManySnapshots`** mapped to C ABI **`SQLPP_QUOTA` (-26)** and
  **`SQLPP_TOO_MANY_SNAPSHOTS` (-27)** (updated header; Python/Node/Go error
  classification; TooManySnapshots retryable). Added configurable per-transaction
  dirty-page quota and logical database page-count quota via
  `Engine/Db.set_tx_quota_pages` / `set_page_quota_pages` (0 disables; C ABI
  `sqlpp_set_tx_quota` / `sqlpp_set_page_quota`; Python/Node/Go wrappers);
  rejected commits release their snapshot/free claims and leave the connection
 /database intact. `.stats` prints quota fields and `snapshot_capacity`. 160
  Blood + 24 Python tests (quota rollback + full snapshot registry →
  TooManySnapshots).
- Pass 8 phase 1 (online consistent binary backup): `Db.backup_to` /
  C ABI `sqlpp_backup` / Python/Node/Go `backup()` now pin a read snapshot and
  stream the latest committed pages plus a matching `<dest>-sum` checksum
  sidecar to temporary files, then atomically rename into place. Other
  connections may keep reading/writing and hold active transactions; backup no
  longer checkpoints or requires an idle horizon. Rejects destinations that
  collide with source/sidecar files; cleanup preserves existing destination on
  failure. 158 Blood tests (new online backup test across lane + WAL-direct
  staging), plus a multi-process live-traffic backup stress check.
- Pass 7 phase 2 (framed page compression for lane + WAL-direct payloads):
  PackBits-style RLE page codec (`sqlpp_page_encode`/`sqlpp_page_decode`) with
  8-byte frame header and raw fallback; `LANE_VERSION` 3 stores compressed/raw
  frames in lane files (offsets/records unchanged; logical lane quota/API bytes
  preserved separately from physical cursor; checkpoint compaction re-encodes
  retained versions); `WAL_FORMAT_VERSION` 2 stores framed `KIND_PAGE` payloads
  for shared WAL-direct and non-shared `publish_tx` while legacy format 0/1 raw
  WALs still replay. 10 s tmpfs lane bytes **49→12.8 MB**, run dir **69–77→41–42
  MB**, ~3% short-run CPU trade-off; paired 60 s mixed **2,604 vs 2,266 req/s =
  1.15× SQLite3 WAL**, max latency **29.4 vs 66.3 ms**; 157 Blood tests.
- Pass 7 phase 1 (checkpoint latency, allocator space amplification, lane GC):
  connection-local reuse of unused shared page-id batch ids across transactions;
  global lane-byte footprint in shm v7 (layout size unchanged, reusing unused
  FIFO fields) so auto-checkpoint quota applies across all writers; deferred
  lock-free lane GC outside the main lock with CAS completion; full checkpoint
  rotates to a fresh own lane instead of truncating all lanes under the lock;
  page-sorted checkpoint materialization without redundant buffer clones/CRC.
  Paired 60 s mixed tmpfs: max latency **131 → 31 ms**, main file **518 → 38 MB**
  (60 s, ~1.6 MB SQLite-equivalent dataset), 10 s main file **277 → 27 MB**;
  60 s throughput **2,609 vs 2,532 req/s**, paired vs SQLite3 **2,473 vs
  2,187 (1.13×)** with max 39.6 ms vs 49.0 ms; 155 Blood tests green.
- Pass 6 read-path and core caches (P1 gap closure): connection-local bounded
  parsed-statement ring cache for `Db.exec`/`Db.exec_script` (immutable
  `Prepared` ASTs, xxh64+SQL lookup, parse failures not cached), persistent
  version-validated catalog cache reused across explicit `SqlTx` and SQL
  session transactions (no per-transaction catalog decode/CHECK re-parse;
  dirty-page guards keep rollback/DDL snapshot-safe), and a streaming
  single-table GROUP BY aggregate fast path (hash per-group accumulators,
  raw B-tree leaf-page scanning, reusable selected-column row decoder,
  overflow fallback, output-column ORDER BY aliases + LIMIT/OFFSET).
  Mixed tmpfs 60 s: **2,491 vs 2,172 req/s = 1.15×** vs SQLite3 WAL (was
  0.66×); paired 10 s baseline-vs-Pass6 ~1.8× faster engine throughput.
  153 Blood + 44 driver tests green.
- GitHub Actions CI (`.github/workflows/ci.yml`) running `blood check`,
  `blood lint`, `blood test`, CLI and C ABI builds, generated-header
  verification, C ABI examples, differential SQL tests against SQLite3 across
  four seeds, Python/Node/Go driver test suites, and the Astro site build.
- Open-source project documentation and governance: Apache-2.0 `LICENSE`,
  `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md` (private vulnerability
  reporting to hasanmo3080vr@gmail.com), `RELEASING.md`, and GitHub issue/PR
  templates.
- Performance gate (`benchmarks/perf_gate.py`) and `Performance gate` CI job:
  stdlib-only catastrophic-regression and invariant guard around the fixed,
  steady-state 20,000-request benchmark with a conservative `--min-rate 600`
  floor (~31% of observed `ubuntu-latest` CI rate, no tight latency SLO).
- Machine-readable `--json-out` summary and read/write latency split in
  `benchmarks/real_workload_bench.py`.
- `main` branch protection: direct pushes and force pushes blocked for everyone
  including admins, PR required with resolved conversations, and all four CI
  checks required (`strict` up-to-date checks, 0 approvals for solo maintainer).
- Multi-writer workload benchmark `sqlpp --bench-mw2 [WORKERS] [TXNS]` (default
  16 × 300, 8 rows per transaction): explicit-id inserts, automatic-rowid
  inserts, automatic-rowid inserts with a secondary index, a steady-state
  insert+delete queue, and a mixed run of writers plus point-select readers
  (with a writers-only variant for comparison).
- `benchmarks/mw_probe.py` (conflicts per transaction for the same workloads plus
  `AUTOINCREMENT`, row-count verification, optional `--max-conflicts` gate) and
  `benchmarks/ckpt_probe.py` (checkpoint time versus database size).
- `--busy-timeout MS` option for `benchmarks/compare_sqlite3.py` and
  `benchmarks/compare_heavy.py`; the default `0` keeps the behavior behind the
  recorded results.
- `--bench-profile` commit breakdown reports `crc`, `wal_write` and `idx_write`
  time spent inside the publish lock (WAL batch checksum/assembly, WAL append,
  WAL-index append).
- Strict types phase 1 (F2 steps 1-4): `BOOLEAN` columns (strict 0/1
  storage with `TRUE`/`FALSE` literals and rejection of other values),
  `UUID` columns (canonical hyphenated text parsed to 16-byte BLOB storage,
  canonical text projection, text-literal equality, invalid input
  rejected), `uuidv4()`/`uuidv7()` SQL functions (v7 monotonic within the
  process and clamped against clock rollback), and restricted dynamic
  column defaults `DEFAULT (uuidv4())`, `DEFAULT (uuidv7())`, and
  `DEFAULT CURRENT_TIMESTAMP` evaluated per inserted row and persisted in
  the catalog.
- Shared freelist published in shm (Pass 4 C2b): a 65536-entry free-page
  stack and 4096-entry returned-claims stack in the append-only shm v3
  layout (593920 bytes); shared allocations pop unique pages under the
  main lock, freed pages are stamped/linked and the page-0 freelist head is
  merged into the WAL commit under the commit lock, claims return on
  rollback/conflict, VACUUM clears the stacks, and open rebuilds them from
  the committed page-0 chain when no snapshot is active. Leaf merge now
  refuses pages that had a committed FREE version. Queue conflicts at 16
  writers drop ~0.9 → ~0.12/tx with throughput ~6.5–7k → ~10–11k tx/s
  (`--bench-mw2 queue` ~13.3k → ~21k tx/s).
- SQL completion (Pass 4 F): `RETURNING` on INSERT/UPDATE/DELETE/UPSERT,
  `INSERT OR IGNORE`/`INSERT OR REPLACE`, `INSERT ... SELECT`, immediate
  foreign-key `ON DELETE CASCADE`/`SET NULL`/`RESTRICT` actions (persisted in
  catalog `CAT9` and rendered in schema/dump), aggregate arguments as scalar
  expressions (`SUM(x + 1)`, `COUNT(CASE ...)`), `SAVEPOINT`/`RELEASE`/
  `ROLLBACK TO` with transaction-state snapshots and shared freelist claim
  return, and `ALTER TABLE DROP COLUMN` for unreferenced columns. Differential
  SQL test extended to 85 statements x 4 seeds.
- Checkpoint D phase (D1-D3): incremental `<path>-sum` sidecar updates
  from rewritten pages with a CRC-32 table checksum (full rebuild fallback
  on missing/stale sidecars); global WAL footprint auto-checkpoint quota
  checked after commits with non-blocking `<path>-sum` flock election (no
  checkpoint inside `begin_write`); split shared checkpoints materializing
  horizon H0 pages outside the main lock and writing only the `(H0, H]`
  delta + fsync + WAL reset under the lock; `.stats` exposes `ckpt_lock_ns`.
  `ckpt_probe` at 82.5 MB improves ≈49.6 → 26.1 ms and becomes flat in
  database size; measured main-lock time 2.24 ms at 103 MB.
- Strict types phase 2 (F2 steps 5-12): `DATE`/`TIME`/`TIMESTAMP` strict
  fixed-width UTC text types with calendar validation and offset-to-UTC
  normalization; `date/time/datetime/julianday/unixepoch/strftime` SQL
  functions with SQLite-reference fixtures and basic modifiers; `JSON`
  column type with strict RFC 8259 validation plus
  `json_valid/json_extract/json_type/json_array_length` and JSONPath subset;
  exact `DECIMAL(p,s)` scaled-integer storage (scale packed in catalog
  flags, precision byte) with strict exact input, overflow/scale errors,
  decimal text projection, comparisons, ordered indexes and exact
  SUM/MIN/MAX; driver adapters for Python `uuid.UUID`/`Decimal`/
  `datetime`, Node `Date`, and Go `time.Time` bind/scan.
- Rowid API (Pass 4 E2): per-connection `Db.last_insert_rowid()`, C ABI
  `sqlpp_last_insert_rowid`, SQL scalar function `last_insert_rowid()`, and
  the hidden virtual `rowid` column (with `oid`/`_rowid_` aliases and
  qualified `table.rowid`) for single base-table queries in SELECT/WHERE/
  ORDER BY and UPDATE/DELETE WHERE. Drivers expose `cursor.lastrowid`
  (Python), `db.lastInsertRowid()` (Node), and `Conn.LastInsertRowid()` (Go).
- `BENCHMARKS.md`: same-host baseline matrix for the multi-writer work
  ("Pass 4 baseline", 2026-12-25).

- C ABI `sqlpp_schema_version` (schema-change token for driver metadata
  caches) and `sqlpp_fetch_row_pack` (packed row fetch + cursor advance used by
  the Python driver; additive exports in `include/sqlpp.h`).

### Changed

- Blood toolchain upgraded **0.0.26 → 0.0.28**: `package.blood` pins `0.0.28`,
  `package.lock` pins `refs/tags/v0.0.28` (commit `c3b7430d`, `pkg/verify`
  blake3 `11a28cbf…`), and CI `BLOOD_VERSION`, `CONTRIBUTING.md`, the bug
  template and the site quickstart follow. The 0.0.27/0.0.28 releases add
  experimental Windows x86_64 toolchain archives, per-OS FFI link configuration
  (`Ffi.{linux,windows}`) and pinned prebuilt native archives (`Ffi.archives`)
  for the Windows/Linux portability plan. No source migration was needed;
  `blood check`, lint, 174 tests and cdylib build were clean in a temporary
  worktree.
- Blood toolchain upgraded **0.0.20 → 0.0.26**: `package.blood` pins `0.0.26`,
  `package.lock` pins `refs/tags/v0.0.26` (commit `5e39bf1d`, `pkg/verify`
  blake3 `d25cf4bb…`), and CI `BLOOD_VERSION`, `CONTRIBUTING.md`, the bug
  template and the site quickstart follow. No source migration was needed
  (`blood rewrite --to 0.0.26` reported zero changes).
- 60-second app panel refresh (2026-12-28): Python mixed OLTP NVMe **1,074 vs
  276 req/s (3.89×)**, Go direct stress **857 vs 322 req/s (2.67×, 4.42× lower
  p95)**, FastAPI strong stress **1,580 vs 280 req/s (5.64×, paired Phase 1
  library control 1,502 req/s confirming host drift)**, and tmpfs mixed
  **1,461 vs 2,202 req/s (0.66×)**. NVMe G2 verification showed no regression
  outside the ±15% NVMe spread; publish critical section 119→77 µs (fsync
  dominates). See `BENCHMARKS.md` Pass 5 follow-up.
- Fixed WAL-direct auto-checkpoint footprint: `maybe_auto_checkpoint` measures
  the global WAL footprint for WAL-direct and uses lane footprint only for lane
  staging (the earlier max(wal, lane_cursor) kept re-triggering checkpoints on
  long WAL-direct runs after per-engine lane_cursor was not reset). Deferred
  WAL-index sidecar writes now apply only to lane staging; WAL-direct keeps the
  index append under the lock. Published-frontier seqlock read moved to a single
  C call (`sqlpp_shm_pub_read`).
- Commit hull shortening + adaptive staging (Pass 5 phase 2): shm v5 commit
  ring (256 entries, zero-syscall refresh for recent commits) + v6 seqlock
  around the published `(last_txid, wal_end)` frontier; prebuilt WAL-direct
  page records/CRCs outside the publish lock; WAL-index sidecar entries written
  after unlock (best-effort cache, WAL-scan fallback); snapshot release and
  lane GC outside the lock; lock spin tuned 8192→2048 pauses. Shared engines on
  memory-backed filesystems (tmpfs/ramfs) now default to compact lane staging
  (WAL-direct stays default on durable filesystems; `Engine.set_wal_direct` /
  `SQLPP_WAL_DIRECT` override). Median-of-3 tmpfs `--bench-scaling 2000` at 16
  workers **70,411→147,575 tx/s (73%→166% of 1 worker)**; `--bench-profile 16`
  **73,036→141,226 tx/s** with critical refresh+publish **12→4 µs**;
  `--bench-writers 16 2000` disjoint/ranges/hot **49.3k/56.6k/17.7k →
  145.9k/138.0k/21.5k**; `--bench-mw2` mixed **21.4k→44.7k tx/s** and
  **253k→544k sel/s**. A cross-process publish batch queue was prototyped,
  measured slower (49–69k tx/s) and reverted; existing leader/follower WAL
  group commit batching remains. Tests: 151 Blood (+0; adaptive staging tests
  updated for explicit WAL-direct).
- Lock-free shared snapshot registry and read/begin fast path (Pass 5 phase 1):
  shm v4 appends per-slot CAS control words (state/owner/pid/generation) and a
  checkpoint transition marker (`602112`-byte shm file, old offsets unchanged);
  snapshot claim/release/min-active/any-active no longer require the main lock,
  dead-owner slots are reclaimed per slot, and `sqlpp_shm_snap_claim_safe`
  re-validates checkpoint/epoch after claiming (releasing and retrying on a
  race). `shared_checkpoint_split` marks phase 3 with `ckpt_begin`/`ckpt_end`.
  `Engine.begin_read`/`begin_write` take a lock-free pin when the engine is
  already at the published `(last_txid, wal_end, epoch)` frontier; `end_read`
  and shared rollback release lock-free. Median-of-3 tmpfs `--bench-scaling
  2000` at 16 workers improved **50,910→71,786 tx/s (+41%, 55%→74% of 1
  worker)**; `--bench-profile 16` **49,580→72,427 tx/s** with `begin_tx` avg
  **95→1–4 µs**; `--bench-mw2` mixed readers **39,574→270,547 sel/s (6.8×)**.
  The commit publish lock remains (~140 µs wait at 16 workers, Phase 2 next).
  Tests: 151 Blood (+2 lock-free registry and checkpoint-race stress tests).
- Read-heavy path optimization pass: correlated outer-column predicates now
  feed the base-table index planner; single INNER/LEFT PK joins with an ordered
  base index and LIMIT stop early; single-integer GROUP BY uses a hash map and
  simple-column aggregates accumulate directly; simple single-table SELECTs
  bypass general scope/projection setup; B-tree point lookups, leaf collection
  and inline leaf inserts use direct page-byte fast paths; UPDATE skips
  unchanged index/unique maintenance; Python caches column metadata by schema
  version and reads rows via `sqlpp_fetch_row_pack` with lazy `lastrowid`.
  Same-host paired 4×5,000-request median of 3 improved **2,965→5,988 req/s
  (~2.02×)**; ratio vs SQLite3 **0.24×→0.49×**, read p50 **0.65→0.14 ms**,
  read p95 **8.48→5.15 ms**, write p50 **0.31→0.19 ms**. A follow-up 60-second
  refresh enlarged default datasets (Python/Go **5,000 accounts / 1,000
  products / 5,000 seed orders**; FastAPI **10,000 accounts**) and tuned workers
  (Python NVMe 12, tmpfs 4; Go writers 16 and FastAPI 16 confirmed by probes),
  cutting conflicts (mixed 2,371→17, Python NVMe 5,112→55, Go retries
  4,932→2,061). Final exact 60-second panels (`BENCHMARKS.md`): Go **975 vs
  325 req/s (3.00×)**, Python NVMe **1,104 vs 306 (3.61×)**, FastAPI **2,012
  vs 285 (7.06×)**, tmpfs mixed **1,414 vs 2,260 (0.63×, growing table)**.

### Fixed

- Shared freelist snapshot reuse: `Engine.claim_shared_free_page` could return
  a page freed *after* the claiming transaction's snapshot, so snapshot reads
  of an old leaf referencing that page as an overflow head returned dirty
  bytes (intermittent `corrupt database` in long shared runs). Claims now
  only reuse pages already FREE at the transaction snapshot (bounded scan;
  deferred pages restored to the ret stack). Regression test:
  `shared freelist claim defers pages freed after the transaction snapshot`.
  Also adds `--duration` mode to `real_workload_bench.py` for exact
  60-second benchmark windows.

- Persistent version-validated LRU page cache (512 pages) per connection:
  cache entries are keyed by committed page version + logical page count, now
  carried across auto-commit reads/writes, explicit `SqlTx` transactions and
  SQL sessions (`BEGIN`/`COMMIT`/`ROLLBACK`, savepoints); `ROLLBACK TO` keeps
  snapshot pages validated, and peer commits/checkpoints/VACUUM invalidate by
  version key. `--bench` auto-commit updates ~9% faster and mixed-workload
  read/write p50 lower in same-host comparison.
- Benchmark methodology: workers perform rolled-back read+transaction warmup
  with a separate RNG and start the measured clock behind a ready/go barrier,
  excluding interpreter startup, imports, connection setup/teardown and warmup
  from throughput and latency numbers. Default workload raised to a steady-state
  4 × 5000 requests (>=1.5 s measured wall per engine on `/tmp` tmpfs), and the
  parent now releases the go barrier and terminates waiting workers promptly if
  readiness fails. Updated `README.md`, `BENCHMARKS.md` and `examples/README.md`
  with fresh tmpfs measurements and historical labels.
- Python DB-API driver caches per-SQL bind counts (SQL-text invariant), reuses
  a per-connection ctypes scratch buffer, reuses the per-cursor column count for
  every row, and fetches rows under a single connection lock. Column
  descriptions are rebuilt per execute rather than cached across executions,
  so DDL from other connections/processes (including same-count `RENAME COLUMN`)
  always returns accurate names and values.
- Engine/scalar read path: zero-parameter prepared statements skip `bind_stmt`
  traversal, auto-commit SELECTs avoid a redundant AST clone and carry a
  version-validated per-`Db` page cache across read transactions.
- Prepared execution no longer clones or binds the AST per execution: `Prepared`
  keeps the immutable parsed statement, `Db.exec_prepared`, `SqlTx.exec_prepared`
  and the C API step path borrow it and resolve `?` values at runtime at every
  AST `Value` consumption point (parameter count validated at entry with the
  existing error message). `Prepared.bind` remains available for API
  compatibility but is not used by execution. Parsed table CHECK expressions are
  cached transiently on `TableInfo` (rebuilt when the catalog loads, so DDL and
  shared-peer schema changes refresh them; page-0 format is unchanged), and the
  auto-commit read-only SELECT path borrows the version-validated cached catalog
  instead of cloning it. Core microbenchmarks improved 8–32%; the fixed 20k
  mixed workload was within run-to-run noise (median 2,955 → 2,855 req/s on the
  same host; see `BENCHMARKS.md`). LIKE pattern text/NULL validation happens at
  predicate evaluation time rather than once for the whole AST at bind time.
- Shared-mode automatic rowids (plain `INTEGER PRIMARY KEY` NULL, hidden
  rowids, and `AUTOINCREMENT`) are now drawn from per-connection reservation
  batches of 512 against a new `seq_hw` high-water mark in the table meta
  page (`TMET` v2, offset 16; legacy pages decode as 0). Batches are adopted
  only when the reserving transaction commits; conflicts/rollbacks restore
  the pre-transaction batch snapshot. `AUTOINCREMENT` no longer writes
  page-0 `autoinc_next` in shared mode. Shared automatic ids stay unique and
  are never reused, but may have gaps across connections. Non-shared mode
  keeps SQLite-style `max+1` ids. See `BENCHMARKS.md` (Pass 4 phase B1):
  `ins_auto` conflicts/tx 6.44 → 0.21 at 16 writers, `ins_indexed`
  6.52 → 0.33, with no change to explicit-id insert throughput.
- Shared `extend_alloc_page` reserves page ids in batches of 32 per
  transaction (one `<path>-alloc` counter advance under the main lock,
  handed out lock-free within the transaction, discarded when the shared
  epoch moves). Measured neutral within noise on the Phase A/B1
  workloads; 32× fewer lock acquisitions per allocated page in
  growth-heavy transactions. Non-shared allocation is unchanged.
- Freelist batching: `btree_alloc_page` pulls up to 8 free pages per
  batch (page 0's head advances past the consumed prefix only at
  flush/commit, so unconsumed remainders stay linked), and frees are
  deferred in `WriteTx.free_pending`, stamped/linked in one page-0
  update at 32 pending, on allocation demand, at `VACUUM` entry, and at
  commit. Measured neutral on the B1 workloads: `queue` conflicts are
  driven by the once-per-commit page-0 publish itself, so moving the
  freelist head into lock-published shared state is deferred to the C2
  shm-v2 work (see `BENCHMARKS.md`, Pass 4 phase B3).
- Shared commit path (Pass 4 C1): the merged-publish path recomputes CRC
  only for pages leaf-merge rewrote (staged CRCs reused elsewhere), and
  shared `refresh_locked` skips the WAL `fstat` + header pread when the
  epoch and WAL-index size are unchanged under the main lock. Measured
  `crc32` ≤ ~0.5 µs per 4 KiB page; profile effect small and within
  noise (remaining begin/commit cost is lock wait — C2/C3).
- Typed errors (Pass 4 E1a): `Error.Conflict` and `Error.Busy` replace
  message-text classification for optimistic-commit conflicts,
  auto-commit retry exhaustion, and snapshot-capacity failures. The C
  API maps them to the existing `SQLPP_CONFLICT`/`SQLPP_BUSY` codes by
  variant (no more `msg.contains("conflict")`); header unchanged. The
  unified backoff/jitter retry policy is the next E1 slice.
- Unified retry policy (Pass 4 E1b): engine auto-commit retries now
  sleep with exponential backoff (50µs doubling, 2ms cap) plus jitter
  over 16 attempts; Python (`transact`/`is_retryable`), Node
  (`transaction(fn, opts)`), and Go (`Transact`/`IsRetryable`) classify
  by typed code only and retry whole transactions on the same schedule.
- Shm v2 (Pass 4 C2): append-only layout growth (4096 → 40960 bytes,
  extended at open, offsets preserved) carrying a published
  `(last_txid, wal_end)` frontier for zero-syscall refresh, the snapshot
  registry in shm (1024 slots; file registry remains the no-mmap
  fallback), and reserved FIFO ticket words for C3. The freelist-head
  move is deferred to a separate C2b step pending its crash-recovery
  rebuild design.

- A CRC-valid WAL header written by an unsupported WAL version, page size or
  format stamp is refused with an explicit `unsupported WAL format ...` error
  instead of being treated as a torn header and reset to the main file, which
  silently discarded every not-yet-checkpointed transaction. WAL headers now
  carry a format stamp in the reserved header area; headers written before the
  stamp (zero) still open.
- Shared-mode `AUTOINCREMENT` writer starvation: a writer could lose 1,000
  consecutive commit races on hot catalog page 0 and fail with
  `too many conflicts` while fresh connections succeeded immediately. The
  page-0 `autoinc_next` write per transaction is gone (see the batched
  allocator under Changed); the starvation did not reproduce in B1 testing.

### Security

- Added `SECURITY.md` with private vulnerability reporting and coordinated disclosure; no independent security audit has been performed. Release artifacts include SHA-256 checksums only and are not code-signed yet (see `docs/RELEASING.md`).

## [0.0.1] - 2026-12-25

Initial prototype snapshot before the public 0.1.0 release.


Initial public prototype of Sqlite++: an optimistic multi-writer embedded SQL
database for single-server applications, written in Blood.

### Added

- **Storage engine:** 4 KiB pages, WAL v2 with per-record CRC-32 and commit
  records, torn-tail/torn-header recovery, snapshot isolation, optimistic
  first-committer-wins page validation, `Snapshot` and `Serializable`
  transactions, and per-page checksum sidecars (`-sum`).
- **Multi-writer commits:** row-level three-way leaf merge for disjoint inline
  row updates and inserts sharing a leaf page, snapshot-slot hints, and
  poisoned-handle state on I/O failures.
- **Shared WAL-direct commits:** dirty pages appended as full WAL page records
  under a short publish lock, covered by explicit cross-process leader/follower
  group commit through a process-shared spin/futex lock (`-shm`) with `flock`
  fallback and timed futex waits.
- **Legacy lane mode (opt-in):** per-engine append-only lane files
  (`<path>-lane-<id>`) with CRC-32 payloads, lane quotas, and automatic
  checkpointing.
- **Checkpointing and maintenance:** online incremental checkpoint at the
  oldest active snapshot horizon, WAL compaction, snapshot-epoch lane GC,
  dead-owner detection (including zombie PIDs), `VACUUM`, binary backup and
  `restore`, and configurable `FULL`/`NORMAL`/`OFF` sync modes.
- **SQL layer:** `CREATE`/`DROP` for tables, indexes, and views; `ALTER TABLE`
  add/rename column/rename table; `SELECT [DISTINCT]`; `INNER`/`LEFT`/`RIGHT`/
  `FULL`/`CROSS`/comma joins and `USING`; `WHERE` with three-valued NULL logic;
  scalar expressions, functions (`lower`, `upper`, `length`, `substr`, `trim`,
  `ltrim`, `rtrim`, `abs`, `round`, `coalesce`, `ifnull`, `nullif`), `CAST`,
  and searched/simple `CASE`; `IN`, `BETWEEN`, `LIKE`; uncorrelated and
  correlated `IN`/`EXISTS`/scalar subqueries; derived tables; non-recursive
  CTEs; `UNION`/`INTERSECT`/`EXCEPT` (`ALL`/`DISTINCT`); `GROUP BY`/`HAVING`;
  aggregate expressions; `ORDER BY` expressions/aliases/ordinals with
  `LIMIT`/`OFFSET`; `INSERT` with defaults and `ON CONFLICT DO NOTHING`/`DO
  UPDATE` (`excluded`); `UPDATE`/`DELETE` with scalar predicates; prepared `?`
  bindings; `EXPLAIN QUERY PLAN`.
- **Types and constraints:** `NULL`, `INTEGER`, `REAL`, `TEXT`, `BLOB`; `NOT
  NULL`, `UNIQUE`, `DEFAULT`, `AUTOINCREMENT`, column/table `CHECK`, and
  immediate `FOREIGN KEY` restrict enforcement.
- **Indexes and planning:** ordered B+ tree indexes, nested ordered composite
  indexes (`CAT8`) with leading-column equality/range and deeper predicate
  support, `ORDER BY` index scans with `LIMIT` early stop, and `EXPLAIN QUERY
  PLAN` reporting index/PK/temp-b-tree choices.
- **C ABI:** one-shot `sqlpp_query` and stateful connection/statement API in
  `c_api_state.blood` with declarations in `include/sqlpp.h`, bind/step/columns,
  transactions, error codes/messages, checkpoint/backup, sync mode, and lane
  quota configuration.
- **Drivers:** Python DB-API 2.0 driver (`python/sqlpp`), Node N-API addon and
  synchronous wrapper (`node/`), and Go cgo package (`go/sqlpp`), including
  prepared-statement caching, typed values, transactions, checkpoint, backup,
  and error hierarchies.
- **CLI/REPL:** `sqlpp <db> [sql]`, interactive shell, and dot commands
  (`.tables`, `.schema`, `.dump`, `.backup`, `.restore`, `.checkpoint`,
  `.stats`, `.integrity_check`, `.help`, `.quit`) plus benchmark flags.
- **Testing and verification:** 126 Blood tests across engine, SQL, B-tree,
  storage, cache, shared, crash, fault, model, CLI, C API, and prepared-runtime
  suites; 20 Python, 7 Node, and 8 Go driver tests; a 72-statement differential SQL test against
  SQLite3 over four seeds; SimFs fault-injection and model checks; and
  kill/respawn soak harnesses.
- **Benchmarks and samples:** paired SQLite3 WAL benchmarks (engine, realistic
  mixed OLTP/analytics, heavy batched writes, Go stress), FastAPI and Express
  web samples with k6 load tests and equivalent SQLite3 apps, and an Astro
  landing page with benchmark explorer under `site/`.

### Changed

- Shared-mode commits default to WAL-direct full-page WAL records;
  `Engine.set_wal_direct(..., false)` restores legacy per-writer lane staging.
- On-disk catalog format is `CAT8`; files created by older formats (`CAT7` and
  earlier) are rejected and there is no migration path yet.
- Snapshot registry expanded from 64 to 256 slots; shared-memory magic and
  `-meta` fallback format bumped accordingly.
- Commit stage profiling (`Engine.commit_profile`, `--bench-profile`) and
  `.stats`/`.integrity_check` diagnostics added.
- Performance passes added snapshot hint reuse, session/catalog caches with
  page-version validation, join predicate pushdown and primary-key point
  lookups, linear three-way leaf merge, and driver prepared-statement caches.
- Web samples use per-worker connection pools and remove global locks that
  serialized unrelated requests.

### Fixed

- Lost update in same-key/same-value leaf merge conflict handling (balance
  conservation regression).
- Commit overlapping a checkpoint epoch could reference old lane/WAL offsets;
  such commits now write full WAL page records after epoch changes.
- `backup_to` now refuses to produce an incomplete binary backup while active
  transactions prevent checkpoint progress.
- Checkpoint flushes pending WAL group-commit durability before rotating the
  WAL inode.
- Dead-owner lock and sync-leader recovery now treats zombie processes as dead.
- Recovery/fault handling for torn WAL tails and headers, lane payload CRC
  corruption, shared index-write poisoning, and checksum sidecar corruption.

### Security

- Added `SECURITY.md` with private reporting via hasanmo3080vr@gmail.com and a
  coordinated disclosure process. No independent security audit has been
  performed; the project is an early prototype and not production-ready.
- Documented prototype limitations: no network server or authentication layer,
  no resource isolation for untrusted SQL, Linux-only locking/liveness, no
  CAT7 migration, fixed 256 snapshot slots, and durability caveats for
  `NORMAL`/`OFF` sync modes.

[Unreleased]: https://github.com/HMH-3080/sqlitepp/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/HMH-3080/sqlitepp/releases/tag/v0.1.0
