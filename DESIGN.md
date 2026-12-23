# Sqlite++ design — optimistic multi-writer WAL

This document describes the M1 storage engine prototype. The long-term goal is a SQLite-compatible SQL database where multiple transactions can write concurrently to the same database file (in the spirit of SQLite's unmerged `BEGIN CONCURRENT` experiments), using optimistic concurrency instead of a single global writer lock.

## Scope

Done in M1 (storage engine):

- Page store with 4 KiB pages, snapshot isolation for readers, and optimistic first-committer-wins for writers.
- Two on-disk files: `<path>` (main pages) and `<path>-wal` (WAL v2).
- Validation at commit for the write set (always) and read set (`.Serializable`).
- Recovery that cuts torn/uncommitted tails, and a safe full checkpoint gated on oldest active snapshot.

Done in M2 (minimal SQL layer):

- Slotted heap pages (16-byte header, 4-byte slots, cells packed downward from the page end), row cell codec (NULL, i64, UTF-8 text), catalog on page 0.
- SQL subset: `CREATE TABLE`, `INSERT` (optional column list), `UPDATE ... SET ... WHERE`, `DELETE FROM ... WHERE`, `SELECT * | cols ... WHERE ... AND ...`, case-insensitive keywords, `''` escapes, literals NULL/int/text.
- `Db.exec` auto-commit with conflict retry and explicit `Db.begin_tx` / `SqlTx.exec` / `Db.commit_tx` / `Db.rollback_tx` transactions; `Db.exec_script` splits semicolon-separated scripts outside strings; a small CLI (`sqlpp.main`) prints TSV rows.

Not yet (see Roadmap):

- B-tree indexes, joins/aggregates/ORDER BY, secondary indexes; page free-space reclamation and merges after DELETE.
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
- **Table pages — slotted heap.** Each table owns a chain starting at its root page (stored in the catalog). A page has a 16-byte header (`u16 cell_count`, `u16 free_start`, `u32 reserved`, `u64 next_page` with `NONE_PAGE = 2^64-1`), 4-byte slots (`u16 offset`, `u16 length`) from offset 16, and cells packed downward from offset 4096. Cells never move in M2 because rows are never updated or deleted.
- **Row cells.** Tagged fields: `0` NULL, `1` followed by little-endian i64, `2` followed by u32 byte length and UTF-8 bytes.
- **Page allocation.** A transaction takes the next page id as `max(snapshot_page_count, highest_written_page + 1)`, with page 1 as the first data page when the catalog page 0 is being created on a fresh database (page 0 is reserved). No allocator page is updated on INSERT, so writers touching different tables stay on disjoint pages. Two writers that both grow from the same snapshot pick the same new page id; the engine's page validation turns that into `.Conflict` for the second committer, which retries on a fresh snapshot.
- **SQL execution.** `exec_stmt` loads the catalog through the transaction (so DDL/DML/rows of the same transaction are visible to it), then dispatches:
  - `CREATE TABLE`: rejects duplicates, allocates the root page, writes the empty root page and the updated catalog page.
  - `INSERT`: resolves the target columns (full row or named subset), type-checks each value against the column kind (NULL always allowed), encodes the row and appends it to the table's last page with room; if none has room, it allocates a new page, links it from the previous last page, and writes both.
  - `SELECT`: validates output and predicate columns, walks the chain, decodes each cell, applies all predicates with AND, and projects the requested columns. NULL cells never satisfy a predicate. Int comparisons are numeric; text comparisons use `std.text.cmp`.
  - `UPDATE`: resolves set and predicate columns, type-checks assigned values, walks the chain and rebuilds each page that has matching rows from a fresh slotted page with the same `next_page`; matching rows get the new values, other rows are re-encoded in order. Unmatched pages are not rewritten. Page free space is not reclaimed, and an updated row that no longer fits its page fails with `Error.Sql`.
  - `DELETE`: rebuilds each affected page keeping only non-matching rows, counted in `ExecResult.Changed { affected }`; empty pages stay in the chain for now.
- **Transactions and retries.** `Db.exec` runs each statement in a fresh `WriteTx`; SELECT rolls the (empty) transaction back, writes commit and retry up to 16 times on `.Conflict`. Explicit transactions let callers keep a transaction open across statements and inspect the `.Conflict` outcome themselves.

## Testing

`engine_tests.blood` covers:

- commit, page growth with zero-filled gaps, checkpoint, close/reopen recovery;
- two writers on disjoint pages committing from the same snapshot;
- same-page conflict: first wins, second gets `.Conflict`, no txid consumed, retry succeeds;
- old snapshot still readable after a later commit; checkpoint `.Busy` while it is pinned, succeeds after release; reader at the checkpointed snapshot still reads;
- `.Serializable` aborting on read-write conflict while `.Snapshot` commits;
- recovery cutting a valid-but-uncommitted page frame plus trailing garbage, and cutting a torn partial page record at the WAL tail.

`storage_tests.blood` covers row encode/decode (NULL, negative ints, text, truncated cells), slotted page insert/read/full behaviour, and catalog round-trips.

`sql_tests.blood` covers CREATE/INSERT/SELECT/WHERE with NULL semantics, case-insensitive keywords, `''` escapes, named column lists, parser/type errors, explicit transactions committing disjoint tables concurrently, same-table conflicts and retries, own-write visibility and rollback; UPDATE/DELETE with predicates, multi-column sets, affected counts, type/column errors; concurrent UPDATE/DELETE on disjoint tables committing and same-table conflict; script splitting with semicolons inside strings and TSV formatting.

## Roadmap

1. **M1 (done):** optimistic multi-writer page store + WAL v2 + recovery + checkpoint + tests.
2. **M2 (done):** minimal SQL layer with slotted heap pages, catalog and `Db` transactions. `pkg/bsqlite`'s SQL engine is ~26k lines coupled to its own pager/schema, so this is a compact standalone subset; reusing its front-end/B-tree remains an option for later SQLite-format compatibility.
3. **M3 — Multi-process writers:** shared-memory WAL index file (per-page latest version + per-snapshot marks) using `std.SharedReadWriteMap`/atomics, plus short byte-range commit locks via `std.os.FlockMode.RangeExclusive` (available in `std.os.FlockMode`); group commit to amortize sync.
4. **M4 — Less contention / richer SQL:** B-tree index and page free-space reclamation/merges; row-level conflict detection/merge for updates to different rows on the same hot page; incremental checkpoint that materializes pages up to a horizon while retaining older versions for active snapshots; version/WAL GC and vacuum.
5. **M5 — Verification:** model-check the commit/checkpoint/recovery protocol with `pkg/verify`; crash-injection tests over `std.sys.MemFs`; differential checks against stock `sqlite3` through bsqlite's oracle once the SQL/file format is compatible.
