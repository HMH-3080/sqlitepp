"""Sample FastAPI app backed by Sqlite++ (shared multi-writer mode).

Environment:
  SQLPP_DB_PATH     database path (default /tmp/sqlpp_web_fastapi.db)
  SQLPP_BACKUP_PATH backup destination (default <db>.backup)
  SQLPP_SEED_COUNT  seed this many users/accounts with balance 1_000_000
  SQLPP_LANE_QUOTA  optional per-engine lane quota bytes
"""
from __future__ import annotations

import os
import queue
import time
from contextlib import asynccontextmanager
from typing import Any, Optional

import sqlpp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

DB_PATH = os.environ.get("SQLPP_DB_PATH", "/tmp/sqlpp_web_fastapi.db")
BACKUP_PATH = os.environ.get("SQLPP_BACKUP_PATH", DB_PATH + ".backup")
SEED_COUNT = int(os.environ.get("SQLPP_SEED_COUNT", "0"))
LANE_QUOTA = int(os.environ.get("SQLPP_LANE_QUOTA", "0")) or None

SCHEMA_STMTS = [
    "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
    "CREATE TABLE accounts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, balance INTEGER NOT NULL)",
    "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL)",
]

_pool: "queue.Queue[sqlpp.Connection]" = queue.Queue()
_pool_conns: list[sqlpp.Connection] = []
POOL_SIZE = max(1, int(os.environ.get("SQLPP_CONN_POOL", "2")))

def _borrow() -> sqlpp.Connection:
    if not _pool_conns:
        raise HTTPException(status_code=503, detail="database not ready")
    return _pool.get()

def _release(c: sqlpp.Connection) -> None:
    _pool.put(c)


def ensure_schema_and_seed(c: sqlpp.Connection) -> None:
    for stmt in SCHEMA_STMTS:
        try:
            c.execute(stmt)
        except sqlpp.Error:
            # Another uvicorn worker may be creating the schema concurrently.
            pass
    for attempt in range(100):
        try:
            c.execute("SELECT id FROM users LIMIT 1").fetchone()
            c.execute("SELECT id FROM accounts LIMIT 1").fetchone()
            c.execute("SELECT id FROM orders LIMIT 1").fetchone()
            break
        except sqlpp.Error:
            if attempt == 99:
                raise
            time.sleep(0.02)
    if SEED_COUNT > 0:
        count = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count == 0:
            for i in range(1, SEED_COUNT + 1):
                try:
                    c.execute("INSERT INTO users VALUES (?, ?)", (i, f"user{i}"))
                except sqlpp.Error:
                    pass
                try:
                    c.execute("INSERT INTO accounts VALUES (?, ?, ?)", (i, i, 1_000_000))
                except sqlpp.Error:
                    pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    first = sqlpp.connect(DB_PATH, shared=True, lane_quota=LANE_QUOTA)
    ensure_schema_and_seed(first)
    _pool_conns.append(first)
    for _ in range(POOL_SIZE - 1):
        _pool_conns.append(sqlpp.connect(DB_PATH, shared=True, lane_quota=LANE_QUOTA))
    for c in _pool_conns:
        _pool.put(c)
    try:
        yield
    finally:
        for c in _pool_conns:
            try:
                c.close()
            except Exception:
                pass
        _pool_conns.clear()


app = FastAPI(title="Sqlite++ FastAPI sample", lifespan=lifespan)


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


def q_one(sql: str, params: tuple[Any, ...] = ()) -> Optional[tuple[Any, ...]]:
    c = _borrow()
    try:
        cur = c.execute(sql, params)
        try:
            return cur.fetchone()
        finally:
            cur.close()
    finally:
        _release(c)


def q_all(sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    c = _borrow()
    try:
        cur = c.execute(sql, params)
        try:
            return cur.fetchall()
        finally:
            cur.close()
    finally:
        _release(c)


def run_sql(sql: str, params: tuple[Any, ...] = ()) -> int:
    c = _borrow()
    try:
        cur = c.execute(sql, params)
        try:
            return int(cur.rowcount)
        finally:
            cur.close()
    finally:
        _release(c)


def is_retryable(exc: Exception) -> bool:
    return isinstance(exc, sqlpp.Error) and getattr(exc, "code", 0) in (-5, -6)


def write_retry(sql: str, params: tuple[Any, ...] = (), attempts: int = 64) -> int:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return run_sql(sql, params)
        except sqlpp.Error as exc:
            if not is_retryable(exc):
                raise
            last = exc
        time.sleep(min(0.02, 0.001 * (attempt + 1)))
    raise HTTPException(status_code=503, detail=f"too many write conflicts: {last}")


def retry_tx(fn, attempts: int = 64):
    last: Exception | None = None
    c = _borrow()
    try:
        for attempt in range(attempts):
            c.begin()
            try:
                out = fn(c)
                c.commit()
                return out
            except Exception as exc:  # noqa: BLE001
                try:
                    c.rollback()
                except Exception:
                    pass
                if not is_retryable(exc):
                    raise
                last = exc
            time.sleep(min(0.02, 0.001 * (attempt + 1)))
        raise HTTPException(status_code=503, detail=f"too many write conflicts: {last}")
    finally:
        _release(c)


@app.exception_handler(sqlpp.Error)
async def sqlpp_error_handler(_request: Request, exc: sqlpp.Error):
    code = getattr(exc, "code", 0)
    if isinstance(exc, sqlpp.IntegrityError):
        status = 409
    elif isinstance(exc, sqlpp.OperationalError):
        status = 503
    elif isinstance(exc, sqlpp.ProgrammingError):
        status = 400
    else:
        status = 500
    return JSONResponse(status_code=status, content={"error": str(exc), "code": code})


@app.get("/health")
def health():
    return {"status": "ok", "pid": os.getpid(), "abi": sqlpp.abi_version()}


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

    def do_tx(c: sqlpp.Connection):
        src = c.execute("SELECT balance FROM accounts WHERE id = ?", (body.from_id,)).fetchone()
        dst = c.execute("SELECT balance FROM accounts WHERE id = ?", (body.to_id,)).fetchone()
        if src is None or dst is None:
            raise HTTPException(status_code=404, detail="account not found")
        if src[0] < body.amount:
            raise HTTPException(status_code=400, detail="insufficient balance")
        new_src = src[0] - body.amount
        new_dst = dst[0] + body.amount
        c.execute("UPDATE accounts SET balance = ? WHERE id = ?", (new_src, body.from_id))
        c.execute("UPDATE accounts SET balance = ? WHERE id = ?", (new_dst, body.to_id))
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
    c = _borrow()
    try:
        done = c.checkpoint()
    finally:
        _release(c)
    return {"done": done}


@app.post("/admin/backup")
def backup(body: Optional[BackupIn] = None):
    dest = body.path if body and body.path else BACKUP_PATH
    c = _borrow()
    try:
        try:
            c.backup(dest)
        except sqlpp.Error as exc:
            if "active transactions" in str(exc).lower() or getattr(exc, "code", 0) in (-5, -6):
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            raise
        bconn = sqlpp.connect(dest, shared=True)
        try:
            row = bconn.execute("SELECT SUM(balance), COUNT(*) FROM accounts").fetchone()
            bconn.execute("SELECT COUNT(*) FROM users").fetchone()
            bconn.execute("SELECT COUNT(*) FROM orders").fetchone()
        finally:
            bconn.close()
    finally:
        _release(c)
    return {"path": dest, "total_balance": row[0] if row else 0, "accounts": row[1] if row else 0}
