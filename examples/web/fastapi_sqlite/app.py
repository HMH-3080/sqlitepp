"""Sample FastAPI app backed by ordinary SQLite3 (WAL, synchronous=FULL, BEGIN IMMEDIATE).

Environment:
  SQLITE_DB_PATH     database path (default /tmp/sqlite_web_fastapi.db)
  SQLITE_BACKUP_PATH backup destination (default <db>.backup)
  SQLITE_SEED_COUNT  seed this many users/accounts with balance 1_000_000
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

DB_PATH = os.environ.get("SQLITE_DB_PATH", "/tmp/sqlite_web_fastapi.db")
BACKUP_PATH = os.environ.get("SQLITE_BACKUP_PATH", DB_PATH + ".backup")
SEED_COUNT = int(os.environ.get("SQLITE_SEED_COUNT", "0"))

SCHEMA_STMTS = [
    "CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
    "CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, balance INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL)",
]

db: sqlite3.Connection | None = None
_lock = threading.RLock()


def ensure_schema_and_seed(c: sqlite3.Connection) -> None:
    with _lock:
        for stmt in SCHEMA_STMTS:
            c.execute(stmt)
        if SEED_COUNT > 0:
            count = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if count == 0:
                for i in range(1, SEED_COUNT + 1):
                    c.execute("INSERT OR IGNORE INTO users VALUES (?, ?)", (i, f"user{i}"))
                    c.execute("INSERT OR IGNORE INTO accounts VALUES (?, ?, ?)", (i, i, 1_000_000))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global db
    db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=5.0, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA busy_timeout=5000")
    ensure_schema_and_seed(db)
    try:
        yield
    finally:
        with _lock:
            db.close()
        db = None


app = FastAPI(title="SQLite3 FastAPI sample", lifespan=lifespan)


class UserIn(BaseModel):
    id: int
    name: str


class AccountIn(BaseModel):
    id: int
    user_id: int
    balance: int


class OrderIn(BaseModel):
    id: int
    user_id: int
    item: str
    qty: int


class TransferIn(BaseModel):
    from_id: int
    to_id: int
    amount: int


class BackupIn(BaseModel):
    path: Optional[str] = None


def c() -> sqlite3.Connection:
    if db is None:
        raise HTTPException(status_code=503, detail="database not ready")
    return db


def is_locked(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def q_one(sql: str, params: tuple[Any, ...] = ()):
    with _lock:
        cur = c().execute(sql, params)
        try:
            return cur.fetchone()
        finally:
            cur.close()


def q_all(sql: str, params: tuple[Any, ...] = ()):
    with _lock:
        cur = c().execute(sql, params)
        try:
            return cur.fetchall()
        finally:
            cur.close()


def write_retry(sql: str, params: tuple[Any, ...] = (), attempts: int = 64) -> int:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            with _lock:
                cur = c().execute(sql, params)
                try:
                    return int(cur.rowcount)
                finally:
                    cur.close()
        except sqlite3.OperationalError as exc:
            if not is_locked(exc):
                raise
            last = exc
        time.sleep(min(0.05, 0.002 * (attempt + 1)))
    raise HTTPException(status_code=503, detail=f"too many write conflicts: {last}")


def retry_tx(fn, attempts: int = 64):
    last: Exception | None = None
    for attempt in range(attempts):
        with _lock:
            try:
                c().execute("BEGIN IMMEDIATE")
                out = fn()
                c().execute("COMMIT")
                return out
            except Exception as exc:  # noqa: BLE001
                try:
                    if c().in_transaction:
                        c().execute("ROLLBACK")
                except Exception:
                    pass
                if not isinstance(exc, sqlite3.OperationalError) or not is_locked(exc):
                    raise
                last = exc
        time.sleep(min(0.05, 0.002 * (attempt + 1)))
    raise HTTPException(status_code=503, detail=f"too many write conflicts: {last}")


@app.exception_handler(sqlite3.IntegrityError)
async def integrity_handler(_req: Request, exc: sqlite3.IntegrityError):
    return JSONResponse(status_code=409, content={"error": str(exc)})


@app.exception_handler(sqlite3.ProgrammingError)
async def programming_handler(_req: Request, exc: sqlite3.ProgrammingError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(sqlite3.OperationalError)
async def operational_handler(_req: Request, exc: sqlite3.OperationalError):
    status = 503 if is_locked(exc) else 500
    return JSONResponse(status_code=status, content={"error": str(exc)})


@app.get("/health")
def health():
    return {"status": "ok", "pid": os.getpid()}


@app.post("/users")
def create_user(body: UserIn):
    write_retry("INSERT INTO users VALUES (?, ?)", (body.id, body.name))
    return {"id": body.id, "name": body.name}


@app.get("/users/{user_id}")
def get_user(user_id: int):
    row = q_one("SELECT id, name FROM users WHERE id = ?", (user_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="user not found")
    return {"id": row[0], "name": row[1]}


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    n = write_retry("DELETE FROM users WHERE id = ?", (user_id,))
    if n == 0:
        raise HTTPException(status_code=404, detail="user not found")
    return {"deleted": n}


@app.post("/accounts")
def create_account(body: AccountIn):
    write_retry("INSERT INTO accounts VALUES (?, ?, ?)", (body.id, body.user_id, body.balance))
    return {"id": body.id, "user_id": body.user_id, "balance": body.balance}


@app.get("/accounts/{account_id}")
def get_account(account_id: int):
    row = q_one("SELECT id, user_id, balance FROM accounts WHERE id = ?", (account_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="account not found")
    return {"id": row[0], "user_id": row[1], "balance": row[2]}


@app.post("/orders")
def create_order(body: OrderIn):
    write_retry("INSERT INTO orders VALUES (?, ?, ?, ?)", (body.id, body.user_id, body.item, body.qty))
    return {"id": body.id, "user_id": body.user_id, "item": body.item, "qty": body.qty}


@app.get("/orders/{order_id}")
def get_order(order_id: int):
    row = q_one("SELECT id, user_id, item, qty FROM orders WHERE id = ?", (order_id,))
    if row is None:
        raise HTTPException(status_code=404, detail="order not found")
    return {"id": row[0], "user_id": row[1], "item": row[2], "qty": row[3]}


@app.delete("/orders/{order_id}")
def delete_order(order_id: int):
    n = write_retry("DELETE FROM orders WHERE id = ?", (order_id,))
    if n == 0:
        raise HTTPException(status_code=404, detail="order not found")
    return {"deleted": n}


@app.post("/transfer")
def transfer(body: TransferIn):
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="amount must be positive")
    if body.from_id == body.to_id:
        raise HTTPException(status_code=400, detail="from_id and to_id must differ")

    def do_tx():
        src = c().execute("SELECT balance FROM accounts WHERE id = ?", (body.from_id,)).fetchone()
        dst = c().execute("SELECT balance FROM accounts WHERE id = ?", (body.to_id,)).fetchone()
        if src is None or dst is None:
            raise HTTPException(status_code=404, detail="account not found")
        if src[0] < body.amount:
            raise HTTPException(status_code=400, detail="insufficient balance")
        new_src = src[0] - body.amount
        new_dst = dst[0] + body.amount
        c().execute("UPDATE accounts SET balance = ? WHERE id = ?", (new_src, body.from_id))
        c().execute("UPDATE accounts SET balance = ? WHERE id = ?", (new_dst, body.to_id))
        return {"from_balance": new_src, "to_balance": new_dst}

    return retry_tx(do_tx)


@app.get("/admin/summary")
def summary():
    row = q_one("SELECT SUM(balance), COUNT(*) FROM accounts")
    total = row[0] if row and row[0] is not None else 0
    count = row[1] if row and row[1] is not None else 0
    users = q_one("SELECT COUNT(*) FROM users")[0]
    orders = q_one("SELECT COUNT(*) FROM orders")[0]
    return {"total_balance": total, "accounts": count, "users": users, "orders": orders}


@app.post("/admin/checkpoint")
def checkpoint():
    with _lock:
        row = c().execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    busy = row[0] if row else 0
    return {"done": busy == 0, "busy": busy}


@app.post("/admin/backup")
def backup(body: Optional[BackupIn] = None):
    dest = body.path if body and body.path else BACKUP_PATH
    with _lock:
        dest_conn = sqlite3.connect(dest)
        try:
            c().backup(dest_conn)
        finally:
            dest_conn.close()
        bconn = sqlite3.connect(dest)
        try:
            row = bconn.execute("SELECT SUM(balance), COUNT(*) FROM accounts").fetchone()
            bconn.execute("SELECT COUNT(*) FROM users").fetchone()
        finally:
            bconn.close()
    return {"path": dest, "total_balance": row[0] if row else 0, "accounts": row[1] if row else 0}
