<p align="center">
  <img src="assets/sqlitepp-logo.png" alt="Sqlite++ logo" width="240">
</p>

# Sqlite++
An optimistic multi-writer page storage engine prototype written in [Blood](https://github.com/anomalyco/blood), the first milestone toward a SQLite-like database that lets multiple writers commit to the same database.

**Status:** storage engine (M1), minimal SQL layer (M2), cross-process shared mode (M3), and ordered B+tree tables keyed by rowid / `INTEGER PRIMARY KEY` (M4) with point/range fast paths, per-transaction page cache, prepared statements with `?` bind parameters, header-only buffered incremental WAL refresh, compact shared WAL-index sidecar (`<path>-idx`), process-shared futex spin/futex lock (`<path>-shm`) + per-writer lane-staged shared commits (`<path>-lanes`) + snapshot-registry lock removal, in-place SQL `UPDATE`, Snapshot row-level leaf merge, built-in `sqlpp --bench` single-process benchmark, cross-process `sqlpp --bench-writers [WORKERS] [TXNS]` + `sqlpp --bench-scaling [TXNS]` + realistic read-modify-write `sqlpp --bench-app [WORKERS] [TXNS] [THINK_US]` benchmarks and step-by-step examples, secondary indexes (`CREATE [UNIQUE] INDEX`, TEXT ranges, composite tuple indexes), `UNIQUE`/`NOT NULL` column constraints, `DROP TABLE`/`DROP INDEX`, `ALTER TABLE ... ADD COLUMN`/`RENAME TO`, `UPDATE` of key columns, overflow pages for large rows/index lists, leaf merging, a page freelist and `VACUUM` compaction: `Db.exec` / explicit transactions for `CREATE TABLE`, `CREATE [UNIQUE] INDEX`, `DROP TABLE`, `DROP INDEX`, `ALTER TABLE`, multi-row `INSERT`, `UPDATE`, `DELETE`, `SELECT ... FROM ... [INNER|LEFT|CROSS] JOIN ... ON ... WHERE ... GROUP BY ... HAVING ... ORDER BY ... LIMIT/OFFSET` with table qualifiers/aliases, derived tables, `IN`/`EXISTS` subqueries, aggregates/`DISTINCT`, `VACUUM` and SQL `BEGIN`/`COMMIT`/`ROLLBACK` session transactions, an interactive CLI shell (REPL with `.tables`/`.schema`/`.dump`/`.backup`/`.restore`/`.checkpoint`), and flock/snapshot-registry coordination so multiple processes can write concurrently. Reliability is exercised with a `pkg/verify` model check of the optimistic commit/snapshot/checkpoint protocol, crash-injection tests over `std.sys.MemFs`, `std.sim.SimFs` IO-fault injection (EIO/ENOSPC/short writes/sub-sector tears/EINTR/read+meta faults), a per-page main-file checksum sidecar, directory fsync on open, a poisoned-handle state after ambiguous IO failures, and stale-snapshot-slot reclamation for crashed processes. No RIGHT/FULL joins, views or correlated subqueries yet. See [DESIGN.md](DESIGN.md) for the format, protocol, limitations and roadmap, and [BENCHMARKS.md](BENCHMARKS.md) for full benchmark methodology, raw results and the SQLite3 comparison.

## Performance highlights — multi-writer vs SQLite3 WAL

Latest paired benchmark run on the same machine (Linux, 12 logical cores, 13 GiB RAM, temp files on `/tmp` tmpfs; single sample, full methodology and history in [BENCHMARKS.md](BENCHMARKS.md)):

### 1) 16 workers × 2000 short explicit transactions

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| disjoint (worker-owned tables) | **39,279 tx/s** | 26,220 tx/s | **1.50×** | 0 | 466,139 |
| ranges (disjoint rows in shared table) | **42,118 tx/s** | 24,738 tx/s | **1.70×** | 0 | 531,797 |
| hot leaf (different rows, same page) | **33,043 tx/s** | 23,118 tx/s | **1.43×** | 0 | 641,965 |

### 2) Realistic read-modify-write app (`BEGIN → SELECT → 2 ms think → UPDATE → COMMIT`)

8 worker processes × 50 transactions, exact lost-update verification:

| metric | Sqlite++ | SQLite3 WAL (`BEGIN IMMEDIATE`) | Ratio |
|---|---:|---:|---:|
| throughput | **3,593 tx/s** | 294 tx/s | **12.22×** |
| average transaction latency | **2.18 ms** | 13.40 ms | **6.15× lower** |
| max transaction latency | **2.46 ms** | 1.23 s | ~500× lower |
| conflicts / retries | 0 | 0 | — |

SQLite3's single writer lock is held for the whole `BEGIN IMMEDIATE` transaction (including application think time), so writers serialize. Sqlite++ runs snapshot transactions optimistically and merges disjoint-row leaf updates at commit.

### 3) Heavy batched writes — 16 workers × 300 tx × 32 rows/tx

| phase | Sqlite++ | SQLite3 WAL | Sqlite++ ratio | Sqlite++ conflicts | SQLite3 busy retries |
|---|---:|---:|---:|---:|---:|
| `batch_tables` (update worker's table rows) | **29,268 tx/s** (936,591 row-writes/s) | 24,980 tx/s | **1.17×** | 0 | 72,638 |
| `batch_shared` (worker's range in shared table) | **24,505 tx/s** (784,189 row-writes/s) | 20,309 tx/s | **1.21×** | 0 | 110,906 |
| `batch_insert` (32 new rows/tx) | **7,510 tx/s** (240,323 row-writes/s) | 6,623 tx/s | **1.13×** | 0 | 404,473 |

**Why Sqlite++ can commit concurrently:** SQLite WAL allows one writer at a time per database, so even writers touching independent tables/rows collide on the writer lock (`SQLITE_BUSY` / retries). Sqlite++ uses optimistic snapshot transactions with page-level validation, Snapshot leaf-merge for disjoint inline row updates, per-writer append-only lane staging, a process-shared spin/futex publish lock, group-commit-friendly WAL sync outside the lock, and online incremental checkpoint/GC. In these workloads it commits with **0 optimistic conflicts** while SQLite3 records hundreds of thousands of busy retries.

### Web-app layer comparison (FastAPI + Express samples, k6 16 VUs × 5s, 2 workers)

Recorded in `BENCHMARKS.md` (`M6d-sqlite` / `M6d-8w`): equivalent apps backed by ordinary SQLite3 (`WAL`, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE`) run the same k6 workload. At **2 workers** SQLite wins the simple CRUD/tiny-transfer test (FastAPI 2,296 vs 1,907 req/s, 0.83×; Express 6,373 vs 2,674, 0.42×) — app-driver/FFI overhead dominates. At **8 workers × 32 VUs** the multi-writer advantage flips the result: Sqlite++ leads mixed traffic **1.20× / 1.30×** (FastAPI 3,739 vs 3,115; Express 9,075 vs 6,993) and write-heavy atomic transfers **2.11× / 1.43×** (FastAPI 3,333 vs 1,577; Express 5,850 vs 4,083) with much lower p95/max latency. All runs 0 failures, balance conserved, checkpoint during traffic Done, backup/restore PASS; see honest interpretation/caveats in `BENCHMARKS.md`.

### Fairness caveats
### Fairness caveats

- Numbers are from `/tmp` **tmpfs**, not a durable SSD/NVMe; real-disk results and their caveats (fsync dominates, small noisy sample) are tracked in [BENCHMARKS.md](BENCHMARKS.md). `SQLPP_BENCH_DIR=/path` runs CLI benchmarks on a real directory.
- Not apples-to-apples: mature C SQLite3 engine/statement cache vs a Blood prototype; SQLite3 runs `synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0` with immediate retry; SQLite's "conflicts" are busy lock retries, not Sqlite++ stale-snapshot conflicts.
- 16 workers on 12 logical cores, includes process spawn/reap, single sample; no median/P99 here. SQLite3 still has far broader SQL compatibility and a mature ecosystem; Sqlite++ is single-node/embedded, not distributed and not SQLite-byte-compatible.

### Reproduce

```sh
blood build sqlpp.main -o /tmp/sqlpp
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
python3 examples/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
```

## What works today

- Raw page database (`<path>`) plus an append-only WAL v2 (`<path>-wal`); `.backup` copies the `<path>-sum` checksum sidecar and opening a backup validates its pages. Shared mode also keeps a compact auxiliary WAL-index sidecar (`<path>-idx`: header + 48-byte page/commit entries) so refresh reads tiny metadata instead of rescanning WAL headers (falls back/revalidates against WAL on open/checkpoint/corruption).
- Snapshot reads (`Engine.begin_read`, `ReadTx.read`) resolved from WAL versions or the main file.
- Optimistic multi-writer transactions:
  - Writers start from a snapshot and buffer dirty pages in memory.
  - `Engine.commit` validates the write set (and, for `.Serializable`, the read set) against commits after the snapshot.
  - Disjoint-page writers both commit; overlapping pages get `.Conflict` unless a `.Snapshot` transaction's dirty leaf is an inline-only leaf with the same key set/order and disjoint changed keys, in which case `btree_merge_leaf_values` merges the value updates onto the latest leaf and commits. `.Serializable` and structural conflicts stay page-level.
- Crash-safe WAL: per-record CRC-32, a commit record as the commit point, recovery cuts torn headers/payloads, uncommitted frames and trailing garbage. Records with `txid <= base_txid` found after a checkpoint header rewrite are treated as a stale tail and cut; a torn/invalid WAL header (crash during checkpoint reset) falls back to the checkpointed main file and rewrites an empty WAL header.
- Shared commit-path tuning: incremental WAL refresh reads ~128 KiB chunks and parses record headers in memory (initial open/recovery still verifies page payload CRC-32); shared engines stage dirty page payloads in parallel into per-engine append-only lane files (`<path>-lane-<id>`, allocated monotonically via the `<path>-lanes` header) and publish only compact kind-3 WAL references + commit metadata under a process-shared hybrid spin/futex lock (`<path>-shm`, falling back to adaptive `flock` on virtual filesystems); snapshot registry mutations share that main lock instead of a second `<path>-snaps` flock. Per-engine lane files have no fixed 16 MiB lifetime cap (tested past 16 MiB per worker), isolate concurrent fsyncs, and are truncated at checkpoint while the id header stays monotonic. Online/incremental checkpoint now advances main to the oldest active snapshot (`<path>-shm` epoch/base + snapshot-epoch tracking), compacts retained WAL records and retained lane payloads into a fresh WAL inode + consolidated lane file, and defers GC of old lane files until old-epoch snapshots finish; a per-engine lane quota (default 64 MiB, `Engine.set_lane_quota`) triggers automatic checkpoint on the next shared write. Lane page payloads carry CRC-32 in WAL kind-3 refs/index entries and are verified on open/recovery and runtime reads (`Error.Corrupt` on mismatch); SimFs/virtual fallback uses a file-backed `<path>-meta` sidecar for the same epoch/horizon/GC state so incremental checkpoint/fault tests work without mmap. Set `SQLPP_BENCH_DIR=/path` to run CLI benchmarks on a real disk instead of `/tmp`. Shared commits now write WAL metadata under the lock but perform the durability fsync **after releasing the lock** so concurrent writers' fsyncs can coalesce/group; Snapshot leaf-merge commits write their final merged leaf pages as full WAL page records covered by that single sync instead of a serialized lane restage+fsync under the lock. `--bench-scaling 300` reaches ~41–43k tx/s at 16 workers with 0 conflicts and beats SQLite3 WAL in paired benchmarks (~1.29–1.82× across short/heavy workloads on tmpfs; real-disk btrfs ~2.8–25× in an 8×50 paired sample). Stateful C API (`c_api_state.blood`, symbols in `include/sqlpp.h`) adds opaque connection/statement handles, prepare/bind/step/columns, transactions, error codes/messages, checkpoint/backup and lane quota config (`SQLPP_*` constants + `sqlpp_*` functions). A Python **DB-API 2.0** driver lives in `python/sqlpp/` (`connect`, cursors, qmark bindings, transactions, executemany/executescript, fetchone/many/all, description/rowcount, exception hierarchy, context manager, checkpoint/backup/lane-quota helpers; see `python/README.md`). Node (N-API addon + synchronous `sqlpp.js` wrapper) and Go (cgo package in `go/sqlpp`) drivers are also included with tests/docs in `node/` and `go/`. End-to-end web samples (`examples/web/fastapi`, `examples/web/express`) with k6 load tests, coordinated checkpoint during traffic, balance-conservation checks and backup/restore verification are documented in `examples/web/README.md` (runner: `examples/web/loadtest.py`).
- IO-failure safety: partial/short writes are detected (`write_at_raw` checks the returned byte count), raw read/write/truncate/sync/lock helpers retry `EINTR`, and a failed commit append/sync or checkpoint marks the `Engine` poisoned (`Engine.is_poisoned`); reads, writes/commits and checkpoints fail `Error.Io` until the handle is closed and reopened, while the caller can still release snapshots via rollback/end_read/close. `open_engine` fsyncs the parent directory (`Fs.sync_dir_os`) so newly created db/WAL/sidecar names survive a crash.
- Main-file checksum sidecar (`<path>-sum`): 24-byte header (`CHK1`, base txid, page count) + one CRC-32 per main page, rewritten after the main file syncs and before the WAL header resets at each checkpoint. On open, when the sidecar is structurally valid and matches the WAL base, pages without a WAL version are verified and mismatches fail `Error.Corrupt`; missing/torn/stale sidecars and WAL-covered pages are skipped so crash windows still recover from the WAL.
- `Engine.checkpoint` materializes the latest state into the main file and resets the WAL when no active snapshot is older than the latest commit (`.Busy` otherwise).

### Cross-process shared mode (M3)

- `Engine.open_shared(path)` / `Db.open_shared(path)` open the same database from several processes. Sidecars: `<path>-lock` (init/fallback `flock`), `<path>-shm` (process-shared lock word), `<path>-snaps` (1536-byte snapshot-slot registry), `<path>-idx` (compact page/commit index), `<path>-alloc` (shared page-id allocator), `<path>-lanes` (64-byte monotonic lane-id header) plus `<path>-lane-<id>` (one append-only staging file per open shared engine; `-lanes` alone is also created). Commit staging runs concurrently per writer; validation/reference publish/checkpoint serializes briefly under the shared lock; checkpoints truncate all lane files to zero while keeping ids monotonic; CLI/bench/restore cleanup removes all lane files.
- Every `begin_read`/`begin_write`/`commit` refreshes the in-memory index from the WAL under the lock: new records appended by other processes are scanned and applied; a changed WAL header (`salt`/`base_txid`) means another process checkpointed, so the index is rebuilt from the new base and the main file. Incremental runtime refreshes read only 32-byte WAL record headers (no page payload reads/CRC) while initial open/recovery verifies full page payload CRC-32; `--bench-scaling [TXNS]` reports disjoint throughput for 1/2/4/8/16 workers vs the single-worker baseline.
- Commits validate against the refreshed index: writers in different processes on disjoint pages both commit; a conflicting writer gets `.Conflict`. `Engine.checkpoint` runs online/incremental at the oldest active snapshot horizon (materializing main, compacting retained WAL/lane payloads, preserving old generations for old snapshots, then GC later); SimFs/virtual fallback without mmap uses quiescent `.Busy`.
- Snapshot slots store the owner PID (offset 4); when scanning/registering slots, `Engine` checks `/proc/<pid>` and clears slots left behind by dead processes, so a crashed process no longer blocks checkpoints forever.
- The CLI uses `Db.open_shared`, so two `sqlpp` processes can write to the same file concurrently (auto-commit retries conflicts). Shared page extensions use a globally unique allocator in `<path>-alloc` (short main-lock reservation; gaps on abort rather than page-id collisions); checkpoint resets it to the compacted page count.

### SQL layer

- Per-transaction FIFO snapshot page cache (`PAGE_CACHE_PAGES = 128`) in `WriteTx.read`: dirty pages win, then cached snapshot pages, then `Engine.read_page`; counters via `WriteTx.cache_hits`/`cache_misses`/`cache_len`. Direct `ReadTx`/`Engine.read_page` calls are uncached.
- `Db.open(path)` wraps the engine. `Db.exec(sql)` parses and runs one statement; outside a session transaction it auto-commits (writes retry optimistic conflicts up to 16 times; SELECT uses a snapshot). Table and index B-tree roots live in per-table/per-index `TMET` metadata pages so root splits on separate tables/indexes do not dirty shared catalog page 0 (legacy direct-root CAT6 catalogs still resolve).
- Prepared statements: `prepare_sql(sql)` parses a statement with `?` placeholders once into a reusable `Prepared`; `Prepared.param_count()` reports the placeholder count and `Prepared.bind(params)` validates the count and returns a concrete `Stmt`. `Db.exec_prepared(db, prepared, params)` and `SqlTx.exec_prepared(db, prepared, params)` bind and execute with the same session/auto-commit/explicit-transaction semantics as `Db.exec`/`SqlTx.exec` without re-parsing. Placeholders work in `INSERT` values, `UPDATE` assignments/WHERE, `DELETE` WHERE, predicate/aggregate/`IN`/`BETWEEN` literals and nested subqueries/derived tables/JOIN `ON` conditions; `parse_sql`/`Db.exec` reject unbound `?`, wrong counts fail `expected N parameters, got M`, and `Prepared` can be reused across transactions/rollbacks (transaction-control keywords remain rejected inside `SqlTx.exec_prepared`).
- SQL session transactions: `BEGIN` / `BEGIN TRANSACTION` starts a transaction stored on `Db`; subsequent `Db.exec`/`exec_script`/CLI statements run inside it (own writes visible to their SELECTs), `COMMIT` publishes it and `ROLLBACK` discards it. Nested `BEGIN` and `COMMIT`/`ROLLBACK` with no active transaction fail with `Error.Sql`; a conflict at `COMMIT` returns `Error.Sql` and clears the session; `Db.close` rolls back any active session transaction.
- Explicit API transactions remain separate: `Db.begin_tx(mode)` → `SqlTx.exec(db, sql)` / `SqlTx.exec_prepared(db, prepared, params)` → `Db.commit_tx` (`.Committed`/`.Conflict`) or `Db.rollback_tx`; transaction-control keywords are rejected inside `SqlTx.exec`/`exec_prepared`. `SqlTx` caches the decoded catalog while page 0 stays clean within the transaction; the first write to page 0 (root split/freelist/DDL/VACUUM) invalidates the cache.
- Supported SQL: `CREATE TABLE name (col INTEGER|TEXT [PRIMARY KEY] [NOT NULL] [UNIQUE], ...)`, `CREATE [UNIQUE] INDEX name ON table (col1, col2, ...)`, `DROP TABLE name`, `DROP INDEX name`, `ALTER TABLE name ADD COLUMN col INTEGER|TEXT`, `ALTER TABLE name RENAME TO new_name`, `INSERT INTO name [(cols)] VALUES (row), ...` (multi-row), `UPDATE name SET col = literal, ... [WHERE ...]`, `DELETE FROM name [WHERE ...]`, `SELECT [DISTINCT] item [AS alias], ... FROM table_ref [[INNER|LEFT [OUTER]|CROSS] JOIN table_ref [ON expr] ...] [WHERE ...] [GROUP BY colref, ...] [HAVING ...] [ORDER BY term [ASC|DESC], ...] [LIMIT n [OFFSET m]]`, `VACUUM`, `BEGIN`/`COMMIT`/`ROLLBACK` (optional `TRANSACTION`). Keywords are case-insensitive; strings use `''` escaping.
- WHERE expressions: comparisons (`=`, `!=`/`<>`, `<`, `<=`, `>`, `>=`) between a column and a literal **or another column**, `IS [NOT] NULL`, `[NOT] IN (literal, ... | SELECT single_col ...)`, `[NOT] BETWEEN literal AND literal`, `[NOT] LIKE 'pattern'` (`%` and `_`, ASCII case-insensitive), `[NOT] EXISTS (SELECT ...)`, combined with `NOT`, `AND`, `OR` and parentheses (`OR` < `AND` < `NOT`). Evaluation uses three-valued SQL NULL logic (rows only match when the result is TRUE; NULL comparisons remain UNKNOWN under `NOT`). `IN`/`NOT IN` and `BETWEEN` follow NULL semantics (`x NOT IN (..., NULL)` never matches).
- ORDER BY / LIMIT: multi-column `ORDER BY col [ASC|DESC], ...` over any table column (not only selected ones), stable ties, NULLs first for ASC / last for DESC, applied before projection and `LIMIT n [OFFSET m]`. Without ORDER BY, rows stay in table key (rowid) order. Index/IPK fast paths use top-level AND comparison conjuncts from the WHERE AST; OR/NOT/IS NULL/IN/BETWEEN/LIKE still fall back to a table scan and every candidate row is checked by the full WHERE expression.
- Aggregates and grouping: `COUNT(*)`, `COUNT([DISTINCT] col)`, `SUM/AVG/MIN/MAX([DISTINCT] col)`; NULLs are ignored (except `COUNT(*)`), `SUM`/`AVG` require INTEGER columns (SUM wraps i64; AVG is integer division), and `MIN`/`MAX` compare Int or Text. An aggregate query without GROUP BY produces one row even over zero matching rows (`COUNT` 0, others NULL); with GROUP BY each group (NULLs grouped together, multi-column keys allowed) contributes a row, groups keep first-appearance order, and empty input yields zero rows. Non-aggregate selected/HAVING columns must appear in GROUP BY; `SELECT *` is rejected for grouped/aggregate queries. `HAVING` uses the same expression grammar as WHERE plus aggregate comparisons like `COUNT(*) > 1` / `SUM(amount) >= 10`; aggregates are rejected in WHERE. `ORDER BY` in grouped queries accepts output names/aliases or an aggregate call present in the SELECT list. Projected items accept optional `AS alias`, which becomes the output header.
- `DISTINCT` removes duplicate projected rows preserving the result order (after WHERE/ORDER BY projection, before LIMIT/OFFSET).
- `INNER JOIN` / bare `JOIN`, `LEFT [OUTER] JOIN`, and `CROSS JOIN`: `FROM base_ref [[INNER|LEFT [OUTER]|CROSS] JOIN join_ref [ON expr] ...]` chains; `table_ref` is `table [AS alias]` (bare alias accepted) or a derived table `(SELECT ...) AS alias`. `ON` accepts the same boolean expression grammar as WHERE (column-column/literal comparisons, AND/OR/NOT, parentheses, NULL-as-false semantics); `LEFT JOIN` keeps unmatched left rows with NULLs in the right table's columns; `CROSS JOIN` has no ON and emits the Cartesian product (`ON` after CROSS is rejected). RIGHT/FULL joins and `USING` are unsupported. Table aliases/names qualify column references as `alias.col` / `table.col` in the SELECT list, aggregate arguments, WHERE, GROUP BY, HAVING, ON and ORDER BY; unqualified names resolve to the unique column across joined tables and fail `Error.Sql` on ambiguity, unknown tables/aliases/columns or duplicate table qualifiers. Self-joins work with distinct aliases. `SELECT *` expands all columns of the base table followed by each joined table in order (duplicate header names are allowed). Joined rows feed the full common pipeline (WHERE expressions, aggregates, GROUP BY, HAVING, DISTINCT, ORDER BY, LIMIT/OFFSET); column resolution for qualified references also works on single-table queries.
- Subqueries: uncorrelated `col [NOT] IN (SELECT one_col ...)` and `[NOT] EXISTS (SELECT ...)` work in WHERE/HAVING/ON (the IN subquery must return exactly one column); subqueries are executed once on the same transaction snapshot before outer row filtering. `FROM (SELECT ...) AS alias` derived tables materialize the subquery's output rows and columns (column kinds inferred from the first non-NULL value, defaulting to INTEGER) and can be used as base or joined sources, including LEFT/CROSS joins and aggregates. Correlated subqueries, scalar subqueries in expressions, CTEs and views are not supported.
- Column constraints: `NOT NULL` rejects NULL on INSERT/UPDATE (except `INTEGER PRIMARY KEY` auto-assigns a rowid for NULL before the check); `UNIQUE` on a non-PK column automatically creates an internal unique index (`_auto_<table>_<col>`, flagged `auto` and not droppable) and allows multiple NULLs. Constraint checks and unique-index conflicts are preflighted for all rows of a multi-row `INSERT` and all rows of an `UPDATE` before mutation.
- Multi-row `INSERT` validates column counts, value types and duplicate keys (among statement rows and against existing rows) for every row before inserting anything; auto rowids continue after the current max and advance past explicit keys in the same statement. `ExecResult.Changed { affected }` reports the number of rows inserted.
- UPDATE finds matching rows (using the same IPK/index fast paths as SELECT), builds assigned rows, preflights `INTEGER PRIMARY KEY` collisions (duplicate or NULL targets fail with `Error.Sql`), removes old index entries and replaces row values in place when keys do not change (multi-row updates walk the B-tree once and rewrite each touched leaf once via `btree_replace_batch_existing`, with per-row `btree_put` fallback for splits/overflow; pure IPK-range updates on all-INTEGER non-overflow rows use `btree_patch_int_range` to patch fixed-width cells directly in leaf bytes; or deletes old rows + inserts new keys for `INTEGER PRIMARY KEY` changes/collisions), so changing an `INTEGER PRIMARY KEY` moves the row and secondary indexes follow the new rowid. Rows and index lists of any practical size are stored via overflow chains (values up to `i32::MAX` bytes).
- Secondary indexes (`CREATE INDEX` / `CREATE UNIQUE INDEX`): B+trees stored in catalog `CAT6`; each index stores a tuple of one or more column ordinals and a unique flag. Entries map an indexed key to a sorted list of table rowid keys:
  - Single `INTEGER` columns use the same sign-bit order-preserving key as rowids, so `=`, `<`, `<=`, `>`, `>=` predicates use index point/range scans (signed order, duplicate values share one key with a rowid list).
  - Single `TEXT` columns use an order-preserving 8-byte prefix key (first 8 UTF-8 bytes padded with zero bytes; unsigned key order follows bytewise text order). Equality and ranges (`=`, `<`, `<=`, `>`, `>=`) use index point/range scans; strings sharing the same 8-byte prefix share a bucket, and every fetched row is rechecked by the full predicate so ranges/equality remain exact.
  - Composite indexes `(col1, col2, ...)` key the tuple with a deterministic 64-bit hash (`std.hash.xxh64` over tagged value bytes) and are used for exact equality predicates on **all** indexed columns (no leftmost-prefix or range acceleration). A row with any NULL indexed component is skipped by the index; UNIQUE compares full tuple values (so hash collisions never reject distinct tuples and any NULL component allows duplicates).
  - Unique indexes validate existing rows at `CREATE UNIQUE INDEX` time, reject duplicates on INSERT/UPDATE (full value/tuple comparison), and are checked before mutation for multi-row statements. `DROP INDEX` frees the index B-tree/overflow pages and removes the constraint; `DROP TABLE` frees every index plus the table tree and overflow chains onto the freelist for reuse.
  - NULL indexed values are not stored in indexes and are allowed multiple times in a UNIQUE index. `INSERT`/`UPDATE`/`DELETE` maintain every index on the table; large duplicate groups (rowid lists > 1024 bytes) automatically overflow onto chained overflow pages, shrinking back inline when the list shrinks. `VACUUM` rebuilds table and index trees (and their overflow chains) together.
  - `ALTER TABLE ... ADD COLUMN` appends a nullable column and rewrites existing rows to carry NULL in it while preserving keys, rowids and index entries; `ALTER TABLE ... RENAME TO` updates catalog table and index metadata.
  - `SELECT`/`UPDATE`/`DELETE` candidates use the `INTEGER PRIMARY KEY` fast path first, else the first secondary index with a usable predicate, else walk the table B-tree; rows come back in table key (rowid) order and always pass the full predicate filter.
- DELETE removes matching keys through `btree_delete`: leaves below half a page (or empty) merge with a sibling when their combined entries fit, unary internal nodes collapse into their remaining child, the root may become a leaf, and every removed leaf/internal page is pushed onto a `FREE`-stamped page freelist.
- `btree_alloc_page` pops freelist pages before extending the file, so freed pages are reused by later splits/new tables/indexes; freelist updates rewrite catalog page 0 (preserving tables/indexes) and participate in optimistic conflict validation. `btree_put` inserts or replaces an entry (splitting if a replacement value outgrows its leaf), used for index rowid lists.
- `VACUUM` rebuilds every table into a dense B+tree at sequential page ids starting at 1, clears the freelist, touches all old pages for conflict detection, rewrites catalog page 0 and shrinks the committed page count. `Db.checkpoint()` materializes the compacted state and truncates the main file to the shrunk page count; active snapshots still read pre-shrink pages.
- Storage: page 0 is the catalog (`CAT6`: table metadata with column NOT NULL/UNIQUE flags, secondary index metadata with column tuples + unique/auto flags, freelist head); each table is an ordered B+tree keyed by rowid (hidden, or the `INTEGER PRIMARY KEY` column) whose leaf entries hold tagged row values (NULL, i64, UTF-8 text). Entries of up to 1024 bytes are inline; larger values (rows, index rowid lists, arbitrary `btree_insert`/`btree_put` values) are stored on `OVR1`-tagged overflow page chains (4080 payload bytes per page, 16-byte header) and leaves hold a 12-byte pointer (`head_page`, `total_len`) with the high bit set in the length field. Secondary indexes are B+trees whose values are packed little-endian u64 rowid keys. `INTEGER PRIMARY KEY` inserts reject duplicates (NULL gets max+1), and rows keep sorted order across splits and merges; splitting/merging leaves preserves overflow pointers without copying payloads, and delete/replace frees chains onto the freelist for reuse.
- Concurrent writers on different tables touch disjoint pages and both commit; writers that allocate from the freelist, split a root or `VACUUM` touch catalog page 0 (and `VACUUM` touches all old pages), so overlapping writers get `.Conflict` and retry.

## Layout

| File | Role |
|---|---|
| `engine.blood` | `Engine`, `WriteTx`, `ReadTx`: open/recovery, reads, validation/commit, checkpoint, shared-mode locks/registry |
| `wal.blood` | Constants, errors and the on-disk WAL header/record codec |
| `storage.blood` | Row encoding, slotted heap pages, `CAT6` catalog + index/constraint metadata, per-table/per-index `TMET` root metadata pages, rowid list and free-page codecs |
| `btree.blood` | Ordered B+tree: leaf/internal encoding, inline/overflow entry storage, insert/put/splits, batched leaf replacement, integer range direct page patch, delete/merge, freelist allocation, bulk build, get/scan/collect, max key |
| `sql.blood` | Lexer, parser, `Prepared`/`?` binding and AST for the SQL subset (WHERE expression tree, ORDER BY/LIMIT) |
| `db.blood` | `Db`, `SqlTx`, `exec_prepared`, execution, WHERE tri-state evaluator, sorting/limit, auto-commit retry, scripts, TSV formatting |
| `main.blood` | CLI entry (`sqlpp.main`): SQL argument/script mode, interactive REPL with dot commands, `--bench`, TSV rows |
| `bench.blood` | Single-process benchmark (`benchmark_report`, `run_benchmark`), multi-writer benchmark (`multiwriter_report`, `bench_worker_main`), `--bench-scaling` sweep (`scaling_report`, `mw_run_phase`), realistic app (`app_benchmark_report`, `app_worker_main`), commit profiler (`profile_report`) and heavy batched writes (`heavy_report`, `heavy_worker_main`) |
| `engine_tests.blood` | Multi-writer, conflicts, snapshots, checkpoint, recovery, explicit page-count shrink |
| `storage_tests.blood` | Row/page/catalog/free-page codecs |
| `btree_tests.blood` | B+tree ordering, lookups, duplicates, splits, overflow chains, delete/merge, freelist reuse, bulk build, persistence |
| `sql_tests.blood` | SQL end-to-end, prepared statements (`?` binding/reuse/subqueries/type/count errors), Snapshot leaf-merge row updates, INNER/LEFT/CROSS JOIN, derived tables and subqueries, aliases/qualified columns, WHERE expressions, aggregates/GROUP BY/HAVING/DISTINCT, ORDER BY/LIMIT/OFFSET, explicit/SQL session transactions, multi-row INSERT, constraints/unique indexes (TEXT ranges, composite tuples), DDL (DROP/ALTER), conflicts, rollback, B-tree tables, secondary indexes, UPDATE of IPK, large rows/index lists, freelist reuse, `VACUUM` |
| `shared_tests.blood` | Cross-engine shared mode: disjoint commits, conflicts, snapshots, checkpoint, SQL, stale snapshot-slot cleanup |
| `cli_tests.blood` | Dot commands: tables/schema/dump SQL, binary backup and SQL/binary restore, checkpoints, transaction guards |
| `crash_tests.blood` | MemFs crash injection: WAL append truncation phases, partial checkpoint, stale WAL tail, torn header, main checksum sidecar corruption/torn-sidecar handling |
| `model_tests.blood` | `pkg/verify` model of optimistic commits/snapshots/checkpoint with mutant proofs |
| `cache_tests.blood` | WriteTx page cache hits/dirty/eviction tests, small benchmark report test, multiwriter/profile/app/heavy worker tests |
| `examples/` | `demo.sql`, `repl_demo.txt`, compare harnesses, `differential_test.py`, `c_api_example.c`, first experiment README |
| `c_api.blood` / `c_api_state.blood` / `include/sqlpp.h` | One-shot `sqlpp_query` + stateful handle-based C ABI and generated header for external drivers |
| `python/`, `node/`, `go/sqlpp/` | Python DB-API 2.0 driver, Node N-API addon + sync wrapper, Go cgo package |
| `examples/web/` | FastAPI + Express samples, k6 load scripts, `loadtest.py` orchestration/verification |
| `fault_tests.blood` | SimFs fault injection: directory fsync crash seeds, EIO commit/checkpoint sweeps, ENOSPC/short writes, subsector-tear failed-sync seeds, EINTR retry mask, read/meta fault sweeps, poisoned-handle recovery |

## CLI and C API

```sh
blood build sqlpp.main -o sqlpp
# Optional minimal C driver:
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o libsqlpp.so
cc -Iinclude examples/c_api_example.c -L. -lsqlpp -Wl,-rpath,. -o c_api_example
./c_api_example
./sqlpp app.db "CREATE TABLE users (id INTEGER, name TEXT); INSERT INTO users VALUES (1, 'Alice'); SELECT * FROM users;"
printf 'SELECT name FROM users WHERE id = 1;' | ./sqlpp app.db
./sqlpp app.db              # interactive shell when stdin is a terminal
./sqlpp --repl app.db       # force the interactive shell (also works in pipes)
```

Script modes: SQL results print as tab-separated columns with a header row; data-changing statements print nothing; errors print to stderr and exit 1.

Interactive shell (auto when no SQL argument and stdin is a TTY, or `--repl`): prompts with `sqlpp>` (continuation `...>`), executes SQL when a line ends with `;` (multi-line statements accumulate), prints results/errors and keeps going, and supports dot commands at an empty SQL buffer:

| Command | Effect |
|---|---|
| `.help` | list dot commands |
| `.tables` | sorted table names (includes uncommitted DDL inside an active SQL transaction) |
| `.schema [TABLE]` | `CREATE TABLE` (+ constraints, explicit `CREATE INDEX`) statements; auto unique indexes are omitted so column `UNIQUE` recreates them |
| `.dump [FILE]` | transactional SQL dump (schema + `INSERT`s) to stdout or `FILE`; text quotes are doubled and NULL/ints rendered as SQL literals |
| `.backup FILE` | rejects an active transaction, checkpoints the WAL, then copies the materialized database file to `FILE` as a binary backup |
| `.restore FILE` | rejects an active transaction; accepts either a SQL dump or a binary `.backup` (detected by the `CAT6` catalog magic), drops existing tables, then executes the recovered SQL script |
| `.checkpoint` | checkpoints the WAL and prints `checkpoint done`/`checkpoint busy` |
| `.quit` / `.exit` | leave the shell (uncommitted SQL transaction is rolled back on close) |
| `--bench` | run the built-in benchmark on a fresh temp DB in `/tmp` and print `stage: ops in us (ops/s)` lines; the temp DB and sidecars are removed afterwards |
| `--bench-writers` | run cross-process `disjoint`/`ranges`/`hot` phases with explicit transactions, reporting committed/conflicts/attempts/tx/s |
| `--bench-scaling` | run the `disjoint` phase at 1/2/4/8/16 workers (TXNS default 500) and print throughput + speedup vs 1 worker |
| `--bench-app` | realistic per-worker read-modify-write app test: each process owns a row, SELECT → think_us sleep → UPDATE → COMMIT with exact lost-update verification |
| `--bench-profile` | time begin_tx / exec_prepared / commit_tx per transaction on the disjoint workload (WORKERS default 16, TXNS default 200) |
| `--bench-heavy` | heavy batched writes (B rows/tx; WORKERS default 16, TXNS default 300, BATCH default 32) for disjoint table updates, shared-range updates and inserts |

`--help` prints usage and the dot-command summary.

### Cross-process multi-writer benchmark

```sh
./sqlpp --bench-writers            # defaults: 4 worker processes, 50 transactions per worker
./sqlpp --bench-writers 8 100      # 8 workers × 100 explicit transactions each
./sqlpp --bench-scaling 300        # 1/2/4/8/16-worker disjoint scaling sweep
./sqlpp --bench-app 8 50 2000      # realistic RMW app test (think time inside tx)
./sqlpp --bench-profile 16 300    # begin/exec/commit breakdown per transaction
./sqlpp --bench-heavy 16 300 32    # heavy batched writes (32 rows per tx)
python3 examples/compare_heavy.py --workers 16 --txns 300 --batch 32 --sqlpp /tmp/sqlpp
python3 examples/compare_real_app.py --workers 8 --txns 50 --think-us 2000 --sqlpp /tmp/sqlpp
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

Each phase uses a fresh temp shared database (removed afterwards), creates schema/seed rows in the parent, then spawns N concurrent `sqlpp --bench-worker` processes via `run_batch`/`Process`. Every worker runs explicit `Db.begin_tx(.Snapshot)` + `UPDATE ... WHERE id = ...` + `Db.commit_tx` loops, counts optimistic conflicts/retries, and reports raw stats; the parent prints:

```
multiwriter_<phase>: <committed> tx committed by <workers> workers (<txns> tx/worker), conflicts=<c> attempts=<a> in <us> us (<rate> tx/s)
```

Phases:
- `disjoint`: each worker updates a row in its own table (separate B-tree pages) — should have ~0 conflicts.
- `ranges`: workers update disjoint contiguous row ranges in one shared table; conflicts depend on whether ranges share B-tree leaf pages (small row counts pack several workers onto one leaf).
- `hot`: workers update their own row, but all rows sit on one leaf page — disjoint rows still conflict under page-level first-committer-wins.

Workers prepare their `UPDATE` once and bind parameters per attempt; parent elapsed time includes worker process spawn/reap + AST binding/execution/locking; this is a prototype multi-writer stress measurement, not a SQLite-parity benchmark. `examples/compare_sqlite3.py` runs the same three phases against Python's SQLite3 in WAL mode (forked worker processes, `synchronous=FULL`, `wal_autocheckpoint=0`, `busy_timeout=0`, retry on `SQLITE_BUSY`) and prints a side-by-side throughput/conflict table.

### Try it: first experiment and benchmark

See [`examples/README.md`](examples/README.md) for a step-by-step walkthrough. Quick version:

```sh
blood build sqlpp.main -o sqlpp
./sqlpp demo.db < examples/demo.sql                 # script: DDL/indexes/join/aggregate/subquery/VACUUM
./sqlpp --repl notes.db < examples/repl_demo.txt    # REPL: SQL + .tables/.schema/.dump/.backup/.restore/.checkpoint
./sqlpp --bench                                     # timed CRUD/index/join/aggregate/VACUUM workload
./sqlpp --bench-writers 4 50                        # concurrent multi-process optimistic writers
```

The `--bench` stages are bulk insert (explicit tx), IPK point selects, TEXT index equality/range, composite index equality, auto-commit updates, JOIN+GROUP BY aggregate, subquery+derived aggregate, range delete and VACUUM.

## Run the checks

```sh
blood test
blood check
blood lint
```

## API sketch

```blood
let e = sqlpp.Engine.open("app.db")?
let tx = e.begin_write(.Snapshot)?
tx.write(7, page_bytes.view_of())?
match e.commit(move tx)? {
    .Committed { txid } => { /* published */ },
    .Conflict => { /* retry from a fresh snapshot */ },
}

let r = e.begin_read()?
let page = r.read(e, 7)?
e.end_read(move r)
sqlpp.Engine.close(move e)
```

```blood
let db = sqlpp.Db.open("app.db")?
let _ = db.exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")?
let _ = db.exec("INSERT INTO users VALUES (1, 'Alice')")?
match db.exec("SELECT name FROM users WHERE id = 1")? {
    .Rows { columns, rows } => { /* columns: [name]; rows: [[Text("Alice")]] */ },
    .Changed { .. } => {},
}
let _ = db.exec("CREATE INDEX idx_name ON users (name)")?
let (_, by_name) = db.exec("SELECT id FROM users WHERE name = 'Alice'")??
let _ = db.exec("UPDATE users SET id = 10 WHERE id = 1")? // moves row + indexes
let _ = db.exec("DELETE FROM users WHERE id = 10")?
let _ = db.exec("VACUUM")?          // compact, shrink logical page count
let _ = db.checkpoint()?            // materialize + truncate WAL/main file
sqlpp.Db.close(move db)
```

## Why Blood

- Ownership and linear descriptors keep page buffers and file handles leak-free without a GC.
- Deterministic services (`std.sys.MemFs`) and the `verify` library make crash/lock protocols model-checkable.
- The Blood repository already contains `pkg/bsqlite` (a full pure-Blood SQLite 3 reader/writer with SQL engine and TCL-parity oracle). Its SQL engine is tightly coupled to its own pager/schema (about 26k lines), so M2 keeps a compact standalone SQL subset; swapping in the bsqlite front-end/B-tree is a later option once the storage format settles.
