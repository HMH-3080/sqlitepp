# Sqlite++ design — optimistic multi-writer WAL

This document describes the M1 storage engine prototype. The long-term goal is a SQLite-compatible SQL database where multiple transactions can write concurrently to the same database file (in the spirit of SQLite's unmerged `BEGIN CONCURRENT` experiments), using optimistic concurrency instead of a single global writer lock.

## Scope

Done in M1 (storage engine):

- Page store with 4 KiB pages, snapshot isolation for readers, and optimistic first-committer-wins for writers.
- Two on-disk files: `<path>` (main pages) and `<path>-wal` (WAL v2).
- Validation at commit for the write set (always) and read set (`.Serializable`).
- Recovery that cuts torn/uncommitted tails, and a safe full checkpoint gated on oldest active snapshot.

Done in M4 (B+tree tables, fast paths, space reclamation and vacuum):

- `btree.blood`: ordered B+tree over engine pages (leaf/internal nodes, insert/put with leaf and internal splits, point get, ordered collect, range scan, max key, deletion with leaf merging and internal collapse, freelist page allocation, bulk build, transparent overflow page chains for values larger than 1024 bytes). Table rows are keyed by rowid (`u64` key with sign-bit transform so unsigned order matches signed rowid order).
- SQL tables live in B+trees instead of heap page chains: catalog (`CAT5`) stores each table's root page, `pk_col` (column index aliasing the rowid, or `NO_PK` for a hidden auto rowid), column `NOT NULL`/`UNIQUE` flags, secondary index metadata (unique/auto flags) and the freelist head. `INTEGER PRIMARY KEY` rejects duplicates and auto-assigns max+1 for NULL; `SELECT` supports rich WHERE expressions (NOT/AND/OR, IS NULL, IN, BETWEEN, LIKE with SQL NULL semantics), ORDER BY (multi-column ASC/DESC, NULL ordering) and LIMIT/OFFSET, returns rows in table key order when unordered, and uses point/range fast paths for top-level IPK predicates or secondary indexes; `UPDATE` supports changing an `INTEGER PRIMARY KEY` by removing and re-inserting the row while maintaining indexes; `DELETE` removes keys through `btree_delete`, merging underfull leaves and freeing dead pages to the freelist; `DROP TABLE`/`DROP INDEX` free whole trees and overflow chains; `ALTER TABLE` supports `ADD COLUMN` and `RENAME TO`; `UNIQUE`/`NOT NULL` constraints and `CREATE UNIQUE INDEX` are enforced; `VACUUM` rebuilds tables and indexes densely and shrinks the committed page count (engine `WriteTx.set_page_count`; checkpoint truncates the main file).

Done in M3 (cross-process shared mode):

- `Engine.open_shared` / `Db.open_shared` coordinate several processes through `<path>-lock` (whole-file `flock`) and `<path>-snaps` (64×24-byte snapshot registry): refresh/validate/append/checkpoint hold the exclusive lock briefly; active snapshots register in the sidecar instead of an in-process map.
- `Engine.begin_read`/`begin_write` now refresh the WAL index and fail on I/O errors; in shared mode a checkpoint is conservative and returns `.Busy` while any transaction in any process is active.

Done in M2 (minimal SQL layer):

- Slotted heap pages (16-byte header, 4-byte slots, cells packed downward from the page end), row cell codec (NULL, i64, UTF-8 text), catalog on page 0.
- SQL subset: `CREATE TABLE`, `INSERT` (optional column list), `UPDATE ... SET ... WHERE`, `DELETE FROM ... WHERE`, `SELECT * | cols ... WHERE ... AND ...`, case-insensitive keywords, `''` escapes, literals NULL/int/text.
- `Db.exec` auto-commit with conflict retry, SQL `BEGIN`/`COMMIT`/`ROLLBACK` session transactions stored on `Db`, and explicit `Db.begin_tx` / `SqlTx.exec` / `Db.commit_tx` / `Db.rollback_tx` handles; multi-row `INSERT ... VALUES (...), (...)`; `Db.exec_script` splits semicolon-separated scripts outside strings; a CLI (`sqlpp.main`) with SQL/script modes and an interactive REPL (`--repl` or TTY stdin) with `.tables/.schema/.dump/.backup/.restore/.checkpoint` dot commands prints TSV rows.

Not yet (see Roadmap):

- Joins/aggregates/GROUP BY/HAVING/DISTINCT/subqueries; TEXT index ranges; composite/table-level constraints (multi-column UNIQUE, CHECK, DEFAULT, FOREIGN KEY), `ALTER TABLE DROP/RENAME COLUMN`, `DROP ... IF EXISTS`.
- Cross-process writers beyond the coarse `<path>-lock` + WAL rescan (shared-memory index + byte-range locks + group commit), stale snapshot-slot cleanup, or internal thread synchronization.
- Row-level conflict resolution/merge on hot pages.
- Incremental checkpointing, WAL recycling beyond full reset, version/WAL GC for active snapshots, crash-injection/model-checked verification.

## Files and format

### Main file `<path>`

Raw pages, page `p` at byte offset `p * PAGE_SIZE` (`PAGE_SIZE = 4096`). It contains exactly the state materialized by the last checkpoint (`base_txid`, `base_pages` recorded in the WAL header). A commit can grow the page count, or shrink it when the transaction requested an explicit page count (`WriteTx.set_page_count`, used by `VACUUM`); checkpoint truncates the main file to the committed `page_count`. Pages between `base_pages` and a committed `page_count` that have no WAL version read as zero pages.

### WAL file `<path>-wal`

WAL v2 is a 64-byte header followed by records. All integers are little-endian.

Header (64 bytes):

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 8 | magic | ASCII `BLDWAL02` (little-endian u64 `0x3230_4c41_5744_4c42`) |
| 8 | 4 | version | `2` |
| 12 | 4 | page_size | `4096` |
| 16 | 8 | salt | generation counter, incremented on every checkpoint reset |
| 24 | 8 | base_txid | last transaction materialized into the main file |
| 32 | 8 | base_pages | page count materialized into the main file |
| 40 | 4 | header_crc | CRC-32 of bytes 0..40 |
| 44 | 20 | reserved | zeros |

Record header (32 bytes), followed by `payload_len` payload bytes:

| Offset | Size | Field | Meaning |
|---|---|---|---|
| 0 | 4 | record_magic | ASCII `REC1` (u32 `0x3143_4552`) |
| 4 | 1 | kind | `1` = page record, `2` = commit record |
| 5 | 3 | reserved | zeros |
| 8 | 8 | txid | committing transaction id |
| 16 | 8 | page_no | page number for `KIND_PAGE`; committed page count for `KIND_COMMIT` (may shrink below the previous count) |
| 24 | 4 | payload_len | `4096` for page records, `0` for commit records |
| 28 | 4 | crc | CRC-32 of header bytes 0..28 followed by the payload |

A transaction's records are appended contiguously in one write: all page records for its dirty pages (each carrying the full page), then one commit record with the final page count. The commit record is the commit point. A shrinking transaction (`VACUUM`) may carry page frames whose page id is `>= page_no`; they stay in the WAL for older snapshots and conflict validation but are invisible to new snapshots (which see `page_no` pages), and are dropped when the checkpoint truncates the file.

## Transactions and concurrency

State in memory (`Engine`):

- `versions: Map<page, Vec<Version{txid, wal_offset}>>`, each page's versions ascending by txid.
- `sizes: Vec<SizeMark{txid, pages}>`, page count after each commit.
- `active: Map<handle, snapshot_txid>` for every open reader and writer (snapshots pin the WAL).
- `last_txid`, `page_count`, `base_txid`, `base_pages`, `wal_end`.

### Begin

- `begin_read` / `begin_write` capture `snapshot = last_txid` and register an active snapshot.
- A writer owns a private `dirty: Map<page, [u8; 4096]>`, `max_page`, a `reads` set, its isolation mode, and an optional `trim_pages` final page count (`WriteTx.set_page_count`).

### Execution

- `WriteTx.read` returns its own dirty page if present, else resolves `Engine.read_page(snapshot, page)`; records the page in the read set.
- `WriteTx.write` only buffers the page in memory (validates 4096 bytes). Nothing touches the WAL or main file while the transaction runs, which is what lets several writers execute concurrently.

### Commit (`Engine.commit`)

1. **Validate**: for every dirty page, conflict if `latest_txid(page) > snapshot`. For `.Serializable`, also conflict if a read page not in the write set has `latest_txid(page) > snapshot`. Snapshot isolation = write-write validation only.
2. On conflict: unregister the snapshot and return `.Conflict`; no txid is assigned and nothing is written. The caller retries on a fresh snapshot.
3. Assign `txid = last_txid + 1` and compute `new_pages`: `trim_pages` when explicitly set, otherwise `max(page_count, tx.max_page)`. Dirty frames beyond `new_pages` are still written (and validated) for older snapshots/conflict detection.
4. Encode all page records plus the commit record into one buffer and append at `wal_end` with one `write_at`, then sync (`std.sys.Fs.sync(..., .Stable)`). If append/sync fails: best-effort truncate back to `wal_end`, return `Error.Io`; reopen before trusting the outcome.
5. Publish in memory: add versions, push the size mark, advance `last_txid`, `page_count`, `wal_end`. Note `wal_end` and versions are updated only after the write and sync succeed.

Conflict granularity is per page: writers on disjoint pages all commit, while two writers that touch the same page serialize (first committer wins). This is deliberate for M1; row-level merge is on the roadmap.

### Isolation levels

- `.Snapshot`: snapshot isolation with first-committer-wins on write sets (allows read-write skew).
- `.Serializable`: additionally validates the read set against commits after the snapshot, aborting on read-write conflicts.

## Snapshot reads

`Engine.read_page(snapshot, page)`:

1. Fail `.StaleSnapshot` if `snapshot < base_txid`; fail `.NotFound` if `page >= pages_at(snapshot)`.
2. Search the page's version list for the newest version with `txid <= snapshot`; if found, read the 4096-byte payload from the WAL at its offset.
3. Else, if `page < base_pages`, read the page from the main file.
4. Else return a zero page (a page grown but never written).

`pages_at(snapshot)` is the last size mark with `txid <= snapshot`, else `base_pages`.

## Recovery (`Engine.open` → `init_engine`)

- Empty WAL (0 bytes): initialize the header with `salt = 1`, `base_txid = 0`, `base_pages = main_file_pages`, sync it; `wal_end = 64`.
- Non-empty WAL: validate header length/magic/version/page size/CRC and `base_pages <= main_pages`, else fail `.Corrupt`.
- Scan records from offset 64:
  - Require a complete 32-byte header with valid magic, a known kind, exact payload length (`4096` for page, `0` for commit), full payload bytes, and matching record CRC; otherwise stop scanning (torn tail).
  - Accumulate page frames of one txid (a page frame with txid `<= last_txid` or a commit record with txid `<= last_txid` is `.Corrupt`; a txid change before the commit record ends the scan as a torn tail).
  - A commit record with txid `> last_txid` and matching pending frames applies all pending page versions, records its size mark (`page_no`, which may be smaller than the previous `page_count` after `VACUUM`), advances `last_txid`/`page_count`, and moves `committed_end` to the end of that commit record.
- If bytes remain after the last committed record (torn header/payload, bad CRC, uncommitted page frames, garbage), truncate the WAL to `committed_end` and sync.

Crash-safety argument: records are self-checking and applied only through a valid commit record, so a crash during append leaves an incomplete or uncommitted tail that recovery cuts; a torn page payload before a commit record invalidates the scan before the commit record can be reached.

## Checkpoint (`Engine.checkpoint`)

The oldest active snapshot is the horizon. If any active snapshot (reader or writer) is `< last_txid`, return `.Busy` without touching files. Otherwise:

1. For every page `< page_count` with at least one WAL version, read its latest committed version and write it to the main file at `page * PAGE_SIZE` (frames beyond `page_count` left by a shrinking transaction are skipped).
2. Truncate the main file to `page_count * PAGE_SIZE` (fills gaps/new pages with zeros and drops tail pages after `VACUUM`) and sync it (`Stable`).
3. Write a fresh WAL header with `salt + 1`, `base_txid = last_txid`, `base_pages = page_count`, truncate the WAL to 64 bytes, and sync it.
4. Clear in-memory versions/sizes and reset `wal_end = 64`, `base_txid`, `base_pages`.

Ordering makes a crash between steps safe: if it happens before the WAL reset, the old WAL still holds all versions up to `last_txid` and replay idempotently overwrites main pages; if after, the main file already holds the complete state.

## M2 SQL layer

Pages are opaque to the engine; the SQL layer gives them meaning:

- **Page 0 — catalog.** In M2 this was `CAT1`; M4 replaced it with `CAT5` (magic, table count, freelist head, then per table: name, root page, `pk_col`, column count, columns with `Int`/`Text` kind + constraint flags byte, then index count and per index: name, table name, column ordinal, root page + unique/auto flags byte), zero-padded to 4096 bytes. `SELECT` only reads it; DDL/root changes and freelist updates rewrite page 0.
- **Table pages — slotted heap (M2; superseded by B+tree in M4).** `storage.blood` keeps the slotted page helpers and tests; SQL tables now use the B+tree described in the M4 section.
- **Row cells.** Tagged fields: `0` NULL, `1` followed by little-endian i64, `2` followed by u32 byte length and UTF-8 bytes.
- **Page allocation (M4d).** Page 0 is reserved for the catalog; data pages start at 1. `btree_alloc_page` first pops the catalog freelist head (reading the `FREE` page's next pointer and rewriting the catalog free head) and otherwise takes `max(snapshot_page_count, highest_written_page + 1)`. Allocation from the freelist or extension that requires a root-split catalog rewrite dirties page 0, so overlapping allocations conflict optimistically. Freed pages are stamped with `FREE` magic + next pointer and pushed onto the freelist; writing the freed page and catalog head makes concurrent writers touching that page conflict instead of resurrecting stale references.
- **SQL execution.** `exec_stmt` loads the catalog through the transaction (so DDL/DML/rows of the same transaction are visible to it), then dispatches:
  - `CREATE TABLE`: rejects duplicates, allocates the root page, writes the empty root page and the updated catalog page.
  - `INSERT`: resolves the target columns (full row or named subset), type-checks each value against the column kind (NULL always allowed), encodes the row and appends it to the table's last page with room; if none has room, it allocates a new page, links it from the previous last page, and writes both.
  - `SELECT`: validates output and predicate columns, walks the chain, decodes each cell, applies all predicates with AND, and projects the requested columns. NULL cells never satisfy a predicate. Int comparisons are numeric; text comparisons use `std.text.cmp`.
  - `UPDATE`: resolves set and predicate columns, type-checks assigned values, walks the chain and rebuilds each page that has matching rows from a fresh slotted page with the same `next_page`; matching rows get the new values, other rows are re-encoded in order. Unmatched pages are not rewritten. Page free space is not reclaimed, and an updated row that no longer fits its page fails with `Error.Sql`.
  - `DELETE`: rebuilds each affected page keeping only non-matching rows, counted in `ExecResult.Changed { affected }`; empty pages stay in the chain for now.
- **Transactions and retries.** Without an active session transaction, `Db.exec` runs each statement in a fresh `WriteTx`; SELECT rolls the (empty) transaction back, writes commit and retry up to 16 times on `.Conflict`. `Stmt.Begin`/`Commit`/`Rollback` manage `Db.session: Option<WriteTx>`: `BEGIN` begins a `.Snapshot` writer, normal statements execute through `exec_session_stmt` on that same transaction (seeing own writes), `COMMIT` calls `Engine.commit` and clears the session (returning `Error.Sql` on `.Conflict` after the transaction is consumed), and `ROLLBACK` releases it. Nested `BEGIN`, commit/rollback without an active transaction, and transaction-control keywords inside an explicit `SqlTx.exec` fail `Error.Sql`. `Db.close` rolls back a pending session transaction before closing descriptors. Explicit `Db.begin_tx` handles stay separate from the session slot and let callers inspect `.Conflict` themselves.

## M3 shared mode (cross-process)

Sidecars beside `<path>` and `<path>-wal`:

- `<path>-lock`: empty file used only for advisory whole-file `flock`. Shared engines take an exclusive lock for the short critical sections: refreshing the WAL index, validating/appending a commit, registering/releasing snapshots (nested `<path>-snaps` lock), and checkpointing. Tests show two engines with separate descriptors behave like two processes because `flock` locks belong to the open file description.
- `<path>-snaps`: 1536 bytes = 64 slots × 24 bytes (`u32 active`, `u32 reserved`, `u64 txid`, `u64 token`). `snap_register` takes the first free slot under the registry's exclusive `flock`; `snap_release` clears it if the token still matches (best effort, so rollback/end_read do not fail a transaction); `snap_any_active` scans for any occupied slot.

Engine changes:

- `Engine` carries `shared`, `lock_raw`, `snaps_raw`; `ReadTx`/`WriteTx` carry `snap_slot`/`snap_token` in addition to the in-process handle.
- `refresh_locked`: re-reads the 64-byte WAL header. If `salt`/`base_txid`/`base_pages` differ from the cached header, another process checkpointed: reset `last_txid`/`page_count`/versions/sizes to the new base and scan the WAL from offset 64. Otherwise if the WAL file grew past `wal_end`, scan only the new records from `wal_end` (appending their versions/sizes so the index catches up). If the file shrank without a header change, fail `.Corrupt`. Extracted `scan_wal_from` is shared with recovery.
- `begin_read`/`begin_write` (shared): take `<path>-lock`, refresh, register a snapshot slot at the refreshed `last_txid`, release the lock.
- `commit` (shared): take `<path>-lock`, refresh, validate and append via `publish_tx`, release the snapshot slot (also on failure), release the lock. Because validation runs against the refreshed index, commits by other processes are seen; disjoint write sets succeed, overlapping pages produce `.Conflict`.
- `checkpoint` (shared): take `<path>-lock`, refresh, return `.Busy` if `snap_any_active` (any active transaction in any process, even at the latest snapshot), else materialize and reset the WAL as in M1. Idle engines with stale indexes detect the salt change on their next transaction and rebuild from the new header/main file.
- `end_read`/`rollback` (shared): release the snapshot slot with `snap_release`.

Limits of this mode: no stale-slot cleanup after a process crashes while holding a snapshot (a crashed holder can keep checkpoints `.Busy`), at most 64 concurrent transactions across processes, refresh cost is O(new WAL records) per transaction, no group commit yet, and one Engine handle is not safe for concurrent threads without external synchronization.

## M4 B+tree tables

File `btree.blood`. Pages are either leaves (`type=1`) or internal nodes (`type=2`) with a 16-byte header (`type`, `u16 sep_count` at offset 2, `u64 rightmost_child` at offset 8).

- **Leaf**: entries sorted ascending by `u64 key`: `u64 key`, `u32 value_len`, value bytes, packed after offset 16; count at offset 2. A leaf needing > 4096 bytes splits at `len/2`: left stays in the original page, right is a freshly allocated page, and the first key of the right leaf becomes the separator returned to the parent. Inserting a duplicate key fails `Error.Sql`.
- **Internal**: up to `MAX_INTERNAL_KEYS = 16` prototype separators stored as fixed 16-byte `(u64 sep, u64 left_child)` entries after offset 16, plus `rightmost_child`. Invariant: every key in `left_child` is `< sep`, and the next child's keys are `>= sep`. Search descends to the first `left_child` whose `sep > key`, else `rightmost_child`. When a child splits at index `at`, the parent inserts `(sp.sep, old_child)` at `at` and replaces the old entry's child (or its rightmost) with `sp.right`; if the parent exceeds 16 separators it splits at `len/2`, promoting that middle separator and returning a new `SplitInfo` upward. A root split allocates a new root internal page with one entry `(sep, old_root)` and rightmost `sp.right`, and the SQL layer updates the catalog root.
- **Delete / merge**: `btree_delete` finds the leaf, removes the key (or returns `removed=false`), then walks back up. An internal node whose child was replaced (collapsed) updates its pointer and frees the old child page. A leaf that is empty or under half a page merges with its right sibling when their combined entries fit one page (else with its left sibling, if it is a leaf), keeping the left page, freeing the right page, and transferring the right child's upper separator to the survivor; a rightmost child merges into its left sibling and becomes the new rightmost. If a node's entries become empty it collapses to its `rightmost` child (returned to the parent as a replacement); the root collapses to that child and frees the old root page. Root leaf stays as a single empty leaf when the last key is deleted. Because bulk-built trees collapse internal nodes to leaves, trees can become heterogeneous in depth; lookups/scans/inserts still work, and leaf merges only combine with leaf siblings. Separators may become stale lower bounds after deleting a subtree minimum, which remains valid (`max(left) < sep <= min(right)`).
- **Overflow pages**: leaf entries store inline values up to `INLINE_MAX = 1024` bytes (`u32 raw_len = len`, payload = bytes). Larger values are written to a chain of `NODE`-independent overflow pages: 16-byte header (`u32 magic = "OVR1"`, `u32 chunk_len`, `u64 next_page` where `NONE_PAGE` ends the chain), payload bytes from offset 16 up to 4080 per page. The leaf entry stores `raw_len = OVERFLOW_BIT | 12` and a 12-byte payload (`u64 head_page`, `u32 total_len`). Internal operations encode/decode a raw `StoredEntry` representation so splitting/merging leaves moves overflow pointers without copying payloads; `btree_get`/`scan`/`collect` materialize logical values on demand by following and validating chains (magic, chunk length, total length, cycle guard), while key-only operations (`max_key`, range pruning, leaf size checks) never read overflow pages. `btree_insert`/`btree_put` allocate chains via `btree_alloc_page` (freelist first, reserving each allocated page immediately), `btree_delete`/replacement free old chains page-by-page onto the freelist (stamping `FREE` and updating the catalog head, so conflicts are validated), and values > `i32::MAX` bytes fail `Error.Sql`. Index rowid lists use the same mechanism automatically when they exceed 1024 bytes and shrink back inline when they fit.
- **Bulk build**: `btree_bulk_build(entries, start_page)` packs sorted entries greedily into leaves of up to 4096 bytes (stored footprint: inline `12 + len`, overflow `24`; one empty leaf for an empty table), allocates overflow chains for large values at sequential page ids using `store_value_seq` (no catalog/freelist access), then builds internal levels bottom-up in `O(log_17 leaves)` levels, distributing children evenly into groups of at most 17 (16 separators + rightmost) and assigning sequential page ids. It returns `{ root, next_page }` covering leaves, overflow pages, and internal nodes.
- **Lookups/scans**: `btree_get` walks one path to a leaf, linearly checks stored entries, and materializes only the matching value's overflow chain; `btree_collect` recursively walks all leaves in order materializing each entry; `btree_scan_range(KeyBounds{has_lo, lo, has_hi, hi})` walks only subtrees that can intersect the inclusive range (skips a child when its separator `<= lo`, skips children whose lower separator `> hi`, stops once a separator exceeds `hi`, filters stored keys before materializing selected values); `btree_max_key` walks from the rightmost child leftward to the first non-empty leaf (only a root leaf can be empty after deletes) and reads stored keys without resolving overflow.
- **Rowid mapping**: `btree_key_of_rowid(n) = n.to_u64() ^ 0x8000_0000_0000_0000` so unsigned key order equals signed rowid order; `btree_rowid_of_key` reverses it.

SQL integration (`db.blood`, `storage.blood`, `sql.blood`):

- Catalog format `CAT5`: magic `CAT5`, table count, `free_head` (`NONE_PAGE = 2^64-1` when empty), then each `TableInfo` (`name`, `root`, `pk_col` with `NO_PK` for a hidden rowid, columns with `name`, kind, `not_null`, `unique`), then `u32` index count and each `IndexInfo` (`name`, `table` name, `col` ordinal, `root`, `unique`, `auto`). `ColSpec` carries `primary`, `not_null`, `unique`; `CREATE TABLE` accepts at most one `INTEGER PRIMARY KEY` (integer only), rejects duplicate column names, and creates an internal `auto` unique index (`_auto_<table>_<col>`, suffixed if needed) for each non-PK `UNIQUE` column. `catalog_free_head`/`catalog_set_free_head` patch just the head field in place so B-tree allocation/free does not decode/rewrite the table list/index metadata. `storage.blood` also encodes index entry payloads as sorted little-endian `u64` rowid keys (`encode_rowid_list`/`decode_rowid_list`, 8 bytes each).
- `CREATE [UNIQUE] INDEX` (`Stmt.CreateIndex { unique }`): rejects duplicate index names, resolves the table/column, scans existing table rows sorted by key; for UNIQUE it first pre-scans non-NULL values and fails `Error.Sql` on duplicates (comparing actual values, not just hashes); then allocates an empty index root, upserts each non-NULL row's index key -> rowid list, reloads page 0 (preserving latest freelist head) and appends `IndexInfo { unique, auto: false }` metadata.
- **Constraint enforcement**: `NOT NULL` is checked after rowid auto-assignment (so `INTEGER PRIMARY KEY NOT NULL` still auto-assigns NULL) in `check_not_null_rows`; both NOT NULL and UNIQUE checks run for every row of a multi-row `INSERT` and every new row of an `UPDATE` before mutation (`check_unique_rows`). `index_conflicts` tests a candidate value against the unique index key entry: Int keys are checked for any remaining rowid, Text keys fetch existing rows and compare actual text so FNV collisions between distinct strings do not false-conflict; `old_ids` excludes rowids being replaced by the current UPDATE. `add_row_indexes` rechecks unique constraints defensively before inserting index entries (NULL values are never indexed so multiple NULLs are allowed).
- Secondary index layout: one B+tree per index. Key = indexed column value encoding: `INTEGER` uses `btree_key_of_rowid(n)` (order-preserving signed comparisons); `TEXT` uses FNV-1a 64 (`index_text_hash`) for equality lookups only. Value = sorted rowid-key list (repeated value duplicates share one tree key); lists larger than 1024 bytes overflow transparently through `btree_put`/`btree_get`. NULL values are omitted. `btree_put` inserts a key or replaces its value (splitting on growth and freeing the old overflow chain) so index list updates reuse the B-tree; empty lists delete the key via `btree_delete`. `INSERT` maintains indexes after inserting the table row; `DELETE` removes index entries before deleting each table row; `UPDATE` removes indexes/table rows for all matches then inserts new rows/entries. Roots of table/index trees are tracked in the in-memory `Catalog`; when any root changed, `write_catalog_roots` reloads page 0 (taking its latest freelist head) and writes back the updated roots.
- Query planning (`candidate_entries`): try the `INTEGER PRIMARY KEY` range first; otherwise iterate catalog indexes for the table and use the first usable one: an Int index uses `key_range` point/range scans on index keys (duplicate rows come from rowid lists), a Text index uses the hash key for `= '...'` predicates (contradictory/type-mismatched equality returns empty). Fetched rowids are sorted/deduplicated and looked up in the table tree so results stay in table key order; the full AND predicate filter is applied to every fetched row, so hash collisions or broad index ranges cannot return wrong rows. Unusable predicates (e.g., `!=` only, TEXT ranges) fall back to walking the table B-tree.
- `CREATE TABLE` allocates its root plus any internal unique-index roots, writes empty leaves, reloads page 0 (preserving freelist head) and appends the `TableInfo` and auto `IndexInfo`s; duplicate column names and multiple/non-integer primary keys are rejected. `INSERT` accepts one or more `VALUES` rows: it resolves the column map once, builds/validates every row (column count, type), auto-assigns rowids (continuing from current max+1 and advancing past explicit keys in the statement), preflights duplicate keys/NOT NULL/UNIQUE among the rows and against existing data before mutating anything; then it inserts each row with `btree_insert`, maintains secondary indexes and tracks table/index roots in the catalog, writing page 0 roots once if any root changed. `ExecResult.Changed { affected }` is the row count.
- `DROP INDEX name`: rejects missing/auto indexes, frees the index B-tree plus all overflow chains via `btree_free_tree` (pages pushed onto the freelist), reloads page 0 to keep the latest `free_head`, removes the `IndexInfo` and rewrites the catalog.
- `DROP TABLE name`: frees every index tree belonging to the table and the table tree/overflow chains with `btree_free_tree`, reloads page 0, removes the table and its index metadata, and rewrites the catalog; table/index names become reusable and freed pages are reused by later allocations (or compacted away by `VACUUM`).
- `ALTER TABLE name RENAME TO new_name`: validates the table and target-name uniqueness, updates the table name and every index `table` reference on a fresh page 0, and rewrites the catalog.
- `ALTER TABLE name ADD COLUMN col type`: validates duplicate columns, collects all existing rows (materializing overflow), decodes each, appends `Value.Null`, re-encodes, deletes old table keys and reinserts new cells with the same keys (freeing/reusing overflow pages; secondary indexes remain valid because rowids and indexed column ordinals are unchanged), then reloads page 0, updates the table root and appends a nullable `Column`, and rewrites the catalog. Existing rows' new column reads as NULL; new inserts must include it (or use a named column list).
- **Transaction control parsing.** `BEGIN`, `COMMIT`, `ROLLBACK` (each optionally followed by `TRANSACTION`) parse to `Stmt.Begin`/`Commit`/`Rollback`. `Db.exec` intercepts them before the normal statement path; `SqlTx.exec` rejects them because the handle itself already represents an explicit transaction. Errors from a normal statement inside a session transaction propagate while leaving the session transaction active (so the caller can `ROLLBACK`), and the CLI's `Db.close` rolls it back.
- **WHERE expressions**: parser builds a flat `Where { nodes: Vec<ExprNode>, root: Option<u64> }` tree (node ids index `nodes`) with precedence `OR` < `AND` < unary `NOT` and parentheses. `ExprNode` variants: `Pred` comparison (`=`, `!=`/`<>`, `<`, `<=`, `>`, `>=`), `IsNull`, `In { values, not }`, `Between { low, high, not }`, `Like { pattern, not }`, `And`, `Or`, `Not`. `resolve_where_cols` resolves every column reference to an ordinal map upfront (missing columns fail even on empty tables). Evaluation is three-valued (`Tri { T, F, U }`) with `tri_and`/`tri_or`/`tri_not`; NULL comparisons are `U` (never TRUE), `IN`/`NOT IN` implement NULL-list semantics, `BETWEEN` is `tri_and(>= low, <= high)`, and `LIKE` is byte-wise ASCII-case-insensitive matching with `%`/`_` backtracking (non-text cell false, NULL unknown). `row_matches_where` accepts only `.T`.
- **Planner + SELECT**: `conjunct_preds` extracts only comparison `Pred` nodes reachable through top-level `AND` nodes (ignoring OR/NOT/other forms) so unsafe pruning never happens; `candidate_entries` runs the same IPK/index selection with those conjuncts: `key_range` derives an inclusive key range from predicates on an integer column (`=` tightens both bounds, `>=`/`>` lower, `<=`/`<` upper, `>` at key `u64::MAX` or `<` at key `0` marks the range empty, non-integer/NULL comparisons mark it empty, `!=` does not narrow); a point (`lo == hi`) uses `btree_get`, any narrow uses `btree_scan_range`, else the first usable secondary index, else `btree_collect`. Every candidate row is decoded and checked by the full WHERE expression, then ORDER BY/LIMIT/OFFSET are applied: `ORDER BY` resolves each term to a table column ordinal, sorts full matched rows with a stable comparator (`cmp_value_sql`: NULLs are smallest, then Int numeric, Int < Text, Text lexicographic; DESC reverses the comparison, so NULLs are last), then OFFSET/LIMIT slice the sorted rows before projecting selected columns. Without ORDER BY rows stay in table key order. `LIMIT 0` yields no rows; huge OFFSET/LIMIT clamp safely; negative LIMIT/OFFSET and OFFSET without LIMIT fail parsing.
- `UPDATE`: resolves set/predicate columns and type-checks values, collects matching rows via `candidate_entries`, clones and applies assignments to build new rows/keys (rejects NULL/type-mismatched `INTEGER PRIMARY KEY` values), preflights primary-key collisions (duplicate among new keys or against existing rows not being moved) before mutating anything, then removes old index entries and table rows for all matches and reinserts new rows (with their new rowid keys) and new index entries. This supports moving rows to a new `INTEGER PRIMARY KEY`, keeps duplicate index groups and hidden-rowid tables consistent, and rewrites catalog roots once if any table/index root changed. Errors during an explicit transaction can still leave earlier buffered changes in that transaction for the caller to roll back.
- `DELETE`: uses `candidate_entries` (the same IPK/index fast paths as `SELECT`) to find matching rows, removes their secondary index entries, then calls `btree_delete` for each key and tracks table/index roots; if any root changed, `write_catalog_roots` reloads page 0 to preserve freelist changes and writes the updated roots. Non-matching rows and untouched leaves stay as-is.
- `VACUUM` (`Stmt.Vacuum`, auto-commit/retry like any write): collects all table and index entries as logical values (resolving overflow) before any mutation, calls `btree_bulk_build` starting at page 1 to lay all table trees then all index trees sequentially including newly compact overflow chains, rewrites catalog page 0 with the new table/index roots and `free_head = NONE_PAGE`, dirties every old page beyond the compact layout with a zero page (so concurrent writers on pre-vacuum pages conflict even though those pages are being truncated; old overflow pages within the layout are overwritten too), and calls `WriteTx.set_page_count(next_id)`. Data and indexes are preserved; logical `committed_pages` shrinks; `Db.checkpoint()` (or `Engine.checkpoint`) truncates the main file and drops tail WAL frames. Old snapshots still see their pre-vacuum versions/page count because WAL version selection is by txid and `pages_at(snapshot)` uses the snapshot's size mark.
- **Limits**: values larger than `i32::MAX` bytes are rejected; the prototype threshold is fixed (`INLINE_MAX = 1024`, overflow chunk 4080 bytes) with no per-value locality tuning; overflow chains are read eagerly by `get`/`scan`/`collect` (no streaming); leaf split splits by entry count rather than byte size (extreme mixes of near-1024-byte and tiny entries can make one half exceed a page and fail with `Error.Sql`); low prototype fanout (16 keys per internal page); TEXT indexes are equality-only FNV hashes (TEXT ranges/ordering do not use them), NULLs are not indexed and UNIQUE allows multiple NULLs; unique indexes are single-column (column `UNIQUE` creates an auto index, `CREATE UNIQUE INDEX` is one column; no composite/table-level or CHECK/DEFAULT/FOREIGN KEY constraints); `CREATE TABLE` supports column-level constraints only; `DROP TABLE`/`DROP INDEX` lack `IF EXISTS`; `ALTER TABLE` supports only `ADD COLUMN` (nullable, no constraints) and `RENAME TO` (not `DROP COLUMN`/`RENAME COLUMN`); query language has no joins, aggregates/GROUP BY/HAVING, DISTINCT or subqueries; WHERE operands are columns compared to literals only (no column-to-column comparisons, arithmetic/functions), IN lists are literals only, LIKE is byte-wise ASCII-case-insensitive with no ESCAPE clause, `ORDER BY` accepts table column names only (no expressions/ordinals/aliases), LIMIT/OFFSET accept non-negative integer literals only and OFFSET requires LIMIT, and SELECT without ORDER BY does not guarantee a custom order; the planner picks the first usable index from top-level AND comparison conjuncts only (OR/NOT/IN/BETWEEN/LIKE fall back to a table scan) with no cost model or predicate intersection; `UPDATE` deletes and re-inserts every matched row (no in-place leaf update); not-NULL/unique preflight runs before mutations but an error late in an explicit session transaction can still leave earlier changes in that session for the caller to roll back; B-tree internal nodes only collapse when unary (no proactive internal redistribution), leaf merges need combined entries to fit one page; `VACUUM` rewrites the whole database and conflicts with any concurrent writer that touched a pre-vacuum page; allocator/freelist updates serialize on catalog page 0; catalog capacity limits total table+index metadata bytes.

## CLI and dot commands

`main.blood` selects one of three modes: SQL arguments (`sqlpp db "sql..."`), non-interactive stdin script (when no SQL argument and stdin is not a TTY), or the interactive REPL (when no SQL argument and stdin is a TTY, or `--repl db-path`). `--help`/`-h` prints usage and a dot-command summary. The SQL/script modes print `format_result` output and exit 1 on error; the REPL prints errors and keeps running.

REPL loop details:

- Prompts `sqlpp> ` (empty SQL buffer) or `   ...> ` (continuation), reads chunks from `std.sys.Stdio.read_in`, splits bytes on `\n` using a `Bytes` line accumulator, and converts each line with `from_utf8_lossy`.
- A line starting with `.` is handled as a dot command only when the SQL buffer is empty. SQL lines are appended to the buffer; when the trimmed input line ends with `;`, the whole buffer runs through `db.exec_script` and clears (so multi-line statements accumulate and all parse-time quote/comment rules still apply to the buffer). Remaining buffer on EOF is executed if non-empty. SQL errors inside the REPL leave an active session transaction active for the user to `ROLLBACK`.
- `.quit`/`.exit` returns `.Quit`; `Db.close` rolls back any active session transaction.

`Db` stores its open `path` and exposes dot-command helpers in `db.blood` (`DotResult`, `Db.dot_command`, `Db.table_names`, `Db.schema_sql`, `Db.schema_sql_for`, `Db.dump_sql`, `Db.backup_to`, `Db.restore_from`, `Db.in_transaction`):

- Metadata reads (`table_names`, `schema_sql_for`) run inside the active SQL-session `WriteTx` when present (so uncommitted DDL is visible), otherwise on a temporary `.Snapshot` transaction that is rolled back.
- `render_schema` emits `CREATE TABLE` with inline `PRIMARY KEY`/`NOT NULL`/`UNIQUE` matching the catalog, plus explicit `CREATE [UNIQUE] INDEX` statements; `auto` unique indexes are omitted because `UNIQUE` columns recreate them. Table column names for indexes come from catalog ordinals.
- `dump_sql` wraps schema + `INSERT INTO table VALUES (...);` rows (collected in table key order) in `BEGIN TRANSACTION;`/`COMMIT;`, quoting strings with doubled `''` and rendering NULL/ints; it runs on the active session transaction or a temporary snapshot so the dump is consistent. `.dump FILE` writes the returned string via `std.sys.Fs.write`.
- `.backup FILE`: rejects when `Db.in_transaction`, calls `Db.checkpoint` (fails `Error.Sql` if `.Busy` because another transaction is active), then copies the main database file (`db.path`) to `FILE` with `std.sys.Fs.copy_file`, producing a valid binary Sqlite++ database (page 0 starts with `CAT5` magic).
- `.restore FILE`: rejects when `Db.in_transaction` or restoring from `db.path`; reads the file and detects a binary backup by the first 4 bytes (`CAT5`). A binary backup is opened with `Db.open`, converted to SQL with `Db.dump_sql`, and closed; a text file is decoded as UTF-8 SQL (`Malformed` -> `Error.Sql`). Existing tables are enumerated via `Db.table_names` and dropped with `DROP TABLE`, then the recovered script runs with `Db.exec_script`. Restore is logical (not raw page replacement) and uses each step's auto-commit, so it is not atomic if the script fails midway.
- `.checkpoint` calls `Db.checkpoint` and reports done/busy; `.help` returns the static command summary; unknown/malformed commands fail `Error.Sql` (the REPL prints the message).

Limits of the CLI/REPL: no line editing/history/completion or colored prompts; dot commands are not recognized in non-interactive script/SQL-argument modes; REPL statement termination checks whether the trimmed line ends with `;` rather than scanning semicolons inside the accumulated line (use script mode for complex quoting/multi-statement lines); no `.read`/`.import`/`.output`/`.open`; restore opens binary backups as databases which creates a `<backup>-wal` sidecar and dumps/reloads through SQL rather than replacing pages; `.dump` materializes large overflow values into text and has no short-lived snapshot guarantee against other processes during the multi-row read except via WAL snapshot isolation.

## Testing

`engine_tests.blood` covers:

- commit, page growth with zero-filled gaps, checkpoint, close/reopen recovery;
- explicit `WriteTx.set_page_count` shrinking committed pages, keeping older snapshots readable, checkpoint cutting the main file, and WAL-only recovery of a shrink;
- two writers on disjoint pages committing from the same snapshot;
- same-page conflict: first wins, second gets `.Conflict`, no txid consumed, retry succeeds;
- old snapshot still readable after a later commit; checkpoint `.Busy` while it is pinned, succeeds after release; reader at the checkpointed snapshot still reads;
- `.Serializable` aborting on read-write conflict while `.Snapshot` commits;
- recovery cutting a valid-but-uncommitted page frame plus trailing garbage, and cutting a torn partial page record at the WAL tail.

`storage_tests.blood` covers row encode/decode (NULL, negative ints, text, truncated cells), slotted page insert/read/full behaviour, `CAT5` catalog round-trips with column constraint flags, index unique/auto metadata and freelist head patching, rowid-list codec round-trips, and free-page codec validation.

`btree_tests.blood` covers B+tree ordering, point lookups, duplicate rejection, ~400-entry bulk insert forcing leaf and internal splits, `btree_put` replacement/split growth, max-key lookup, range-scan bounds/pruning, persistence across close/reopen, deletion merging leaves and collapsing internal roots onto the freelist, freelist reuse without file growth, emptying/reusing a tree, compact bulk building with asserted sequential page counts, mass deletion across a multi-level bulk tree (mixed-depth collapse), and overflow chains (12000/5000-byte values across close/reopen, replace/delete with overflow freeing and page reuse, corruption detection, and sequential bulk-build overflow layout with deletion). `sql_tests.blood` additionally covers `INTEGER PRIMARY KEY` ordering, duplicate rejection, NULL auto-rowid, hidden rowids on tables without a primary key, 160 inserts with 500-byte values through one explicit transaction forcing B-tree splits, `INTEGER PRIMARY KEY` point/range fast paths including negative rowids, empty/NULL/text bounds and the `i64::MAX` upper boundary, SQL DELETE leaf merges/freelist reuse, `VACUUM` compaction/logical shrink/main-file truncation after checkpoint/reopen, VACUUM conflict against a concurrent writer on old pages, VACUUM on empty tables plus DELETE-all rowid reset, SQL `BEGIN`/`COMMIT`/`ROLLBACK` sessions (own-write visibility, rollback, nested-BEGIN/no-tx errors, COMMIT conflict clearing, close-rollback, script transactions), multi-row `INSERT` (named columns, auto/explicit rowids, duplicate/type atomic rejection, index maintenance), `UNIQUE`/`NOT NULL` column constraints (auto indexes, NULL semantics, multi-row/update atomic preflight, auto-index drop refusal), `CREATE UNIQUE INDEX`/`DROP INDEX`/`DROP TABLE` (validation, unique maintenance, constraint removal, page/overflow reuse and name reuse), `ALTER TABLE ADD COLUMN`/`RENAME TO` (overflow row rewrite, NULL backfill, index preservation, duplicate/missing errors), secondary indexes on INT and TEXT (equality/range/duplicates/NULLs/type mismatches/hash lookups), index maintenance under INSERT/UPDATE/DELETE, CREATE INDEX backfill with duplicate groups and bulk index splits/merges, VACUUM rebuilding indexes and persistence after checkpoint/reopen, UPDATE of INTEGER PRIMARY KEY moving rows through indexes with duplicate/NULL/multi-row collision rejection, rich WHERE expressions (OR/AND precedence, parens, tri-state NOT/NULL semantics, IS [NOT] NULL, IN/NOT IN with NULLs, BETWEEN/NOT BETWEEN with negative bounds, case-insensitive LIKE `%`/`_` and NOT LIKE, combined index fast paths, UPDATE/DELETE predicates), ORDER BY ASC/DESC/multi-column/non-selected columns/NULL ordering/stability, LIMIT/OFFSET combinations and parser errors, SQL rows up to 20000 bytes overflowing through CRUD/index predicates/VACUUM/checkpoint/reopen, and a 520-row duplicate index list overflowing to a 2-page chain, shrinking inline on mass delete, regrowing via page reuse, and draining on DELETE-all.

`shared_tests.blood` covers two `Engine.open_shared`/`Db.open_shared` handles on one path: disjoint page commits refreshing each other, same-page conflict after WAL refresh with successful retry, snapshot isolation across handles, conservative checkpoint `.Busy` with active snapshots and recovery after another handle's checkpoint (salt change), and SQL transactions on two shared `Db` handles.

`cli_tests.blood` covers the dot-command helpers without stdio: `.tables` sorted output and uncommitted-DDL visibility inside a session transaction, `.schema` rendering constraints/explicit indexes while omitting auto indexes and `.schema TABLE` filtering, `.dump` transactional SQL with escaped quotes/NULLs/overflow text, `.dump FILE`, `.checkpoint`, `.help`/`.quit`/unknown-command errors, backup transaction guards, binary `.backup` (`CAT5` header), and `.restore` from both SQL dump and binary backup into databases with old tables (data/constraints/indexes/overflow preserved).

`sql_tests.blood` covers CREATE/INSERT/SELECT/WHERE with NULL semantics, case-insensitive keywords, `''` escapes, named column lists, parser/type errors, explicit transactions committing disjoint tables concurrently, same-table conflicts and retries, own-write visibility and rollback; UPDATE/DELETE with predicates, multi-column sets, affected counts, type/column errors; concurrent UPDATE/DELETE on disjoint tables committing and same-table conflict; script splitting with semicolons inside strings and TSV formatting.

## Roadmap

1. **M1 (done):** optimistic multi-writer page store + WAL v2 + recovery + checkpoint + tests.
2. **M2 (done):** minimal SQL layer with slotted heap pages, catalog and `Db` transactions. `pkg/bsqlite`'s SQL engine is ~26k lines coupled to its own pager/schema, so this is a compact standalone subset; reusing its front-end/B-tree remains an option for later SQLite-format compatibility.
3. **M3 (done, coarse):** cross-process coordination with whole-file `flock` on `<path>-lock` and a file-backed snapshot registry `<path>-snaps`; each transaction refreshes from the WAL. A later refinement can replace the coarse lock + rescan with a shared-memory index (`std.SharedReadWriteMap`) and byte-range locks, plus group commit.
4. **M4 (B+tree tables, IPK fast paths, leaf merges/freelist/VACUUM, secondary indexes/UPDATE IPK, overflow pages, DML/DDL constraints, rich WHERE/ORDER BY/LIMIT, CLI REPL/dot commands/backup-restore done) — Less contention / richer SQL:** aggregates/GROUP BY/HAVING/JOIN/DISTINCT, TEXT index ranges/composite indexes, row-level conflict detection/merge for updates to different rows on the same hot page; incremental checkpoint that materializes pages up to a horizon while retaining older versions for active snapshots; version/WAL GC and vacuum; replacing `VACUUM`'s full rewrite with incremental page defragmentation if needed; model checking/crash-injection verification.
5. **M5 — Verification:** model-check the commit/checkpoint/recovery protocol with `pkg/verify`; crash-injection tests over `std.sys.MemFs`; differential checks against stock `sqlite3` through bsqlite's oracle once the SQL/file format is compatible.
