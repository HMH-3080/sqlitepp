# Sqlite++ Python driver (DB-API 2.0)

Release wheels (`sqlpp-<version>-py3-none-linux_x86_64.whl` /
`sqlpp-<version>-py3-none-win_amd64.whl`) bundle the native library; install
one with `python -m pip install <wheel>` (generic Linux tag, not on PyPI yet).

For a source checkout, build the native library and point `SQLPP_LIBRARY` at it:

```sh
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so python3 ...
```

Example:

```python
import sqlpp
conn = sqlpp.connect("/tmp/app.db", shared=True)
conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
conn.execute("INSERT INTO users VALUES (?, ?)", (1, "alice"))
for row in conn.execute("SELECT id, name FROM users WHERE id = ?", (1,)):
    print(row)
conn.close()
```

Supported/limits:
- PEP 249 API: `connect`, `Connection`, `Cursor`, transactions (`begin`/`commit`/`rollback`), `execute`, `executemany`, `executescript`, `fetchone/many/all`, iteration, `description`, `rowcount`, `lastrowid` (updated from `sqlpp_last_insert_rowid` after every execute), context manager, exceptions hierarchy, `paramstyle="qmark"`.
- Parameters: `None`, `int`/`bool`, `str`, `float` (REAL), `bytes`/`bytearray`/`memoryview` (BLOB), plus `uuid.UUID` (canonical lowercase text), `decimal.Decimal` (exact fixed text), `datetime.datetime` (UTC `...mmmZ`), `datetime.date`, `datetime.time`; results map to `None`/`int`/`str`/`float`/`bytes` (new SQL types pass through as canonical text).
- Connections are serialized internally with a lock (one operation at a time); `threadsafety=1`. Prefer one connection per thread for concurrency.
- Rows are materialized in memory on first step of a SELECT; no streaming cursor yet.
- Hot-path FFI optimizations: per-SQL parameter-count cache (depends only on SQL text),
  reusable per-connection ctypes scratch buffer, per-cursor column count reused for
  every row, and `fetchall`/`fetchmany` under one lock. Column descriptions are
  rebuilt on each execute (not cached across executions) so DDL from another
  connection or process—including same-count `RENAME COLUMN`—always yields fresh
  names and column counts.
- Extra helper methods on `Connection`: `checkpoint() -> bool`, `set_lane_quota(bytes)`, `lane_bytes`, `backup(path)`, `in_transaction`.
- The native library path is `SQLPP_LIBRARY` or searched near the package / `/tmp/libsqlpp.so`.

Tests:

```sh
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so python3 -m unittest discover -s python/tests -v
```
