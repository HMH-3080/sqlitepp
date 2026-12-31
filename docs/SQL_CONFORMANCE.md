# SQL conformance and differences

Sqlite++ implements a practical SQLite-like SQL dialect over its own storage
engine. It is **not** SQLite file-format compatible (CAT9/TMET and WAL v2 are
separate formats) and it is not a complete SQLite clone. This page records the
tested surface, intentional differences, and known unsupported constructs.

## Verification

- `blood test` SQL/engine suites in `sql/sql_tests.blood`, `sql/prepared_tests.blood`,
  `sql/cache_tests.blood`, `engine/*_tests.blood`.
- `tools/differential_test.py` runs identical schema/data/queries through the
  `sqlpp` CLI and SQLite3 and compares rows: **126 statements × seeds
  1/7/42/99/2/3/5/8** (including 40 deterministic randomized expressions per
  seed). CI runs all eight seeds on Linux; Windows CI runs seed 42.
- `docs/DESIGN.md` documents engine semantics and storage invariants.

## Feature matrix

| Area | Status | Covered / notes |
|---|---|---|
| `CREATE`/`DROP TABLE`, `CREATE`/`DROP INDEX`, `IF [NOT] EXISTS` | Supported | `sql_tests` DDL, constraints, index split/merge, `VACUUM` |
| `ALTER TABLE` | Partial | `ADD COLUMN`, `RENAME TO`, `RENAME COLUMN`, `DROP COLUMN`; see limits below |
| `INTEGER PRIMARY KEY`, `AUTOINCREMENT`, rowid/`oid`/`_rowid_` | Supported | `last_insert_rowid()`, implicit/explicit rowids, shared batches |
| Column constraints | Supported | `NOT NULL`, `UNIQUE`, `PRIMARY KEY`, `CHECK`, `DEFAULT` (including `CURRENT_TIMESTAMP`, `uuidv7()`) |
| Foreign keys | Partial | Parent existence checks, immediate `ON DELETE CASCADE` / `SET NULL` / `RESTRICT`; no `ON UPDATE` or deferred constraints |
| Views | Supported | `CREATE VIEW [IF NOT EXISTS]`, `DROP VIEW`, joins/CTEs/set ops over views |
| Non-recursive CTE (`WITH`) | Supported | Multiple CTEs, column lists, prepared binding, nested subqueries |
| Recursive CTE | Not supported | Explicit SQL error: `recursive CTE is not supported yet` |
| Joins | Supported | `INNER`, `LEFT`, `RIGHT`, `FULL`, `CROSS`, comma joins, `USING`, aliases, qualified columns |
| Subqueries | Supported | Scalar, correlated, `EXISTS`, `IN (SELECT ...)`, derived tables |
| Set operations | Supported | `UNION [ALL]`, `INTERSECT [ALL]`, `EXCEPT [ALL]`; compound ORDER BY/LIMIT/OFFSET |
| `WHERE` predicates | Supported | `AND/OR/NOT`, comparisons, `IS [NOT] NULL`, `IN`, `BETWEEN`, `LIKE`, scalar expressions/subqueries |
| Pattern predicates | Partial | `LIKE`; `GLOB` and `LIKE ... ESCAPE` are not supported |
| Expressions / functions | Supported | Arithmetic, `CASE`, `CAST`, `COALESCE`, `NULLIF`, `lower`/`upper`/`length`/`substr`/`trim`/`abs`/`round`, JSON/date/decimal helpers |
| Aggregates | Supported | `COUNT`, `SUM`, `MIN`, `MAX`, `AVG`, `DISTINCT`, expressions, `GROUP BY` expressions, `HAVING` |
| `GROUP BY` ordinal (`GROUP BY 1`) | Not supported | Use a column name/expression; ordinal `ORDER BY` is supported |
| `ORDER BY` | Supported | Columns, aliases, expressions, `ASC/DESC`, 1-based column ordinals (Pass 19), `LIMIT`/`OFFSET` (including prepared placeholders) |
| DML | Supported | `INSERT` multi-row/`SELECT`/`DEFAULT`, `OR IGNORE/REPLACE`, `UPSERT`, `UPDATE`, `DELETE`, `RETURNING` |
| Transactions | Supported | `BEGIN`/`COMMIT`/`ROLLBACK`, explicit optimistic `SqlTx`, `SAVEPOINT`/`RELEASE`/`ROLLBACK TO` |
| Types | Supported | `INTEGER`, `REAL`, `TEXT`, `BLOB`, `NULL`, `BOOLEAN`, `UUID`, `DATE`/`TIME`/`TIMESTAMP`, validated `JSON`, exact `DECIMAL(p,s)` |
| Indexes | Supported | Single/composite ordered B-trees, `UNIQUE`, prefix/range/ORDER BY index plans, `EXPLAIN QUERY PLAN` output |
| Maintenance | Supported | `VACUUM`, `.integrity_check` (structural), `EXPLAIN QUERY PLAN`; no SQL `PRAGMA` surface |
| Window functions / triggers / `ATTACH` / `WITHOUT ROWID` | Not supported | Not implemented in the parser/dialect; use C/Python/Node/Go APIs or SQL alternatives |

## Known unsupported / limited syntax

- `WITH RECURSIVE`, `GLOB`, `LIKE ... ESCAPE`, `GROUP BY <ordinal>`.
- `ON UPDATE` foreign-key actions and deferred FK checks; only immediate
  `ON DELETE CASCADE/SET NULL/RESTRICT` is modeled.
- `ALTER TABLE ADD COLUMN ... DEFAULT ...` (column additions without a default
  are supported; `ALTER TABLE` is limited to the forms covered by tests).
- Window functions (`OVER`), triggers, `ATTACH`/`DETACH`, SQL `PRAGMA`,
  `WITHOUT ROWID`, partial/expression indexes, collation clauses.
- No SQLite file compatibility: existing SQLite3 databases cannot be opened
  directly; use Sqlite++ files and the documented backup/restore formats.

## Intentional semantic differences

- `AVG` follows Sqlite++'s documented integer-division behavior where
  applicable (see `docs/BENCHMARKS.md` / `docs/DESIGN.md`) rather than masking
  integer arithmetic; use `CAST(... AS REAL)` / real division where needed.
- `DECIMAL(p,s)` is exact scaled-integer storage (not SQLite NUMERIC affinity).
- `UUID`, strict `JSON`, and strict date/time validation are Sqlite++ strict
  types; SQLite3 stores them as TEXT/BLOB with coercions.
- Optimistic snapshot transactions can report a typed `Conflict` on overlapping
  writes; CLI auto-commit retries internally, drivers expose the conflict/retry
  policy explicitly.
