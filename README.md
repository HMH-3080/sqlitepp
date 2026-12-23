# Sqlite++

An optimistic multi-writer page storage engine prototype written in [Blood](https://github.com/anomalyco/blood), the first milestone toward a SQLite-like database that lets multiple writers commit to the same database.

**Status:** storage engine prototype (M1). It has no SQL parser/B-tree yet; pages are opaque 4096-byte blocks. See [DESIGN.md](DESIGN.md) for the format, protocol, limitations and roadmap.

## What works today

- Raw page database (`<path>`) plus an append-only WAL v2 (`<path>-wal`).
- Snapshot reads (`Engine.begin_read`, `ReadTx.read`) resolved from WAL versions or the main file.
- Optimistic multi-writer transactions:
  - Writers start from a snapshot and buffer dirty pages in memory.
  - `Engine.commit` validates the write set (and, for `.Serializable`, the read set) against commits after the snapshot.
  - Disjoint-page writers both commit; a writer touching a page committed after its snapshot gets `.Conflict` and retries. First committer wins per page.
- Crash-safe WAL: per-record CRC-32, a commit record as the commit point, recovery cuts torn headers/payloads, uncommitted frames and trailing garbage.
- `Engine.checkpoint` materializes the latest state into the main file and resets the WAL when no active snapshot is older than the latest commit (`.Busy` otherwise).

## Layout

| File | Role |
|---|---|
| `engine.blood` | `Engine`, `WriteTx`, `ReadTx`: open/recovery, reads, validation/commit, checkpoint |
| `wal.blood` | Constants, errors and the on-disk WAL header/record codec |
| `engine_tests.blood` | Behavioural tests (multi-writer, conflicts, snapshots, checkpoint, recovery) |

## Run the checks

```sh
blood test
blood check
blood lint
```

## API sketch

```blood
let e = sqlpp.Engine.open("app.db")?
let tx = e.begin_write(.Snapshot)
tx.write(7, page_bytes.view_of())?
match e.commit(move tx)? {
    .Committed { txid } => { /* published */ },
    .Conflict => { /* retry from a fresh snapshot */ },
}

let r = e.begin_read()
let page = r.read(e, 7)?
e.end_read(move r)
sqlpp.Engine.close(move e)
```

## Why Blood

- Ownership and linear descriptors keep page buffers and file handles leak-free without a GC.
- Deterministic services (`std.sys.MemFs`) and the `verify` library make crash/lock protocols model-checkable.
- The Blood repository already contains `pkg/bsqlite` (a full pure-Blood SQLite 3 reader/writer with SQL engine and TCL-parity oracle); M2 reuses its SQL front-end and B-tree instead of rewriting SQL.
