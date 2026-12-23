# Sqlite++

An optimistic multi-writer page storage engine prototype written in [Blood](https://github.com/anomalyco/blood), the first milestone toward a SQLite-like database that lets multiple writers commit to the same database.

**Status:** storage engine (M1), minimal SQL layer (M2), cross-process shared mode (M3), and ordered B+tree tables keyed by rowid / `INTEGER PRIMARY KEY` (M4) with point/range fast paths, leaf merging, a page freelist and `VACUUM` compaction: `Db.exec` / explicit transactions for `CREATE TABLE`, `INSERT`, `UPDATE`, `DELETE`, `SELECT ... WHERE` and `VACUUM`, and flock/snapshot-registry coordination so multiple processes can write concurrently. No secondary indexes, joins or pagination yet. See [DESIGN.md](DESIGN.md) for the format, protocol, limitations and roadmap.

## What works today

- Raw page database (`<path>`) plus an append-only WAL v2 (`<path>-wal`).
- Snapshot reads (`Engine.begin_read`, `ReadTx.read`) resolved from WAL versions or the main file.
- Optimistic multi-writer transactions:
  - Writers start from a snapshot and buffer dirty pages in memory.
  - `Engine.commit` validates the write set (and, for `.Serializable`, the read set) against commits after the snapshot.
  - Disjoint-page writers both commit; a writer touching a page committed after its snapshot gets `.Conflict` and retries. First committer wins per page.
- Crash-safe WAL: per-record CRC-32, a commit record as the commit point, recovery cuts torn headers/payloads, uncommitted frames and trailing garbage.
- `Engine.checkpoint` materializes the latest state into the main file and resets the WAL when no active snapshot is older than the latest commit (`.Busy` otherwise).

### Cross-process shared mode (M3)

- `Engine.open_shared(path)` / `Db.open_shared(path)` open the same database from several processes. Sidecars: `<path>-lock` (short exclusive `flock` around refresh/commit/checkpoint) and `<path>-snaps` (1536-byte file registry of active snapshot slots).
- Every `begin_read`/`begin_write`/`commit` refreshes the in-memory index from the WAL under the lock: new records appended by other processes are scanned and applied; a changed WAL header (`salt`/`base_txid`) means another process checkpointed, so the index is rebuilt from the new base and the main file.
- Commits validate against the refreshed index: writers in different processes on disjoint pages both commit; a conflicting writer gets `.Conflict`. If an active transaction in any process blocks a checkpoint, `Engine.checkpoint` returns `.Busy` (shared mode uses a conservative quiescent checkpoint).
- The CLI uses `Db.open_shared`, so two `sqlpp` processes can write to the same file concurrently (auto-commit retries conflicts).

### SQL layer

- `Db.open(path)` wraps the engine. `Db.exec(sql)` parses and runs one statement in an auto-commit transaction, retrying optimistic conflicts up to 16 times.
- Explicit transactions: `Db.begin_tx(mode)` → `SqlTx.exec(db, sql)` → `Db.commit_tx` (`.Committed`/`.Conflict`) or `Db.rollback_tx`.
- Supported SQL: `CREATE TABLE name (col INTEGER|TEXT, ...)`, `INSERT INTO name [(cols)] VALUES (literals)`, `UPDATE name SET col = literal, ... [WHERE ...]`, `DELETE FROM name [WHERE ...]`, `SELECT * | col, ... FROM name [WHERE col <op> literal [AND ...]]`. Keywords are case-insensitive; strings use `''` escaping.
- UPDATE rewrites affected B-tree leaf pages in place (preserving key order); updating an `INTEGER PRIMARY KEY` column is refused, and a row that no longer fits its leaf page fails with a SQL error.
- DELETE removes matching keys through `btree_delete`: leaves below half a page (or empty) merge with a sibling when their combined entries fit, unary internal nodes collapse into their remaining child, the root may become a leaf, and every removed leaf/internal page is pushed onto a `FREE`-stamped page freelist.
- `btree_alloc_page` pops freelist pages before extending the file, so freed pages are reused by later splits/new tables; freelist updates rewrite catalog page 0 (preserving tables) and participate in optimistic conflict validation.
- `VACUUM` rebuilds every table into a dense B+tree at sequential page ids starting at 1, clears the freelist, touches all old pages for conflict detection, rewrites catalog page 0 and shrinks the committed page count. `Db.checkpoint()` materializes the compacted state and truncates the main file to the shrunk page count; active snapshots still read pre-shrink pages.
- Storage: page 0 is the catalog (`CAT3`: table metadata + freelist head); each table is an ordered B+tree keyed by rowid (hidden, or the `INTEGER PRIMARY KEY` column) whose leaf entries hold tagged row values (NULL, i64, UTF-8 text). `SELECT` walks rows in key order, `INTEGER PRIMARY KEY` inserts reject duplicates (NULL gets max+1), and rows keep sorted order across splits and merges.
- Concurrent writers on different tables touch disjoint pages and both commit; writers that allocate from the freelist, split a root or `VACUUM` touch catalog page 0 (and `VACUUM` touches all old pages), so overlapping writers get `.Conflict` and retry.

## Layout

| File | Role |
|---|---|
| `engine.blood` | `Engine`, `WriteTx`, `ReadTx`: open/recovery, reads, validation/commit, checkpoint, shared-mode locks/registry |
| `wal.blood` | Constants, errors and the on-disk WAL header/record codec |
| `storage.blood` | Row encoding, slotted heap pages, `CAT3` catalog, free-page codec |
| `btree.blood` | Ordered B+tree: leaf/internal encoding, insert/splits, delete/merge, freelist allocation, bulk build, get/scan/collect, max key |
| `sql.blood` | Lexer, parser and AST for the SQL subset |
| `db.blood` | `Db`, `SqlTx`, execution, auto-commit retry, scripts, TSV formatting |
| `main.blood` | CLI entry (`sqlpp.main`): runs SQL arguments or stdin, prints TSV rows |
| `engine_tests.blood` | Multi-writer, conflicts, snapshots, checkpoint, recovery, explicit page-count shrink |
| `storage_tests.blood` | Row/page/catalog/free-page codecs |
| `btree_tests.blood` | B+tree ordering, lookups, duplicates, splits, delete/merge, freelist reuse, bulk build, persistence |
| `sql_tests.blood` | SQL end-to-end, explicit transactions, conflicts, rollback, B-tree tables, freelist reuse, `VACUUM` |
| `shared_tests.blood` | Cross-engine shared mode: disjoint commits, conflicts, snapshots, checkpoint, SQL |

## CLI

```sh
blood build sqlpp.main -o sqlpp
./sqlpp app.db "CREATE TABLE users (id INTEGER, name TEXT); INSERT INTO users VALUES (1, 'Alice'); SELECT * FROM users;"
printf 'SELECT name FROM users WHERE id = 1;' | ./sqlpp app.db
```

SELECT results print as tab-separated columns with a header row; data-changing
statements print nothing; errors print to stderr and exit 1.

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
let _ = db.exec("DELETE FROM users WHERE id = 1")?
let _ = db.exec("VACUUM")?          // compact, shrink logical page count
let _ = db.checkpoint()?            // materialize + truncate WAL/main file
sqlpp.Db.close(move db)
```

## Why Blood

- Ownership and linear descriptors keep page buffers and file handles leak-free without a GC.
- Deterministic services (`std.sys.MemFs`) and the `verify` library make crash/lock protocols model-checkable.
- The Blood repository already contains `pkg/bsqlite` (a full pure-Blood SQLite 3 reader/writer with SQL engine and TCL-parity oracle). Its SQL engine is tightly coupled to its own pager/schema (about 26k lines), so M2 keeps a compact standalone SQL subset; swapping in the bsqlite front-end/B-tree is a later option once the storage format settles.
