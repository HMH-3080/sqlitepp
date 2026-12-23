# Sqlite++ design — optimistic multi-writer WAL

This document describes the M1 storage engine prototype. The long-term goal is a SQLite-compatible SQL database where multiple transactions can write concurrently to the same database file (in the spirit of SQLite's unmerged `BEGIN CONCURRENT` experiments), using optimistic concurrency instead of a single global writer lock.

## Scope

Done in M1 (storage engine):

- Page store with 4 KiB pages, snapshot isolation for readers, and optimistic first-committer-wins for writers.
- Two on-disk files: `<path>` (main pages) and `<path>-wal` (WAL v2).
- Validation at commit for the write set (always) and read set (`.Serializable`).
- Recovery that cuts torn/uncommitted tails, and a safe full checkpoint gated on oldest active snapshot.

Done in M4 (B+tree tables):

- `btree.blood`: ordered B+tree over engine pages (leaf/internal nodes, insert with leaf and internal splits, point get, ordered collect, max key). Table rows are keyed by rowid (`u64` key with sign-bit transform so unsigned order matches signed rowid order).
- SQL tables now live in B+trees instead of heap page chains: catalog stores each table's root page and `pk_col` (column index aliasing the rowid, or `NO_PK` for a hidden auto rowid). `INTEGER PRIMARY KEY` rejects duplicates and auto-assigns max+1 for NULL; `SELECT` returns rows in key order; `UPDATE`/`DELETE` rewrite affected leaf entries in place.

Done in M3 (cross-process shared mode):

- `Engine.open_shared` / `Db.open_shared` coordinate several processes through `<path>-lock` (whole-file `flock`) and `<path>-snaps` (64×24-byte snapshot registry): refresh/validate/append/checkpoint hold the exclusive lock briefly; active snapshots register in the sidecar instead of an in-process map.
- `Engine.begin_read`/`begin_write` now refresh the WAL index and fail on I/O errors; in shared mode a checkpoint is conservative and returns `.Busy` while any transaction in any process is active.

Done in M2 (minimal SQL layer):

- Slotted heap pages (16-byte header, 4-byte slots, cells packed downward from the page end), row cell codec (NULL, i64, UTF-8 text), catalog on page 0.
- SQL subset: `CREATE TABLE`, `INSERT` (optional column list), `UPDATE ... SET ... WHERE`, `DELETE FROM ... WHERE`, `SELECT * | cols ... WHERE ... AND ...`, case-insensitive keywords, `''` escapes, literals NULL/int/text.
- `Db.exec` auto-commit with conflict retry and explicit `Db.begin_tx` / `SqlTx.exec` / `Db.commit_tx` / `Db.rollback_tx` transactions; `Db.exec_script` splits semicolon-separated scripts outside strings; a small CLI (`sqlpp.main`) prints TSV rows.

Not yet (see Roadmap):

- Secondary indexes, joins/aggregates/ORDER BY, point/range fast paths using the B-tree, updating an `INTEGER PRIMARY KEY`; leaf merges/freelist/free-space reclamation and vacuum; overflow pages for rows larger than a leaf.
- Cross-process writers (shared-memory index + file locks), or internal thread synchronization.
- Row-level conflict resolution/merge on hot pages.
- Incremental checkpointing, WAL recycling beyond full reset, vacuum/GC of old versions.

## Files and format

### Main file `<path>`

Raw pages, page `p` at byte offset `p * PAGE_SIZE` (`PAGE_SIZE = 4096`). It contains exactly the state materialized by the last checkpoint (`base_txid`, `base_pages` recorded in the WAL header). Pages never shrink; a commit can grow the page count. Pages between `base_pages` and a committed `page_count` that have no WAL version read as zero pages.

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
| 16 | 8 | page_no | page number for `KIND_PAGE`; new page count for `KIND_COMMIT` |
| 24 | 4 | payload_len | `4096` for page records, `0` for commit records |
| 28 | 4 | crc | CRC-32 of header bytes 0..28 followed by the payload |

A transaction's records are appended contiguously in one write: all page records for its dirty pages (each carrying the full page), then one commit record with the final page count. The commit record is the commit point.

## Transactions and concurrency

State in memory (`Engine`):

- `versions: Map<page, Vec<Version{txid, wal_offset}>>`, each page's versions ascending by txid.
- `sizes: Vec<SizeMark{txid, pages}>`, page count after each commit.
- `active: Map<handle, snapshot_txid>` for every open reader and writer (snapshots pin the WAL).
- `last_txid`, `page_count`, `base_txid`, `base_pages`, `wal_end`.

### Begin

- `begin_read` / `begin_write` capture `snapshot = last_txid` and register an active snapshot.
- A writer owns a private `dirty: Map<page, [u8; 4096]>`, `max_page`, a `reads` set, and its isolation mode.

### Execution

- `WriteTx.read` returns its own dirty page if present, else resolves `Engine.read_page(snapshot, page)`; records the page in the read set.
- `WriteTx.write` only buffers the page in memory (validates 4096 bytes). Nothing touches the WAL or main file while the transaction runs, which is what lets several writers execute concurrently.

### Commit (`Engine.commit`)

1. **Validate**: for every dirty page, conflict if `latest_txid(page) > snapshot`. For `.Serializable`, also conflict if a read page not in the write set has `latest_txid(page) > snapshot`. Snapshot isolation = write-write validation only.
2. On conflict: unregister the snapshot and return `.Conflict`; no txid is assigned and nothing is written. The caller retries on a fresh snapshot.
3. Assign `txid = last_txid + 1` and compute `new_pages = max(page_count, tx.max_page)`.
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
  - A commit record with txid `> last_txid`, matching any pending frames, and `page_no >= page_count` applies all pending page versions, records its size mark, advances `last_txid`/`page_count`, and moves `committed_end` to the end of that commit record.
- If bytes remain after the last committed record (torn header/payload, bad CRC, uncommitted page frames, garbage), truncate the WAL to `committed_end` and sync.

Crash-safety argument: records are self-checking and applied only through a valid commit record, so a crash during append leaves an incomplete or uncommitted tail that recovery cuts; a torn page payload before a commit record invalidates the scan before the commit record can be reached.

## Checkpoint (`Engine.checkpoint`)

The oldest active snapshot is the horizon. If any active snapshot (reader or writer) is `< last_txid`, return `.Busy` without touching files. Otherwise:

1. For every page with at least one WAL version, read its latest committed version and write it to the main file at `page * PAGE_SIZE`.
2. Truncate the main file to `page_count * PAGE_SIZE` (fills gaps/new pages with zeros) and sync it (`Stable`).
3. Write a fresh WAL header with `salt + 1`, `base_txid = last_txid`, `base_pages = page_count`, truncate the WAL to 64 bytes, and sync it.
4. Clear in-memory versions/sizes and reset `wal_end = 64`, `base_txid`, `base_pages`.

Ordering makes a crash between steps safe: if it happens before the WAL reset, the old WAL still holds all versions up to `last_txid` and replay idempotently overwrites main pages; if after, the main file already holds the complete state.

## M2 SQL layer

Pages are opaque to the engine; the SQL layer gives them meaning:

- **Page 0 — catalog.** Serialized (`CAT1` magic, table count, then per table: name, root page, column count, columns with `Int`/`Text` kind) and zero-padded to 4096 bytes. `CREATE TABLE` rewrites page 0; `INSERT`/`SELECT` only read it, and Snapshot isolation does not validate the read set, so concurrent inserts into different tables do not conflict on the catalog.
- **Table pages — slotted heap (M2; superseded by B+tree in M4).** `storage.blood` keeps the slotted page helpers and tests; SQL tables now use the B+tree described in the M4 section.
- **Row cells.** Tagged fields: `0` NULL, `1` followed by little-endian i64, `2` followed by u32 byte length and UTF-8 bytes.
- **Page allocation (unchanged in M4).** A transaction takes the next page id as `max(snapshot_page_count, highest_written_page + 1)`, with page 1 as the first data page when the catalog page 0 is being created on a fresh database (page 0 is reserved). No allocator page is updated on INSERT, so writers touching different tables stay on disjoint pages. Two writers that both grow from the same snapshot pick the same new page id; the engine's page validation turns that into `.Conflict` for the second committer, which retries on a fresh snapshot. B+tree splits allocate pages the same way, immediately writing each new page so ids stay distinct within a transaction; a root split rewrites catalog page 0, which can serialize concurrent splitters.
- **SQL execution.** `exec_stmt` loads the catalog through the transaction (so DDL/DML/rows of the same transaction are visible to it), then dispatches:
  - `CREATE TABLE`: rejects duplicates, allocates the root page, writes the empty root page and the updated catalog page.
  - `INSERT`: resolves the target columns (full row or named subset), type-checks each value against the column kind (NULL always allowed), encodes the row and appends it to the table's last page with room; if none has room, it allocates a new page, links it from the previous last page, and writes both.
  - `SELECT`: validates output and predicate columns, walks the chain, decodes each cell, applies all predicates with AND, and projects the requested columns. NULL cells never satisfy a predicate. Int comparisons are numeric; text comparisons use `std.text.cmp`.
  - `UPDATE`: resolves set and predicate columns, type-checks assigned values, walks the chain and rebuilds each page that has matching rows from a fresh slotted page with the same `next_page`; matching rows get the new values, other rows are re-encoded in order. Unmatched pages are not rewritten. Page free space is not reclaimed, and an updated row that no longer fits its page fails with `Error.Sql`.
  - `DELETE`: rebuilds each affected page keeping only non-matching rows, counted in `ExecResult.Changed { affected }`; empty pages stay in the chain for now.
- **Transactions and retries.** `Db.exec` runs each statement in a fresh `WriteTx`; SELECT rolls the (empty) transaction back, writes commit and retry up to 16 times on `.Conflict`. Explicit transactions let callers keep a transaction open across statements and inspect the `.Conflict` outcome themselves.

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
- **Lookups/scans**: `btree_get` walks one path to a leaf and linearly checks entries; `btree_collect` recursively walks all leaves in order; `btree_scan_range(has_lo, lo, has_hi, hi)` walks only subtrees that can intersect the inclusive range (skips a child when its separator `<= lo`, skips children whose lower separator `> hi`, stops once a separator exceeds `hi`, and filters leaf entries); `btree_max_key` walks from the rightmost child leftward to the first non-empty leaf (empty leaves can result from DELETE).
- **Rowid mapping**: `btree_key_of_rowid(n) = n.to_u64() ^ 0x8000_0000_0000_0000` so unsigned key order equals signed rowid order; `btree_rowid_of_key` reverses it.

SQL integration (`db.blood`, `storage.blood`, `sql.blood`):

- Catalog format `CAT2`: each `TableInfo` stores `name`, `root`, `pk_col` (`NO_PK = 2^64-1` for a hidden rowid), columns. `ColSpec` carries `primary`; `CREATE TABLE` accepts at most one `INTEGER PRIMARY KEY` and refuses other primary-key declarations.
- `INSERT`: builds the row, then picks the key. With an `INTEGER PRIMARY KEY` column: an `Int` column value is the key, `NULL` assigns `max_key.rowid + 1` into that column. Without an explicit key, the hidden rowid is `max_key.rowid + 1` (1 on an empty tree). Encoding the row and calling `btree_insert` returns the possibly new root; when it changed, the catalog page 0 is rewritten. NULL/type checks happen before the insert.
- `SELECT`: `key_range` derives an inclusive key range from predicates on the `INTEGER PRIMARY KEY` column (`=` tightens both bounds, `>=`/`>` lower, `<=`/`<` upper, `>` at key `u64::MAX` or `<` at key `0` marks the range empty, non-integer/NULL comparisons mark it empty, `!=` does not narrow). If a single point remains (`lo == hi`) the query does one `btree_get`; if any bound narrowed it runs `btree_scan_range`; otherwise it uses `btree_collect`. Every candidate row is still decoded and checked by the full AND predicate filter (so `!=` combinations stay correct), then output columns are projected in key order.
- `UPDATE`: refuses changing an `INTEGER PRIMARY KEY` column (`Error.Sql`); otherwise recursively walks internal children to leaves, decodes matching rows, applies assignments, re-encodes entries (keys unchanged) and rewrites only changed leaves.
- `DELETE`: recursively rewrites leaves omitting matching entries; empty leaves stay in the tree (no rebalancing/merging/freelist yet), and internal separators remain valid because deleting keys only raises subtree minima.
- **Limits**: no leaf merging/free-space reclamation; a single value/row still must fit a 4096-byte leaf (no overflow pages); low prototype fanout (16 keys per internal page); no secondary indexes; range/point fast paths only cover the `INTEGER PRIMARY KEY` column, not other columns.

## Testing

`engine_tests.blood` covers:

- commit, page growth with zero-filled gaps, checkpoint, close/reopen recovery;
- two writers on disjoint pages committing from the same snapshot;
- same-page conflict: first wins, second gets `.Conflict`, no txid consumed, retry succeeds;
- old snapshot still readable after a later commit; checkpoint `.Busy` while it is pinned, succeeds after release; reader at the checkpointed snapshot still reads;
- `.Serializable` aborting on read-write conflict while `.Snapshot` commits;
- recovery cutting a valid-but-uncommitted page frame plus trailing garbage, and cutting a torn partial page record at the WAL tail.

`storage_tests.blood` covers row encode/decode (NULL, negative ints, text, truncated cells), slotted page insert/read/full behaviour, and catalog round-trips.

`btree_tests.blood` covers B+tree ordering, point lookups, duplicate rejection, ~400-entry bulk insert forcing leaf and internal splits, max-key lookup, range-scan bounds/pruning, and persistence across close/reopen. `sql_tests.blood` additionally covers `INTEGER PRIMARY KEY` ordering, duplicate rejection, NULL auto-rowid, hidden rowids on tables without a primary key, 160 inserts with 500-byte values through one explicit transaction forcing B-tree splits, and `INTEGER PRIMARY KEY` point/range fast paths including negative rowids, empty/NULL/text bounds, and the `i64::MAX` upper boundary.

`shared_tests.blood` covers two `Engine.open_shared`/`Db.open_shared` handles on one path: disjoint page commits refreshing each other, same-page conflict after WAL refresh with successful retry, snapshot isolation across handles, conservative checkpoint `.Busy` with active snapshots and recovery after another handle's checkpoint (salt change), and SQL transactions on two shared `Db` handles.

`sql_tests.blood` covers CREATE/INSERT/SELECT/WHERE with NULL semantics, case-insensitive keywords, `''` escapes, named column lists, parser/type errors, explicit transactions committing disjoint tables concurrently, same-table conflicts and retries, own-write visibility and rollback; UPDATE/DELETE with predicates, multi-column sets, affected counts, type/column errors; concurrent UPDATE/DELETE on disjoint tables committing and same-table conflict; script splitting with semicolons inside strings and TSV formatting.

## Roadmap

1. **M1 (done):** optimistic multi-writer page store + WAL v2 + recovery + checkpoint + tests.
2. **M2 (done):** minimal SQL layer with slotted heap pages, catalog and `Db` transactions. `pkg/bsqlite`'s SQL engine is ~26k lines coupled to its own pager/schema, so this is a compact standalone subset; reusing its front-end/B-tree remains an option for later SQLite-format compatibility.
3. **M3 (done, coarse):** cross-process coordination with whole-file `flock` on `<path>-lock` and a file-backed snapshot registry `<path>-snaps`; each transaction refreshes from the WAL. A later refinement can replace the coarse lock + rescan with a shared-memory index (`std.SharedReadWriteMap`) and byte-range locks, plus group commit.
4. **M4 (B+tree tables + IPK fast paths done) — Less contention / richer SQL:** secondary indexes and UPDATE of key columns; leaf merges/freelist/free-space reclamation and vacuum; overflow pages; row-level conflict detection/merge for updates to different rows on the same hot page; incremental checkpoint that materializes pages up to a horizon while retaining older versions for active snapshots; version/WAL GC and vacuum.
5. **M5 — Verification:** model-check the commit/checkpoint/recovery protocol with `pkg/verify`; crash-injection tests over `std.sys.MemFs`; differential checks against stock `sqlite3` through bsqlite's oracle once the SQL/file format is compatible.
