# Sqlite++ Python driver (DB-API 2.0)

Build the native library, then point `SQLPP_LIBRARY` at it:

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
- PEP 249 API: `connect`, `Connection`, `Cursor`, transactions (`begin`/`commit`/`rollback`), `execute`, `executemany`, `executescript`, `fetchone/many/all`, iteration, `description`, `rowcount`, `lastrowid` (currently `None`), context manager, exceptions hierarchy, `paramstyle="qmark"`.
- Parameters: `None`, `int`/`bool`, `str`. `float`/`bytes` raise `NotSupportedError` until REAL/BLOB land in the engine (the C API returns `SQLPP_UNSUPPORTED`).
- Connections are serialized internally with a lock (one operation at a time); `threadsafety=1`. Prefer one connection per thread for concurrency.
- Rows are materialized in memory on first step of a SELECT; no streaming cursor yet.
- Extra helper methods on `Connection`: `checkpoint() -> bool`, `set_lane_quota(bytes)`, `lane_bytes`, `backup(path)`, `in_transaction`.
- The native library path is `SQLPP_LIBRARY` or searched near the package / `/tmp/libsqlpp.so`.

Tests:

```sh
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so python3 -m unittest discover -s python/tests -v
```
