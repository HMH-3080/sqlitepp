import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const sqlpp = require('../sqlpp.js');

function tmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'sqlpp-node-'));
}

test('module contract and CRUD', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    assert.ok(sqlpp.abiVersion() >= 1);
    const db = sqlpp.connect(dbPath, { shared: true });
    assert.equal(db.inTransaction(), false);
    db.exec('CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)');
    assert.equal(db.exec("INSERT INTO users VALUES (1, 'alice'), (2, 'bob')").changes, 2);
    assert.deepEqual(db.query('SELECT id, name FROM users ORDER BY id'), {
      columns: ['id', 'name'],
      rows: [[1, 'alice'], [2, 'bob']],
    });
    assert.deepEqual(db.all('SELECT id, name FROM users WHERE id > ? ORDER BY id', [0]), [
      { id: 1, name: 'alice' },
      { id: 2, name: 'bob' },
    ]);
    assert.deepEqual(db.get('SELECT name FROM users WHERE id = ?', [2]), { name: 'bob' });
    assert.equal(db.get('SELECT name FROM users WHERE id = ?', [99]), undefined);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('prepared statement bind reuse and row fetch', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)');
    const ins = db.prepare('INSERT INTO t VALUES (?, ?)');
    assert.equal(ins.bindCount(), 2);
    ins.bindAll([1, 'a']);
    assert.equal(ins.step(), sqlpp.constants.SQLPP_DONE);
    assert.equal(db.changes(), 1);
    ins.reset();
    ins.bindAll([2, null]);
    assert.equal(ins.step(), sqlpp.constants.SQLPP_DONE);
    ins.finalize();

    const sel = db.prepare('SELECT id, v FROM t ORDER BY id');
    assert.equal(sel.step(), sqlpp.constants.SQLPP_ROW);
    assert.deepEqual(sel.columns(), ['id', 'v']);
    assert.deepEqual(sel.row(), [1, 'a']);
    assert.equal(sel.step(), sqlpp.constants.SQLPP_ROW);
    assert.deepEqual(sel.row(), [2, null]);
    assert.equal(sel.step(), sqlpp.constants.SQLPP_DONE);
    sel.finalize();
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('transactions, rollback, commit and transaction helper', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE t (v INTEGER PRIMARY KEY)');
    db.begin();
    assert.equal(db.inTransaction(), true);
    db.run('INSERT INTO t VALUES (?)', [1]);
    db.rollback();
    assert.equal(db.get('SELECT COUNT(*) AS n FROM t').n, 0);
    const out = db.transaction((d) => {
      d.run('INSERT INTO t VALUES (?)', [2]);
      return 42;
    });
    assert.equal(out, 42);
    assert.equal(db.get('SELECT COUNT(*) AS n FROM t').n, 1);
    assert.throws(() => db.transaction((d) => {
      d.run('INSERT INTO t VALUES (?)', [3]);
      throw new Error('boom');
    }), /boom/);
    assert.equal(db.get('SELECT COUNT(*) AS n FROM t').n, 1);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('errors and unsupported bindings', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    assert.throws(() => db.prepare('SELECT FROM nowhere'), sqlpp.SqlppProgrammingError);
    db.exec('CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)');
    db.run('INSERT INTO u VALUES (?, ?)', [1, 'a@x']);
    assert.throws(() => db.run('INSERT INTO u VALUES (?, ?)', [1, 'b@x']), sqlpp.SqlppIntegrityError);
    assert.throws(() => db.run('INSERT INTO u VALUES (?, ?)', [2, 'a@x']), sqlpp.SqlppIntegrityError);
    assert.throws(() => db.run('SELECT id FROM u WHERE id = ?', []), /expected 1 parameters/);
    assert.throws(() => db.run('SELECT id FROM u WHERE id = ?', [{bad: true}]), sqlpp.SqlppInterfaceError);
    db.close();
    assert.throws(() => db.query('SELECT 1'), sqlpp.SqlppProgrammingError);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('REAL and BLOB bindings and results', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE rb (id INTEGER PRIMARY KEY, price REAL, data BLOB)');
    db.run('INSERT INTO rb VALUES (?, ?, ?)', [1, 1.5, Buffer.from([0, 255, 104, 105])]);
    db.run('INSERT INTO rb VALUES (?, ?, ?)', [2, 2, Buffer.alloc(0)]);
    assert.equal(db.get('SELECT price FROM rb WHERE id = ?', [1]).price, 1.5);
    const blob = db.get('SELECT data FROM rb WHERE id = ?', [1]).data;
    assert.ok(Buffer.isBuffer(blob));
    assert.deepEqual([...blob], [0, 255, 104, 105]);
    assert.equal(db.get('SELECT price FROM rb WHERE id = ?', [2]).price, 2.0);
    assert.deepEqual([...db.get('SELECT data FROM rb WHERE id = ?', [2]).data], []);
    assert.deepEqual(db.all('SELECT id FROM rb WHERE price > ? ORDER BY id', [0.5]), [{ id: 1 }, { id: 2 }]);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('executescript checkpoint lane quota and backup', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath, { laneQuota: 64 * 1024 });
    const res = db.exec("CREATE TABLE s (id INTEGER PRIMARY KEY, v TEXT); INSERT INTO s VALUES (1,'a'),(2,'b');");
    assert.equal(res.changes, 2);
    assert.equal(db.get('SELECT COUNT(*) AS n FROM s').n, 2);
    assert.ok(db.laneBytes > 0);
    assert.equal(db.checkpoint(), true);
    const bak = path.join(dir, 'backup.db');
    db.backup(bak);
    const bc = sqlpp.connect(bak);
    assert.equal(bc.get('SELECT COUNT(*) AS n FROM s').n, 2);
    bc.close();
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('multiple databases can write disjoint tables', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const setup = sqlpp.connect(dbPath);
    setup.exec('CREATE TABLE t1 (id INTEGER PRIMARY KEY, v TEXT); CREATE TABLE t2 (id INTEGER PRIMARY KEY, v TEXT);');
    setup.close();
    const c1 = sqlpp.connect(dbPath);
    const c2 = sqlpp.connect(dbPath);
    c1.begin();
    c2.begin();
    c1.run('INSERT INTO t1 VALUES (?, ?)', [1, 'one']);
    c2.run('INSERT INTO t2 VALUES (?, ?)', [2, 'two']);
    c1.commit();
    c2.commit();
    assert.deepEqual(c1.all('SELECT id, v FROM t1'), [{ id: 1, v: 'one' }]);
    assert.deepEqual(c1.all('SELECT id, v FROM t2'), [{ id: 2, v: 'two' }]);
    c1.close();
    c2.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('transaction retries typed conflicts with backoff', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE tr (id INTEGER PRIMARY KEY, v INTEGER NOT NULL);');
    let calls = 0;
    const out = db.transaction((c) => {
      calls += 1;
      if (calls < 3) {
        const e = new Error('synthetic conflict');
        e.code = -6; // SQLPP_CONFLICT
        throw e;
      }
      c.run('INSERT INTO tr VALUES (?, ?)', [1, 7]);
      return 42;
    });
    assert.equal(out, 42);
    assert.equal(calls, 3);
    assert.deepEqual(db.get('SELECT v FROM tr WHERE id = 1'), { v: 7 });
    let badCalls = 0;
    assert.throws(() => db.transaction(() => {
      badCalls += 1;
      const e = new Error('syntax error');
      e.code = -1; // SQLPP_SQL: not retryable
      throw e;
    }));
    assert.equal(badCalls, 1);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('lastInsertRowid and rowid virtual column', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE r (a TEXT, b INTEGER);');
    assert.equal(db.lastInsertRowid(), 0);
    db.run("INSERT INTO r VALUES ('q', 7), ('r', 8)");
    assert.equal(db.lastInsertRowid(), 2);
    assert.deepEqual(db.get('SELECT last_insert_rowid() AS n FROM r'), { n: 2 });
    assert.deepEqual(db.query('SELECT rowid, a FROM r WHERE rowid = 2'), {
      columns: ['rowid', 'a'],
      rows: [[2, 'r']],
    });
    assert.deepEqual(db.all('SELECT rowid AS rid FROM r ORDER BY rowid DESC'), [{ rid: 2 }, { rid: 1 }]);
    db.run('UPDATE r SET b = 9 WHERE rowid = 1');
    assert.equal(db.lastInsertRowid(), 2);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('strict type adapters accept Date and canonical text types', () => {
  const dir = tmpDir();
  const dbPath = path.join(dir, 'main.db');
  try {
    const db = sqlpp.connect(dbPath);
    db.exec('CREATE TABLE ta (id INTEGER PRIMARY KEY, flag BOOLEAN, u UUID, d DATE, ts TIMESTAMP, j JSON, m DECIMAL(10,2));');
    const dt = new Date(Date.UTC(2024, 0, 1, 10, 0, 0, 0));
    const cur = db.run(
      'INSERT INTO ta (flag, u, d, ts, j, m) VALUES (?,?,?,?,?,?)',
      [true, '550E8400-E29B-41D4-A716-446655440000', dt, dt, '{"a":1}', '0.30']
    );
    assert.equal(cur.changes, 1);
    assert.deepEqual(db.get('SELECT flag, u, d, ts, j, m FROM ta'), {
      flag: 1,
      u: '550e8400-e29b-41d4-a716-446655440000',
      d: '2024-01-01',
      ts: '2024-01-01T10:00:00.000Z',
      j: '{"a":1}',
      m: '0.30',
    });
    assert.throws(() => db.run('INSERT INTO ta (m) VALUES (?)', ['1.234']), sqlpp.SqlppDatabaseError);
    db.close();
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
