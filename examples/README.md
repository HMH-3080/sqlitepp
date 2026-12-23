# First real experiment (non-production)

Build the CLI first:

```sh
blood build sqlpp.main -o sqlpp
```

## 1) Script walkthrough

```sh
rm -f demo.db demo.db-*
./sqlpp demo.db < examples/demo.sql
```

The script creates constrained tables, bulk inserts, builds single/composite/unique indexes,
moves an `INTEGER PRIMARY KEY`, runs LEFT JOIN + GROUP BY + ORDER BY, TEXT index ranges,
composite equality, a derived-table join, an IN subquery, UPDATE/DELETE and VACUUM.

## 2) Interactive REPL walkthrough (dump / backup / restore)

```sh
rm -f notes.db notes.db-* demo_dump.sql demo_backup.db
./sqlpp --repl notes.db < examples/repl_demo.txt
```

The script uses SQL inside the REPL, then `.tables`, `.schema`, `.dump`, `.backup`,
`.checkpoint`, `.restore` and `.quit`. In a terminal just run `./sqlpp notes.db` and copy the
SQL/dot lines interactively.

## 3) Built-in benchmark

```sh
./sqlpp --bench
```

It runs a fresh temporary database through bulk insert, IPK point selects, TEXT index equality and
ranges, composite equality, auto-commit updates, JOIN/GROUP BY aggregates, a subquery/derived
aggregate and DELETE/VACUUM, printing `ops in us (ops/s)` per stage.

Expect this to be a small single-process prototype measurement, not a SQLite parity benchmark.
See [`../BENCHMARKS.md`](../BENCHMARKS.md) for complete methodology, scaling results and the SQLite3 comparison.
Good next experiments: run the same workload with 1k-10k rows, try two CLI writers on different
tables, and inspect `VACUUM`/`.checkpoint` sizes.

## 4) Compare multi-writer benchmark with SQLite3 WAL

Build the CLI first, then run the same `disjoint`/`ranges`/`hot` phases against
SQLite3 (Python stdlib `sqlite3`, WAL mode, `synchronous=FULL`,
`wal_autocheckpoint=0`, `busy_timeout=0`, retry on `SQLITE_BUSY`):

```sh
python3 examples/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp
```

Both harnesses fork/spawn N worker processes, run explicit transactions with
constant parameterized SQL (`?` placeholders, values bound per transaction),
and report aggregated committed transactions, conflicts (SQLITE_BUSY retries
for SQLite3), attempts, wall time and tx/s. Temp databases are deleted
automatically. Wall time includes worker process startup/reap.

Observed on the 16×2000 prepared-statement run (tmpfs, 12 cores):
- `disjoint`: SQLite++ 13,938 tx/s (0 conflicts) vs SQLite3 27,322 tx/s (451,528 busy retries — SQLite3 still has a single writer lock, so even different tables contend).
- `ranges`: SQLite++ 13,074 tx/s (63 conflicts) vs SQLite3 24,729 tx/s.
- `hot`: SQLite++ 5,710 tx/s (116,911 conflicts / 148,911 attempts) vs SQLite3 25,046 tx/s (534,867 busy retries).
- SQLite3 is currently ~1.9× faster on disjoint/ranges and ~4.4× faster on hot; Sqlite++ still pays for AST clone/bind per execution, shared flock + WAL rescan, and page-level conflict retries on every attempt.
