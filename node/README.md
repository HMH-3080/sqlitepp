# Sqlite++ Node.js driver (N-API)

Build the native library and the N-API addon:

```sh
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh
```

`node/build.sh` compiles `node/sqlpp_addon.c` into `node/build/sqlpp.node`,
linking `libsqlpp.so` with an rpath to its directory. If you move `libsqlpp.so`,
set `SQLPP_ADDON` to the `.node` path and/or `LD_LIBRARY_PATH`.

**Windows x64:** build the DLL + import lib with Blood, then use the node-gyp
binding (`node/binding.gyp`) and helper script:

```powershell
blood build sqlpp --emit cdylib -o $env:TEMP\libsqlpp.dll
$env:SQLPP_LIB_DIR = $env:TEMP
./node/build.ps1
node --test node/test/sqlpp.test.mjs
```

The script copies `libsqlpp.lib` into `node/` for the binding link, runs
`node-gyp rebuild` (Node 22 N-API), and copies `libsqlpp.dll` beside
`node/build/Release/sqlpp.node`; `sqlpp.js` loads the Release path automatically.

Usage (synchronous API, CommonJS or ESM via createRequire):

```js
const sqlpp = require('./node/sqlpp.js');
const db = sqlpp.connect('/tmp/app.db', { shared: true });
db.exec('CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)');
db.run('INSERT INTO users VALUES (?, ?)', [1, 'alice']);
console.log(db.all('SELECT id, name FROM users WHERE id = ?', [1]));
db.close();
```

API:
- `connect(path, {shared = true, laneQuota})` -> `Database`
- `db.exec(sql)` -> `{ changes }`
- `db.run(sql, params?)` -> `{ changes }`
- `db.query(sql, params?)` -> `{ columns: [...], rows: [[...]] }`
- `db.all(sql, params?)` -> array of objects; `db.get(...)` -> object/undefined
- `db.prepare(sql)` -> `Statement` (`bindCount`, `bind`, `bindAll`, `reset`, `clearBindings`, `step`, `columns`, `row`, `finalize`)
- `db.begin()/commit()/rollback()/inTransaction()/transaction(fn)`
- `db.checkpoint() -> bool`, `db.setLaneQuota(bytes)`, `db.laneBytes`, `db.backup(path)`, `db.changes()`, `db.lastInsertRowid()`, `db.close()`
- Error classes: `SqlppError`, `SqlppInterfaceError`, `SqlppDatabaseError`, `SqlppOperationalError`, `SqlppIntegrityError`, `SqlppProgrammingError`, `SqlppNotSupportedError`; constants in `sqlpp.constants`.

Limits:
- Synchronous API (no async worker pool yet); Node event loop blocks during calls.
- `REAL` maps to JS `number` (floats), `BLOB` maps to Node `Buffer` / `Uint8Array`; `Date` parameters bind as UTC ISO `...mmmZ` text; UUID/DECIMAL/JSON/DATE/TIME values pass through as canonical strings.
- `INTEGER` results are JS `Number` (int64 values beyond 2^53 lose precision); use the C ABI or a future BigInt option for exact 64-bit values.
- Statements are materialized rows on step; finalize statements before closing DB (close auto-finalizes tracked statements).
- Tests: `SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh && node --test node/test/sqlpp.test.mjs`.
