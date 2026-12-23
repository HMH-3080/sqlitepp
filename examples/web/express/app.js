'use strict';

const cluster = require('node:cluster');
const os = require('node:os');
const path = require('node:path');
const express = require('express');
const sqlpp = require(path.join(__dirname, '../../../node/sqlpp.js'));

const PORT = Number(process.env.PORT || 18082);
const WORKERS = Number(process.env.WEB_CONCURRENCY || 1);
const DB_PATH = process.env.SQLPP_DB_PATH || '/tmp/sqlpp_web_express.db';
const BACKUP_PATH = process.env.SQLPP_BACKUP_PATH || DB_PATH + '.backup';
const SEED_COUNT = Number(process.env.SQLPP_SEED_COUNT || 0);
const LANE_QUOTA = Number(process.env.SQLPP_LANE_QUOTA || 0) || undefined;

const SCHEMA_STMTS = [
  'CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)',
  'CREATE TABLE accounts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, balance INTEGER NOT NULL)',
  'CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL)',
];

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

function ensureSchemaAndSeed(db) {
  for (const stmt of SCHEMA_STMTS) {
    try { db.exec(stmt); } catch (_) {}
  }
  db.get('SELECT COUNT(*) AS n FROM users');
  db.get('SELECT COUNT(*) AS n FROM accounts');
  db.get('SELECT COUNT(*) AS n FROM orders');
  if (SEED_COUNT > 0) {
    const count = db.get('SELECT COUNT(*) AS n FROM users').n;
    if (count === 0) {
      for (let i = 1; i <= SEED_COUNT; i++) {
        try { db.run('INSERT INTO users VALUES (?, ?)', [i, 'user' + i]); } catch (_) {}
        try { db.run('INSERT INTO accounts VALUES (?, ?, ?)', [i, i, 1000000]); } catch (_) {}
      }
    }
  }
}

function isRetryable(err) {
  return err && typeof err.code === 'number' && (err.code === -5 || err.code === -6);
}

function createApp(db) {
  const app = express();
  app.use(express.json());
  const runOnce = (sql, params = []) => db.run(sql, params).changes;
  const run = (sql, params = []) => {
    for (let attempt = 1; ; attempt++) {
      try {
        return runOnce(sql, params);
      } catch (err) {
        if (!isRetryable(err) || attempt >= 64) {
          if (isRetryable(err)) throw new sqlpp.SqlppOperationalError(-6, 'too many write conflicts: ' + err.message);
          throw err;
        }
        sleepSync(Math.min(20, attempt));
      }
    }
  };
  const one = (sql, params = []) => db.query(sql, params);
  const sleepSync = (ms) => { const end = Date.now() + ms; while (Date.now() < end) {} };

  app.get('/health', (_req, res) => {
    res.json({ status: 'ok', pid: process.pid, abi: sqlpp.abiVersion() });
  });

  app.post('/users', (req, res) => {
    const { id, name } = req.body || {};
    run('INSERT INTO users VALUES (?, ?)', [id, name]);
    res.json({ id, name });
  });
  app.get('/users/:id', (req, res) => {
    const r = db.get('SELECT id, name FROM users WHERE id = ?', [Number(req.params.id)]);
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
    const r = db.get('SELECT id, user_id, balance FROM accounts WHERE id = ?', [Number(req.params.id)]);
    if (!r) return res.status(404).json({ error: 'account not found' });
    res.json(r);
  });

  app.post('/orders', (req, res) => {
    const { id, user_id, item, qty } = req.body || {};
    run('INSERT INTO orders VALUES (?, ?, ?, ?)', [id, user_id, item, qty]);
    res.json({ id, user_id, item, qty });
  });
  app.get('/orders/:id', (req, res) => {
    const r = db.get('SELECT id, user_id, item, qty FROM orders WHERE id = ?', [Number(req.params.id)]);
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
      try {
        db.begin();
        const src = db.get('SELECT balance FROM accounts WHERE id = ?', [fromId]);
        const dst = db.get('SELECT balance FROM accounts WHERE id = ?', [toId]);
        if (!src || !dst) {
          db.rollback();
          return res.status(404).json({ error: 'account not found' });
        }
        if (src.balance < amount) {
          db.rollback();
          return res.status(400).json({ error: 'insufficient balance' });
        }
        const newSrc = src.balance - amount;
        const newDst = dst.balance + amount;
        db.run('UPDATE accounts SET balance = ? WHERE id = ?', [newSrc, fromId]);
        db.run('UPDATE accounts SET balance = ? WHERE id = ?', [newDst, toId]);
        db.commit();
        return res.json({ from_balance: newSrc, to_balance: newDst });
      } catch (err) {
        try { db.rollback(); } catch (_) {}
        if (!isRetryable(err) || attempt >= 64) return next(err);
        sleepSync(Math.min(20, attempt));
      }
    }
  });

  app.get('/admin/summary', (_req, res) => {
    const a = db.get('SELECT SUM(balance) AS total, COUNT(*) AS n FROM accounts');
    const users = db.get('SELECT COUNT(*) AS n FROM users').n;
    const orders = db.get('SELECT COUNT(*) AS n FROM orders').n;
    res.json({ total_balance: a.total || 0, accounts: a.n, users, orders });
  });

  app.post('/admin/checkpoint', (_req, res) => {
    res.json({ done: db.checkpoint() });
  });

  app.post('/admin/backup', (req, res, next) => {
    const dest = (req.body && req.body.path) || BACKUP_PATH;
    try {
      db.backup(dest);
      const bc = sqlpp.connect(dest, { shared: true });
      try {
        const a = bc.get('SELECT SUM(balance) AS total, COUNT(*) AS n FROM accounts');
        bc.get('SELECT COUNT(*) AS n FROM users');
        bc.get('SELECT COUNT(*) AS n FROM orders');
        res.json({ path: dest, total_balance: a.total || 0, accounts: a.n });
      } finally {
        bc.close();
      }
    } catch (err) {
      if (String(err.message || '').toLowerCase().includes('active transactions') || isRetryable(err)) {
        return res.status(503).json({ error: err.message });
      }
      next(err);
    }
  });

  app.use((err, _req, res, _next) => {
    const code = err && err.code;
    let status = 500;
    if (err instanceof sqlpp.SqlppIntegrityError) status = 409;
    else if (err instanceof sqlpp.SqlppOperationalError) status = 503;
    else if (err instanceof sqlpp.SqlppProgrammingError) status = 400;
    res.status(status).json({ error: err.message || String(err), code });
  });
  return app;
}

function startServer() {
  const db = sqlpp.connect(DB_PATH, { shared: true, laneQuota: LANE_QUOTA });
  ensureSchemaAndSeed(db);
  const app = createApp(db);
  const server = app.listen(PORT, () => {
    console.log(`express sqlpp worker ${process.pid} listening on ${PORT}`);
  });
  const shutdown = () => { server.close(() => { db.close(); process.exit(0); }); };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
}

if (WORKERS > 1 && cluster.isPrimary) {
  // Initialize schema once before forking so workers do not race DDL.
  const setup = sqlpp.connect(DB_PATH, { shared: true });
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
