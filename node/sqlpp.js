'use strict';

const path = require('path');

const SQLPP_OK = 0;
const SQLPP_ROW = 100;
const SQLPP_DONE = 101;
const SQLPP_SQL = -1;
const SQLPP_BUSY = -5;
const SQLPP_CONFLICT = -6;
const SQLPP_IO = -10;
const SQLPP_CORRUPT = -11;
const SQLPP_NOTFOUND = -12;
const SQLPP_STALE = -13;
const SQLPP_BADPAGE = -14;
const SQLPP_MISUSE = -21;
const SQLPP_RANGE = -25;
const SQLPP_QUOTA = -26;
const SQLPP_TOO_MANY_SNAPSHOTS = -27;
const SQLPP_UNSUPPORTED = -1001;
const SQLPP_INTEGER = 1;
const SQLPP_REAL = 2;
const SQLPP_TEXT = 3;
const SQLPP_BLOB = 4;
const SQLPP_NULL = 5;
const OPEN_EXCLUSIVE = 0;
const OPEN_SHARED = 1;

function sleepSyncMs(ms) {
  if (ms <= 0) return;
  if (ms < 1) {
    const end = Date.now() + ms;
    while (Date.now() < end) {}
    return;
  }
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

class SqlppError extends Error {
  constructor(code, message) {
    super(message || `sqlpp error ${code}`);
    this.name = 'SqlppError';
    this.code = code;
  }
}
class SqlppInterfaceError extends SqlppError {}
class SqlppDatabaseError extends SqlppError {}
class SqlppOperationalError extends SqlppDatabaseError {}
class SqlppIntegrityError extends SqlppDatabaseError {}
class SqlppProgrammingError extends SqlppDatabaseError {}
class SqlppNotSupportedError extends SqlppDatabaseError {}

function mapError(code, message) {
  const msg = message || `sqlpp error ${code}`;
  const low = msg.toLowerCase();
  if (code === SQLPP_SQL) {
    if (['unique', 'not null', 'duplicate', 'constraint'].some(k => low.includes(k))) return new SqlppIntegrityError(code, msg);
    if (['no such', 'syntax', 'unexpected', 'expected ', 'unknown', 'trailing'].some(k => low.includes(k))) return new SqlppProgrammingError(code, msg);
    return new SqlppDatabaseError(code, msg);
  }
  if ([SQLPP_BUSY, SQLPP_CONFLICT, SQLPP_IO, SQLPP_NOTFOUND, SQLPP_STALE, SQLPP_TOO_MANY_SNAPSHOTS].includes(code)) return new SqlppOperationalError(code, msg);
  if ([SQLPP_CORRUPT, SQLPP_BADPAGE].includes(code)) return new SqlppDatabaseError(code, msg);
  if ([SQLPP_MISUSE, SQLPP_RANGE].includes(code)) return new SqlppInterfaceError(code, msg);
  if (code === SQLPP_UNSUPPORTED) return new SqlppNotSupportedError(code, msg);
  return new SqlppDatabaseError(code, msg);
}

let addon = null;
function loadAddon() {
  if (addon) return addon;
  const candidates = [
    process.env.SQLPP_ADDON,
    path.join(__dirname, 'build', 'sqlpp.node'),
    path.join(__dirname, 'build', 'Release', 'sqlpp.node'),
  ].filter(Boolean);
  let lastErr = null;
  for (const p of candidates) {
    try {
      addon = require(p);
      return addon;
    } catch (err) {
      lastErr = err;
    }
  }
  throw new SqlppInterfaceError(-100, `cannot load Node addon (${lastErr ? lastErr.message : 'build it with node/build.sh'})`);
}

class Statement {
  constructor(db, handle, sql) {
    this.db = db;
    this.sql = sql;
    this._handle = handle;
    this._closed = false;
    this._description = null;
  }
  _check() {
    if (this._closed) throw new SqlppProgrammingError(SQLPP_MISUSE, 'statement is closed');
    this.db._checkOpen();
  }
  _stmtError() {
    try { return this.db._api.stmtErrmsg(this._handle) || ''; } catch { return ''; }
  }
  _throw(rc) {
    const msg = this._stmtError() || this.db._connError();
    throw mapError(rc, msg);
  }
  bindCount() { this._check(); return this.db._api.bindCount(this._handle); }
  bind(idx, value) {
    this._check();
    const api = this.db._api;
    let rc;
    if (value === null || value === undefined) rc = api.bindNull(this._handle, idx);
    else if (typeof value === 'boolean') rc = api.bindI64(this._handle, idx, value ? 1 : 0);
    else if (typeof value === 'bigint') rc = api.bindI64(this._handle, idx, value);
    else if (typeof value === 'number') {
      if (Number.isInteger(value)) {
        if (!Number.isSafeInteger(value)) throw new SqlppInterfaceError(SQLPP_RANGE, 'only safe integer numbers are supported; use bigint for larger int64 values');
        rc = api.bindI64(this._handle, idx, value);
      } else {
        rc = api.bindReal(this._handle, idx, value);
      }
    } else if (value instanceof Date) rc = api.bindText(this._handle, idx, value.toISOString());
    else if (typeof value === 'string') rc = api.bindText(this._handle, idx, value);
    else if (value instanceof Uint8Array || Buffer.isBuffer(value)) {
      const buf = Buffer.isBuffer(value) ? value : Buffer.from(value.buffer, value.byteOffset, value.byteLength);
      rc = api.bindBlob(this._handle, idx, buf);
    } else {
      throw new SqlppInterfaceError(SQLPP_MISUSE, `unsupported parameter type ${typeof value}`);
    }
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  bindAll(params) {
    this._check();
    if (params === undefined || params === null) params = [];
    if (!Array.isArray(params)) throw new SqlppInterfaceError(SQLPP_MISUSE, 'parameters must be an array');
    const expected = this.bindCount();
    if (params.length !== expected) throw new SqlppProgrammingError(SQLPP_SQL, `expected ${expected} parameters, got ${params.length}`);
    for (let i = 0; i < params.length; i++) {
      const v = params[i];
      this.bind(i + 1, v);
    }
    return this;
  }
  reset() {
    this._check();
    const rc = this.db._api.reset(this._handle);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  clearBindings() {
    this._check();
    const rc = this.db._api.clearBindings(this._handle);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  step() {
    this._check();
    const rc = this.db._api.step(this._handle);
    if (rc !== SQLPP_ROW && rc !== SQLPP_DONE) this._throw(rc);
    if (rc === SQLPP_ROW && this._description === null) {
      this._readDescription();
    } else if (this._description === null) {
      // DONE on first call: columns may still exist for an empty SELECT.
      this._readDescription();
    }
    return rc;
  }
  _readDescription() {
    const api = this.db._api;
    const ncol = api.columnCount(this._handle);
    if (ncol > 0) {
      const cols = [];
      for (let i = 0; i < ncol; i++) cols.push(api.columnName(this._handle, i));
      this._description = cols;
    } else {
      this._description = null;
    }
  }
  columns() { this._check(); return this._description || []; }
  row() {
    this._check();
    const api = this.db._api;
    const ncol = api.columnCount(this._handle);
    if (ncol === 0) return null;
    const out = [];
    for (let i = 0; i < ncol; i++) {
      const t = api.columnType(this._handle, i);
      if (t === SQLPP_NULL) out.push(null);
      else if (t === SQLPP_INTEGER) out.push(api.columnI64(this._handle, i));
      else if (t === SQLPP_REAL) out.push(api.columnReal(this._handle, i));
      else if (t === SQLPP_TEXT) out.push(api.columnText(this._handle, i));
      else if (t === SQLPP_BLOB) out.push(api.columnBlob(this._handle, i));
      else if (t < 0) this._throw(t);
      else throw new SqlppNotSupportedError(SQLPP_UNSUPPORTED, `unsupported column type ${t}`);
    }
    return out;
  }
  finalize() {
    if (this._closed) return;
    this._closed = true;
    try { this.db._api.stmtClose(this._handle); } finally { this.db._stmts.delete(this); }
  }
  close() { this.finalize(); }
  [Symbol.dispose]() { this.finalize(); }
}

class Database {
  constructor(filename, options = {}) {
    if (typeof filename !== 'string' || filename.length === 0) throw new SqlppInterfaceError(SQLPP_MISUSE, 'database path must be a non-empty string');
    this._api = loadAddon();
    this._closed = false;
    this._stmts = new Set();
    this._stmtCache = new Map();
    this._stmtCacheCount = 0;
    this._stmtCacheMax = 64;
    const shared = options.shared !== false;
    const flags = shared ? OPEN_SHARED : OPEN_EXCLUSIVE;
    const [rc, handle] = this._api.open(filename, flags);
    if (rc !== SQLPP_OK) throw mapError(rc, `cannot open database ${filename}`);
    this._handle = handle;
    if (options.laneQuota !== undefined && options.laneQuota !== null) this.setLaneQuota(options.laneQuota);
  }
  _checkOpen() {
    if (this._closed) throw new SqlppProgrammingError(SQLPP_MISUSE, 'database is closed');
  }
  _connError() {
    try { return this._api.errmsg(this._handle) || ''; } catch { return ''; }
  }
  _throw(rc) { throw mapError(rc, this._connError()); }
  prepare(sql) {
    this._checkOpen();
    if (typeof sql !== 'string') throw new SqlppProgrammingError(SQLPP_SQL, 'SQL must be a string');
    const [rc, handle] = this._api.prepare(this._handle, sql);
    if (rc !== SQLPP_OK) this._throw(rc);
    const st = new Statement(this, handle, sql);
    this._stmts.add(st);
    return st;
  }
  exec(sql) {
    this._checkOpen();
    if (typeof sql !== 'string') throw new SqlppProgrammingError(SQLPP_SQL, 'SQL must be a string');
    const rc = this._api.exec(this._handle, sql);
    if (rc !== SQLPP_OK) this._throw(rc);
    return { changes: this._api.changes(this._handle) };
  }
  _acquire(sql) {
    const pool = this._stmtCache.get(sql);
    if (pool && pool.length > 0) {
      this._stmtCacheCount--;
      return pool.pop();
    }
    return this.prepare(sql);
  }
  _release(st, ok) {
    if (st._closed) return;
    if (!ok || this._closed || this._stmtCacheCount >= this._stmtCacheMax) {
      st.finalize();
      return;
    }
    try {
      st.reset();
    } catch (_) {
      st.finalize();
      return;
    }
    let pool = this._stmtCache.get(st.sql);
    if (!pool) {
      pool = [];
      this._stmtCache.set(st.sql, pool);
    }
    pool.push(st);
    this._stmtCacheCount++;
  }
  run(sql, params = []) {
    const st = this._acquire(sql);
    let ok = false;
    try {
      st.bindAll(params);
      const rc = st.step();
      if (rc !== SQLPP_DONE) {
        // Drain rows if the statement returned rows; expose changes=0.
        while (st.step() === SQLPP_ROW) {}
      }
      const out = { changes: this._api.changes(this._handle) };
      ok = true;
      return out;
    } finally {
      this._release(st, ok);
    }
  }
  query(sql, params = []) {
    const st = this._acquire(sql);
    let ok = false;
    try {
      st.bindAll(params);
      const columns = [];
      const rows = [];
      let started = false;
      for (;;) {
        const rc = st.step();
        if (rc === SQLPP_DONE) {
          if (!started) {
            for (const c of st.columns()) columns.push(c);
          }
          break;
        }
        if (rc === SQLPP_ROW) {
          started = true;
          if (columns.length === 0) {
            for (const c of st.columns()) columns.push(c);
          }
          rows.push(st.row());
        }
      }
      const out = { columns, rows };
      ok = true;
      return out;
    } finally {
      this._release(st, ok);
    }
  }
  all(sql, params = []) {
    const { columns, rows } = this.query(sql, params);
    const objs = [];
    for (const row of rows) {
      const o = {};
      for (let i = 0; i < columns.length; i++) o[columns[i]] = row[i];
      objs.push(o);
    }
    return objs;
  }
  get(sql, params = []) {
    const rows = this.all(sql, params);
    return rows.length > 0 ? rows[0] : undefined;
  }
  begin() {
    this._checkOpen();
    const rc = this._api.begin(this._handle);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  commit() {
    this._checkOpen();
    if (!this.inTransaction()) return this;
    const rc = this._api.commit(this._handle);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  rollback() {
    this._checkOpen();
    if (!this.inTransaction()) return this;
    const rc = this._api.rollback(this._handle);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  inTransaction() { this._checkOpen(); return this._api.inTransaction(this._handle); }
  transaction(fn, opts = {}) {
    const maxAttempts = opts.maxAttempts ?? 16;
    const baseDelayMs = opts.baseDelayMs ?? 0.05;
    const maxDelayMs = opts.maxDelayMs ?? 2;
    let attempt = 0;
    for (;;) {
      attempt += 1;
      try {
        this.begin();
        const out = fn(this);
        this.commit();
        return out;
      } catch (err) {
        try { this.rollback(); } catch (_) {}
        const code = err && err.code;
        const retryable = code === SQLPP_CONFLICT || code === SQLPP_BUSY || code === SQLPP_STALE || code === SQLPP_TOO_MANY_SNAPSHOTS;
        if (!retryable || attempt >= maxAttempts) throw err;
        const backoff = Math.min(baseDelayMs * 2 ** (attempt - 1), maxDelayMs);
        sleepSyncMs(backoff * (1 + Math.random() * 0.5));
      }
    }
  }
  checkpoint() {
    this._checkOpen();
    const rc = this._api.checkpoint(this._handle);
    if (rc === SQLPP_OK) return true;
    if (rc === 1) return false;
    this._throw(rc);
  }
  setLaneQuota(bytes) {
    this._checkOpen();
    const rc = this._api.setLaneQuota(this._handle, BigInt(bytes));
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  setTxQuotaPages(pages) {
    this._checkOpen();
    const rc = this._api.setTxQuotaPages(this._handle, BigInt(pages));
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  setPageQuotaPages(pages) {
    this._checkOpen();
    const rc = this._api.setPageQuotaPages(this._handle, BigInt(pages));
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  get laneBytes() {
    this._checkOpen();
    return this._api.laneBytes(this._handle);
  }
  backup(destination) {
    this._checkOpen();
    const rc = this._api.backup(this._handle, destination);
    if (rc !== SQLPP_OK) this._throw(rc);
    return this;
  }
  changes() { this._checkOpen(); return this._api.changes(this._handle); }
  lastInsertRowid() { this._checkOpen(); return this._api.lastInsertRowid(this._handle); }
  close() {
    if (this._closed) return;
    for (const st of [...this._stmts]) {
      try { st.finalize(); } catch (_) {}
    }
    this._stmts.clear();
    this._stmtCache.clear();
    this._stmtCacheCount = 0;
    this._closed = true;
    this._api.close(this._handle);
  }
  [Symbol.dispose]() { this.close(); }
}

function connect(filename, options) { return new Database(filename, options); }

module.exports = {
  connect, Database, Statement,
  SqlppError, SqlppInterfaceError, SqlppDatabaseError, SqlppOperationalError,
  SqlppIntegrityError, SqlppProgrammingError, SqlppNotSupportedError,
  constants: { SQLPP_OK, SQLPP_ROW, SQLPP_DONE, SQLPP_SQL, SQLPP_BUSY, SQLPP_CONFLICT,
    SQLPP_IO, SQLPP_CORRUPT, SQLPP_NOTFOUND, SQLPP_STALE, SQLPP_BADPAGE,
    SQLPP_MISUSE, SQLPP_RANGE, SQLPP_QUOTA, SQLPP_TOO_MANY_SNAPSHOTS, SQLPP_UNSUPPORTED, SQLPP_INTEGER, SQLPP_REAL,
    SQLPP_TEXT, SQLPP_BLOB, SQLPP_NULL, OPEN_EXCLUSIVE, OPEN_SHARED },
  abiVersion: () => loadAddon().abiVersion(),
};
