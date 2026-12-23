'use strict';

const cluster = require('node:cluster');
const os = require('node:os');
const { DatabaseSync, backup } = require('node:sqlite');
const express = require(require.resolve('express', { paths: [__dirname + '/../express/node_modules', __dirname] }));

const PORT = Number(process.env.PORT || 18092);
const WORKERS = Number(process.env.WEB_CONCURRENCY || 1);
const DB_PATH = process.env.SQLITE_DB_PATH || '/tmp/sqlite_web_express.db';
const BACKUP_PATH = process.env.SQLITE_BACKUP_PATH || DB_PATH + '.backup';
const SEED_COUNT = Number(process.env.SQLITE_SEED_COUNT || 0);

const SCHEMA_STMTS = [
  'CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)',
  'CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, balance INTEGER NOT NULL)',
  'CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL)',
];

function sleepSync(ms) { const end = Date.now() + ms; while (Date.now() < end) {} }
function isLocked(err) {
  const m = String((err && err.message) || '').toLowerCase();
  return m.includes('locked') || m.includes('busy');
}
function isUnique(err) {
  return String((err && err.message) || '').toLowerCase().includes('unique constraint');
}

function openDb() {
  const db = new DatabaseSync(DB_PATH);
  db.exec('PRAGMA journal_mode=WAL');
  db.exec('PRAGMA synchronous=FULL');
  db.exec('PRAGMA busy_timeout=5000');
  return db;
}

function ensureSchemaAndSeed(db) {
  for (const stmt of SCHEMA_STMTS) db.exec(stmt);
  if (SEED_COUNT > 0) {
    const count = db.prepare('SELECT COUNT(*) AS n FROM users').get().n;
    if (count === 0) {
      for (let i = 1; i <= SEED_COUNT; i++) {
        try { db.prepare('INSERT OR IGNORE INTO users VALUES (?, ?)').run(i, 'user' + i); } catch (_) {}
        try { db.prepare('INSERT OR IGNORE INTO accounts VALUES (?, ?, ?)').run(i, i, 1000000); } catch (_) {}
      }
    }
  }
}

function createApp(db) {
  const app = express();
  app.use(express.json());
  const one = (sql, params = []) => db.prepare(sql).get(...params);
  const all = (sql, params = []) => db.prepare(sql).all(...params);
  const runOnce = (sql, params = []) => Number(db.prepare(sql).run(...params).changes);
  const run = (sql, params = []) => {
    for (let attempt = 1; ; attempt++) {
      try { return runOnce(sql, params); }
      catch (err) {
        if (!isLocked(err) || attempt >= 64) {
          if (isLocked(err)) { const e = new Error('too many write conflicts: ' + err.message); e.code = -6; throw e; }
          throw err;
        }
        sleepSync(Math.min(50, attempt * 2));
      }
    }
  };

  app.get('/health', (_req, res) => res.json({ status: 'ok', pid: process.pid }));
  app.post('/users', (req, res) => {
    const { id, name } = req.body || {};
    run('INSERT INTO users VALUES (?, ?)', [id, name]);
    res.json({ id, name });
  });
  app.get('/users/:id', (req, res) => {
    const r = one('SELECT id, name FROM users WHERE id = ?', [Number(req.params.id)]);
    if (!r) return res.status(404).json({ error: 'user not found' });
    res.json(r);
  });
  app.delete('/users/:id', (req, res) => {
    const n = run('DELETE FROM users WHERE id = ?', [Number(req.params.id)]);
    if (n === 0) return res.status(404).json({ error: 'user not found' });
    res.json({ deleted: n });
  });
  app.post('/accounts', (req, res) => {
    const { id, user_id, balance } = req.body || {};
    run('INSERT INTO accounts VALUES (?, ?, ?)', [id, user_id, balance]);
    res.json({ id, user_id, balance });
  });
  app.get('/accounts/:id', (req, res) => {
    const r = one('SELECT id, user_id, balance FROM accounts WHERE id = ?', [Number(req.params.id)]);
    if (!r) return res.status(404).json({ error: 'account not found' });
    res.json(r);
  });
  app.post('/orders', (req, res) => {
    const { id, user_id, item, qty } = req.body || {};
    run('INSERT INTO orders VALUES (?, ?, ?, ?)', [id, user_id, item, qty]);
    res.json({ id, user_id, item, qty });
  });
  app.get('/orders/:id', (req, res) => {
    const r = one('SELECT id, user_id, item, qty FROM orders WHERE id = ?', [Number(req.params.id)]);
    if (!r) return res.status(404).json({ error: 'order not found' });
    res.json(r);
  });
  app.delete('/orders/:id', (req, res) => {
    const n = run('DELETE FROM orders WHERE id = ?', [Number(req.params.id)]);
    if (n === 0) return res.status(404).json({ error: 'order not found' });
    res.json({ deleted: n });
  });
  app.post('/transfer', (req, res, next) => {
    const { from_id: fromId, to_id: toId, amount } = req.body || {};
    if (amount <= 0 || fromId === toId) return res.status(400).json({ error: 'invalid transfer' });
    let attempt = 0;
    for (;;) {
      attempt++;
      let inTx = false;
      try {
        db.exec('BEGIN IMMEDIATE');
        inTx = true;
        const src = one('SELECT balance FROM accounts WHERE id = ?', [fromId]);
        const dst = one('SELECT balance FROM accounts WHERE id = ?', [toId]);
        if (!src || !dst) {
          db.exec('ROLLBACK');
          inTx = false;
          return res.status(404).json({ error: 'account not found' });
        }
        if (src.balance < amount) {
          db.exec('ROLLBACK');
          inTx = false;
          return res.status(400).json({ error: 'insufficient balance' });
        }
        const newSrc = src.balance - amount;
        const newDst = dst.balance + amount;
        db.prepare('UPDATE accounts SET balance = ? WHERE id = ?').run(newSrc, fromId);
        db.prepare('UPDATE accounts SET balance = ? WHERE id = ?').run(newDst, toId);
        db.exec('COMMIT');
        inTx = false;
        return res.json({ from_balance: newSrc, to_balance: newDst });
      } catch (err) {
        try { if (inTx) db.exec('ROLLBACK'); } catch (_) {}
        if (!isLocked(err) || attempt >= 64) return next(err);
        sleepSync(Math.min(50, attempt * 2));
      }
    }
  });
  app.get('/admin/summary', (_req, res) => {
    const a = one('SELECT SUM(balance) AS total, COUNT(*) AS n FROM accounts');
    const users = one('SELECT COUNT(*) AS n FROM users').n;
    const orders = one('SELECT COUNT(*) AS n FROM orders').n;
    res.json({ total_balance: a.total || 0, accounts: a.n, users, orders });
  });
  app.post('/admin/checkpoint', (_req, res) => {
    const r = one('PRAGMA wal_checkpoint(PASSIVE)');
    const busy = r ? r.busy : 0;
    res.json({ done: busy === 0, busy });
  });
  app.post('/admin/backup', async (req, res, next) => {
    const dest = (req.body && req.body.path) || BACKUP_PATH;
    try {
      await backup(db, dest);
      const bc = new DatabaseSync(dest, { readOnly: true });
      try {
        const a = bc.prepare('SELECT SUM(balance) AS total, COUNT(*) AS n FROM accounts').get();
        bc.prepare('SELECT COUNT(*) AS n FROM users').all();
        res.json({ path: dest, total_balance: a.total || 0, accounts: a.n });
      } finally { bc.close(); }
    } catch (err) {
      if (isLocked(err)) return res.status(503).json({ error: err.message });
      next(err);
    }
  });
  app.use((err, _req, res, _next) => {
    let status = 500;
    const msg = String((err && err.message) || err);
    if (isUnique(err)) status = 409;
    else if (isLocked(err) || (err && err.code === -6)) status = 503;
    else if (msg.toLowerCase().includes('syntax') || msg.toLowerCase().includes('no such')) status = 400;
    res.status(status).json({ error: msg, code: err && err.code });
  });
  return app;
}

function startServer() {
  const db = openDb();
  ensureSchemaAndSeed(db);
  const app = createApp(db);
  const server = app.listen(PORT, () => console.log(`sqlite express worker ${process.pid} listening on ${PORT}`));
  const shutdown = () => { server.close(() => { db.close(); process.exit(0); }); };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
}

if (WORKERS > 1 && cluster.isPrimary) {
  const setup = openDb();
  try { ensureSchemaAndSeed(setup); } finally { setup.close(); }
  const n = Math.min(WORKERS, os.cpus().length);
  for (let i = 0; i < n; i++) cluster.fork();
  const stopAll = () => {
    for (const w of Object.values(cluster.workers || {})) {
      try { w.process.kill('SIGTERM'); } catch (_) {}
    }
    setTimeout(() => process.exit(0), 800);
  };
  process.on('SIGTERM', stopAll);
  process.on('SIGINT', stopAll);
  cluster.on('exit', (worker, code, signal) => {
    if (code !== 0 && signal !== 'SIGTERM') console.error(`worker ${worker.process.pid} exited ${code}/${signal}`);
  });
} else {
  startServer();
}
