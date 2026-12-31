"""Sqlite++ Python DB-API 2.0 driver over the stateful C ABI.

Requires the native library built with:
    blood build sqlpp --emit cdylib -o libsqlpp.so
Set SQLPP_LIBRARY=/path/to/libsqlpp.so (or place libsqlpp.so next to this package).
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import decimal as _decimal
import os
import random
import struct as _struct
import threading
import time
import uuid as _uuid
import weakref
from typing import Any, Iterable, Optional, Sequence

apilevel = "2.0"
threadsafety = 1  # connections are serialized internally; do not share cursors
paramstyle = "qmark"

# --- SQLPP_* constants from include/sqlpp.h ---------------------------------
SQLPP_OK = 0
SQLPP_ROW = 100
SQLPP_DONE = 101
SQLPP_SQL = -1
SQLPP_BUSY = -5
SQLPP_CONFLICT = -6
SQLPP_IO = -10
SQLPP_CORRUPT = -11
SQLPP_NOTFOUND = -12
SQLPP_STALE = -13
SQLPP_BADPAGE = -14
SQLPP_MISUSE = -21
SQLPP_RANGE = -25
SQLPP_QUOTA = -26
SQLPP_TOO_MANY_SNAPSHOTS = -27
SQLPP_UNSUPPORTED = -1001

SQLPP_INTEGER = 1
SQLPP_REAL = 2
SQLPP_TEXT = 3
SQLPP_BLOB = 4
SQLPP_NULL = 5
SQLPP_SYNC_FULL = 0
SQLPP_SYNC_NORMAL = 1
SQLPP_SYNC_OFF = 2
SQLPP_OPEN_EXCLUSIVE = 0
SQLPP_OPEN_SHARED = 1


class Warning(Exception):
    pass


class Error(Exception):
    def __init__(self, message: str = "", code: int = 0) -> None:
        super().__init__(message)
        self.code = code


class InterfaceError(Error):
    pass


class DatabaseError(Error):
    pass


class DataError(DatabaseError):
    pass


class OperationalError(DatabaseError):
    pass


class IntegrityError(DatabaseError):
    pass


class InternalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


class NotSupportedError(DatabaseError):
    pass


def _exception_for(code: int, message: str) -> Error:
    msg = message or f"sqlpp error {code}"
    low = msg.lower()
    if code == SQLPP_SQL:
        if any(k in low for k in ("unique", "not null", "duplicate", "constraint")):
            return IntegrityError(msg, code)
        if any(k in low for k in ("no such", "syntax", "unexpected", "expected ", "unknown", "trailing")):
            return ProgrammingError(msg, code)
        return DatabaseError(msg, code)
    if code in (SQLPP_BUSY, SQLPP_CONFLICT, SQLPP_IO, SQLPP_NOTFOUND, SQLPP_STALE, SQLPP_TOO_MANY_SNAPSHOTS):
        return OperationalError(msg, code)
    if code in (SQLPP_CORRUPT, SQLPP_BADPAGE):
        return DatabaseError(msg, code)
    if code in (SQLPP_MISUSE, SQLPP_RANGE):
        return InterfaceError(msg, code)
    if code == SQLPP_UNSUPPORTED:
        return NotSupportedError(msg, code)
    return DatabaseError(msg, code)


#: Error codes that mark a failure as safe to retry from scratch.
RETRYABLE_CODES = frozenset({SQLPP_CONFLICT, SQLPP_BUSY, SQLPP_STALE, SQLPP_TOO_MANY_SNAPSHOTS})


def is_retryable(exc: BaseException) -> bool:
    """True when a typed conflict/busy/stale error is worth retrying."""
    return getattr(exc, "code", 0) in RETRYABLE_CODES


_LIB: Optional[ctypes.CDLL] = None
_LIB_PATH: Optional[str] = None


def _find_library() -> str:
    env = os.environ.get("SQLPP_LIBRARY")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, name)
        for name in ("libsqlpp.so", "libsqlpp.dylib", "libsqlpp.dll", "sqlpp.dll")
    ]
    candidates.extend(
        [
            os.path.join(here, "sqlpp", "libsqlpp.so"),
            os.path.abspath(os.path.join(here, "..", "..", "libsqlpp.so")),
            "/tmp/libsqlpp.so",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    raise InterfaceError(
        "Sqlite++ native library not found (looked for libsqlpp.so / libsqlpp.dll); "
        "install a wheel or set SQLPP_LIBRARY"
    )


def _get_lib() -> ctypes.CDLL:
    global _LIB, _LIB_PATH
    if _LIB is not None:
        return _LIB
    path = _find_library()
    try:
        lib = ctypes.CDLL(path)
    except OSError as exc:
        raise InterfaceError(f"cannot load {path}: {exc}") from exc
    u8p = ctypes.POINTER(ctypes.c_uint8)
    c_u64p = ctypes.POINTER(ctypes.c_uint64)

    def sig(name: str, restype: Any, argtypes: Sequence[Any]) -> None:
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = list(argtypes)

    sig("sqlpp_abi_version", ctypes.c_uint32, [])
    sig("sqlpp_open", ctypes.c_int32, [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, c_u64p])
    sig("sqlpp_close", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_exec", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_size_t])
    sig("sqlpp_prepare", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_size_t, c_u64p])
    sig("sqlpp_stmt_close", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_bind_i64", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32, ctypes.c_int64])
    sig("sqlpp_bind_text", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t])
    sig("sqlpp_bind_null", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32])
    sig("sqlpp_bind_real", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32, ctypes.c_double])
    sig("sqlpp_bind_blob", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t])
    sig("sqlpp_bind_count", ctypes.c_uint32, [ctypes.c_uint64])
    sig("sqlpp_reset", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_clear_bindings", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_step", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_column_count", ctypes.c_uint32, [ctypes.c_uint64])
    sig("sqlpp_column_name", ctypes.c_int64, [ctypes.c_uint64, ctypes.c_uint32, u8p, ctypes.c_size_t])
    sig("sqlpp_column_type", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint32])
    sig("sqlpp_fetch_row_pack", ctypes.c_int64, [ctypes.c_uint64, u8p, ctypes.c_size_t])
    sig("sqlpp_column_i64", ctypes.c_int64, [ctypes.c_uint64, ctypes.c_uint32])
    sig("sqlpp_column_real", ctypes.c_double, [ctypes.c_uint64, ctypes.c_uint32])
    sig("sqlpp_column_blob", ctypes.c_int64, [ctypes.c_uint64, ctypes.c_uint32, u8p, ctypes.c_size_t])
    sig("sqlpp_column_text", ctypes.c_int64, [ctypes.c_uint64, ctypes.c_uint32, u8p, ctypes.c_size_t])
    sig("sqlpp_changes", ctypes.c_uint64, [ctypes.c_uint64])
    sig("sqlpp_last_insert_rowid", ctypes.c_int64, [ctypes.c_uint64])
    sig("sqlpp_errmsg", ctypes.c_int64, [ctypes.c_uint64, u8p, ctypes.c_size_t])
    sig("sqlpp_stmt_errmsg", ctypes.c_int64, [ctypes.c_uint64, u8p, ctypes.c_size_t])
    sig("sqlpp_begin", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_commit", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_rollback", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_in_transaction", ctypes.c_uint32, [ctypes.c_uint64])
    sig("sqlpp_schema_version", ctypes.c_uint64, [ctypes.c_uint64])
    sig("sqlpp_checkpoint", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_set_lane_quota", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint64])
    sig("sqlpp_set_tx_quota", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint64])
    sig("sqlpp_set_page_quota", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_uint64])
    sig("sqlpp_lane_bytes", ctypes.c_uint64, [ctypes.c_uint64])
    sig("sqlpp_set_sync_mode", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_int32])
    sig("sqlpp_sync_mode", ctypes.c_int32, [ctypes.c_uint64])
    sig("sqlpp_backup", ctypes.c_int32, [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_size_t])
    _LIB = lib
    _LIB_PATH = path
    return lib


def _decode_utf8(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InterfaceError("sqlpp returned invalid UTF-8") from exc


class Connection:
    def __init__(self, database: str, *, shared: bool = True, lane_quota: Optional[int] = None) -> None:
        self._lib = _get_lib()
        if not isinstance(database, str) or not database:
            raise InterfaceError("database path must be a non-empty string")
        self._lock = threading.RLock()
        conn = ctypes.c_uint64(0)
        flags = SQLPP_OPEN_SHARED if shared else SQLPP_OPEN_EXCLUSIVE
        path_b = database.encode("utf-8")
        rc = self._lib.sqlpp_open(path_b, len(path_b), flags, ctypes.byref(conn))
        if rc != SQLPP_OK:
            raise _exception_for(rc, f"cannot open database {database!r}")
        self._conn = int(conn.value)
        self._closed = False
        self._closing = False
        self._cursors: weakref.WeakSet[Cursor] = weakref.WeakSet()
        self._stmt_cache: dict[str, list[int]] = {}
        self._stmt_cache_count = 0
        self._stmt_cache_max = 64
        # Bind counts depend only on SQL text, so they are safe to cache per SQL.
        # Column descriptions are intentionally NOT cached across executes: DDL
        # from another connection/process (including same-count RENAME COLUMN)
        # cannot be observed locally, so descriptions are rebuilt per execute.
        self._bind_count_cache: dict[str, int] = {}
        # Schema-versioned metadata cache keyed by SQL text:
        # sql -> (schema_version, description, column_count).
        self._meta_cache: dict[str, tuple[int, Optional[tuple], int]] = {}
        # Reusable scratch buffer for text/blob/error reads (serialized by _lock).
        self._scratch_cap = 512
        self._scratch = (ctypes.c_uint8 * self._scratch_cap)()
        if lane_quota is not None:
            self.set_lane_quota(lane_quota)

    def _check_open(self) -> None:
        if self._closed:
            raise ProgrammingError("Cannot operate on a closed database")

    def _read_scratch(self, fn: Any, handle: int, col: Optional[int] = None) -> bytes:
        buf = self._scratch
        cap = self._scratch_cap
        while True:
            if col is None:
                n = fn(handle, buf, cap)
            else:
                n = fn(handle, col, buf, cap)
            if n >= 0:
                return bytes(buf[: int(n)])
            if n == -1:
                raise InterfaceError("buffer query failed")
            cap = max(int(-n - 2), cap * 2)
            buf = (ctypes.c_uint8 * cap)()
            self._scratch = buf
            self._scratch_cap = cap

    def _conn_error(self) -> str:
        return _decode_utf8(self._read_scratch(self._lib.sqlpp_errmsg, self._conn))

    def _raise_conn(self, rc: int) -> None:
        msg = ""
        try:
            msg = self._conn_error()
        except Exception:
            pass
        raise _exception_for(rc, msg or f"sqlpp error {rc}")

    def _stmt_error(self, stmt: int) -> str:
        try:
            return _decode_utf8(self._read_scratch(self._lib.sqlpp_stmt_errmsg, stmt))
        except Exception:
            return ""

    def _expected_bind_count(self, sql: str, stmt: int) -> int:
        cached = self._bind_count_cache.get(sql)
        if cached is not None:
            return cached
        count = int(self._lib.sqlpp_bind_count(stmt))
        self._bind_count_cache[sql] = count
        return count

    def _acquire_stmt(self, sql: str) -> int:
        """Return a prepared handle for sql, reusing a released cached handle."""
        self._check_open()
        pool = self._stmt_cache.get(sql)
        if pool:
            self._stmt_cache_count -= 1
            return pool.pop()
        sql_b = sql.encode("utf-8")
        stmt = ctypes.c_uint64(0)
        rc = self._lib.sqlpp_prepare(self._conn, sql_b, len(sql_b), ctypes.byref(stmt))
        if rc != SQLPP_OK:
            self._raise_conn(rc)
        return int(stmt.value)

    def _release_stmt(self, sql: str, stmt: int) -> None:
        if stmt == 0:
            return
        if self._closing or self._stmt_cache_count >= self._stmt_cache_max:
            rc = self._lib.sqlpp_stmt_close(stmt)
            if rc not in (SQLPP_OK, SQLPP_MISUSE):
                self._raise_conn(rc)
            return
        rc = self._lib.sqlpp_reset(stmt)
        if rc != SQLPP_OK:
            rc2 = self._lib.sqlpp_stmt_close(stmt)
            if rc2 not in (SQLPP_OK, SQLPP_MISUSE):
                self._raise_conn(rc2)
            return
        self._stmt_cache.setdefault(sql, []).append(stmt)
        self._stmt_cache_count += 1

    def cursor(self) -> "Cursor":
        with self._lock:
            self._check_open()
            cur = Cursor(self)
            self._cursors.add(cur)
            return cur

    def execute(self, sql: str, parameters: Optional[Sequence[Any]] = None) -> "Cursor":
        cur = Cursor(self)
        with self._lock:
            self._check_open()
            self._cursors.add(cur)
            cur._execute_locked(sql, parameters)
            return cur

    def executemany(self, sql: str, seq_of_parameters: Iterable[Sequence[Any]]) -> "Cursor":
        cur = self.cursor()
        return cur.executemany(sql, seq_of_parameters)

    def executescript(self, sql_script: str) -> "Cursor":
        with self._lock:
            self._check_open()
            cur = Cursor(self)
            cur._exec_script(sql_script)
            self._cursors.add(cur)
            return cur

    @property
    def in_transaction(self) -> bool:
        with self._lock:
            self._check_open()
            return bool(self._lib.sqlpp_in_transaction(self._conn))

    def begin(self) -> None:
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_begin(self._conn)
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def commit(self) -> None:
        with self._lock:
            self._check_open()
            if not bool(self._lib.sqlpp_in_transaction(self._conn)):
                return
            rc = self._lib.sqlpp_commit(self._conn)
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def rollback(self) -> None:
        with self._lock:
            self._check_open()
            if not bool(self._lib.sqlpp_in_transaction(self._conn)):
                return
            rc = self._lib.sqlpp_rollback(self._conn)
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def transact(self, work, *, max_attempts: int = 16,
                 base_delay: float = 0.00005, max_delay: float = 0.002):
        """Run ``work(self)`` in a transaction, retrying typed conflicts.

        ``work`` receives this connection and returns a value; it must not
        manage the transaction itself. On a retryable error
        (``SQLPP_CONFLICT``/``SQLPP_BUSY``/``SQLPP_STALE``) the transaction
        is rolled back and ``work`` is called again from scratch after
        exponential backoff plus jitter (50us doubling, capped at 2ms —
        the same policy as the engine auto-commit loop). Non-retryable
        errors propagate immediately.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                self.begin()
                result = work(self)
                self.commit()
                return result
            except Exception as exc:
                try:
                    self.rollback()
                except Exception:
                    pass
                if attempt >= max_attempts or not is_retryable(exc):
                    raise
                backoff = min(base_delay * (2 ** (attempt - 1)), max_delay)
                time.sleep(backoff * (1.0 + random.random() * 0.5))

    def checkpoint(self) -> bool:
        """Returns True when checkpoint completed, False when Busy."""
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_checkpoint(self._conn)
            if rc == SQLPP_OK:
                return True
            if rc == 1:
                return False
            self._raise_conn(rc)
            return False

    def set_lane_quota(self, bytes_: int) -> None:
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_set_lane_quota(self._conn, int(bytes_))
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def set_tx_quota_pages(self, pages: int) -> None:
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_set_tx_quota(self._conn, int(pages))
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def set_page_quota_pages(self, pages: int) -> None:
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_set_page_quota(self._conn, int(pages))
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    @property
    def lane_bytes(self) -> int:
        with self._lock:
            self._check_open()
            return int(self._lib.sqlpp_lane_bytes(self._conn))

    @property
    def sync_mode(self) -> int:
        with self._lock:
            self._check_open()
            return int(self._lib.sqlpp_sync_mode(self._conn))

    def set_sync_mode(self, mode: int) -> None:
        if mode not in (SQLPP_SYNC_FULL, SQLPP_SYNC_NORMAL, SQLPP_SYNC_OFF):
            raise InterfaceError("sync_mode must be SQLPP_SYNC_FULL, SQLPP_SYNC_NORMAL or SQLPP_SYNC_OFF")
        with self._lock:
            self._check_open()
            rc = self._lib.sqlpp_set_sync_mode(self._conn, mode)
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def backup(self, destination: str) -> None:
        with self._lock:
            self._check_open()
            b = destination.encode("utf-8")
            rc = self._lib.sqlpp_backup(self._conn, b, len(b))
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closing = True
            for cur in list(self._cursors):
                try:
                    cur.close()
                except Exception:
                    pass
            self._cursors.clear()
            for pool in self._stmt_cache.values():
                for stmt in pool:
                    try:
                        self._lib.sqlpp_stmt_close(stmt)
                    except Exception:
                        pass
            self._stmt_cache.clear()
            self._stmt_cache_count = 0
            rc = self._lib.sqlpp_close(self._conn)
            self._closed = True
            if rc != SQLPP_OK:
                self._raise_conn(rc)

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        raise NotSupportedError("user-defined functions are not supported")


class Cursor:
    __slots__ = (
        "connection", "_lib", "_stmt", "_stmt_sql", "_closed", "_description",
        "_rowcount", "_lastrowid", "_status", "arraysize", "_column_count",
        "_last_has_more", "__weakref__",
    )

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self._lib = connection._lib
        self._stmt = 0
        self._stmt_sql: Optional[str] = None
        self._closed = False
        self._description: Optional[tuple] = None
        self._rowcount = -1
        self._lastrowid: Optional[int] = None
        self._status = SQLPP_DONE
        self.arraysize = 1
        self._column_count = 0
        self._last_has_more = False

    # PEP 249 optional attribute aliases
    @property
    def description(self) -> Optional[tuple]:
        return self._description

    @property
    def rowcount(self) -> int:
        return self._rowcount

    @property
    def lastrowid(self) -> Optional[int]:
        if self._lastrowid is None:
            return int(self._lib.sqlpp_last_insert_rowid(self.connection._conn))
        return self._lastrowid

    def _check(self) -> None:
        if self._closed:
            raise ProgrammingError("Cannot operate on a closed cursor")
        self.connection._check_open()

    def _close_stmt(self) -> None:
        if self._stmt:
            handle = self._stmt
            sql = self._stmt_sql
            self._stmt = 0
            self._stmt_sql = None
            if sql is not None:
                with self.connection._lock:
                    self.connection._release_stmt(sql, handle)
            else:
                rc = self._lib.sqlpp_stmt_close(handle)
                if rc not in (SQLPP_OK, SQLPP_MISUSE):
                    self.connection._raise_conn(rc)

    def _current_column_name(self, col: int) -> str:
        return _decode_utf8(self.connection._read_scratch(self._lib.sqlpp_column_name, self._stmt, col))

    def _read_row(self) -> Optional[tuple]:
        ncol = self._column_count
        if ncol == 0:
            return None
        conn = self.connection
        data = conn._read_scratch(self._lib.sqlpp_fetch_row_pack, self._stmt)
        row: list[Any] = []
        pos = 0
        unpack = _struct.unpack_from
        for _ in range(ncol):
            tag = data[pos]
            pos += 1
            if tag == 0:
                row.append(None)
            elif tag == 1:
                row.append(unpack("<q", data, pos)[0])
                pos += 8
            elif tag == 2:
                ln = unpack("<I", data, pos)[0]
                pos += 4
                row.append(_decode_utf8(data[pos:pos + ln]))
                pos += ln
            elif tag == 3:
                row.append(unpack("<d", data, pos)[0])
                pos += 8
            elif tag == 4:
                ln = unpack("<I", data, pos)[0]
                pos += 4
                row.append(data[pos:pos + ln])
                pos += ln
            else:
                raise InterfaceError(f"invalid packed row tag {tag}")
        self._last_has_more = data[pos] == 1
        return tuple(row)

    def _bind_params(self, params: Sequence[Any], expected: int) -> None:
        if self._stmt == 0:
            raise ProgrammingError("statement is not prepared")
        vals = tuple(params)
        if len(vals) != expected:
            raise ProgrammingError(f"Incorrect number of bindings supplied. The current statement uses {expected}, and there are {len(vals)} supplied.")
        if expected == 0:
            return
        lib = self._lib
        stmt = self._stmt
        conn = self.connection
        for i, value in enumerate(vals, start=1):
            if value is None:
                rc = lib.sqlpp_bind_null(stmt, i)
            elif isinstance(value, bool):
                rc = lib.sqlpp_bind_i64(stmt, i, int(value))
            elif isinstance(value, int):
                if not (-(1 << 63) <= value < (1 << 63)):
                    raise OverflowError("Python int too large to convert to SQLite++ INTEGER")
                rc = lib.sqlpp_bind_i64(stmt, i, value)
            elif isinstance(value, str):
                b = value.encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            elif isinstance(value, float):
                rc = lib.sqlpp_bind_real(stmt, i, float(value))
            elif isinstance(value, (bytes, bytearray, memoryview)):
                data = bytes(value)
                buf = ctypes.create_string_buffer(data, len(data))
                rc = lib.sqlpp_bind_blob(stmt, i, ctypes.cast(buf, ctypes.c_void_p), len(data))
            elif isinstance(value, _uuid.UUID):
                b = str(value).encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            elif isinstance(value, _decimal.Decimal):
                if not value.is_finite():
                    raise InterfaceError("non-finite Decimal parameters are unsupported")
                b = format(value, "f").encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            elif isinstance(value, _dt.datetime):
                dt = value.astimezone(_dt.timezone.utc) if value.tzinfo is not None else value
                txt = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
                b = txt.encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            elif isinstance(value, _dt.date):
                b = value.isoformat().encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            elif isinstance(value, _dt.time):
                txt = value.strftime("%H:%M:%S.") + f"{value.microsecond // 1000:03d}"
                b = txt.encode("utf-8")
                rc = lib.sqlpp_bind_text(stmt, i, b, len(b))
            else:
                raise InterfaceError(f"unsupported parameter type: {type(value).__name__}")
            if rc != SQLPP_OK:
                conn._raise_conn(rc)

    def _refresh_metadata(self) -> None:
        """Reuse column metadata while the connection's schema is unchanged.

        The core bumps ``sqlpp_schema_version`` on local DDL and when a peer
        connection's DDL changes the rendered catalog schema, so cached names
        stay accurate across cross-connection RENAME COLUMN / add / drop
        column while avoiding per-execute column-name C calls on the hot path.
        """
        conn = self.connection
        lib = self._lib
        sql = self._stmt_sql
        cached = conn._meta_cache.get(sql) if sql is not None else None
        if cached is not None and cached[1] is None and cached[2] == 0:
            self._description = None
            self._column_count = 0
            return
        ver = int(lib.sqlpp_schema_version(conn._conn))
        if cached is not None and cached[0] == ver:
            desc = cached[1]
            ncol = cached[2]
        else:
            ncol = int(lib.sqlpp_column_count(self._stmt))
            if ncol > 0:
                desc = tuple(
                    (self._current_column_name(i), None, None, None, None, None, None)
                    for i in range(ncol)
                )
            else:
                desc = None
            if sql is not None:
                if len(conn._meta_cache) >= 256:
                    conn._meta_cache.clear()
                conn._meta_cache[sql] = (ver, desc, ncol)
        self._description = desc
        self._column_count = ncol

    def _exec_script(self, sql_script: str) -> None:
        self._close_stmt()
        self._description = None
        self._rowcount = -1
        b = sql_script.encode("utf-8")
        rc = self._lib.sqlpp_exec(self.connection._conn, b, len(b))
        if rc != SQLPP_OK:
            self.connection._raise_conn(rc)
        self._rowcount = int(self._lib.sqlpp_changes(self.connection._conn))
        self._lastrowid = int(self._lib.sqlpp_last_insert_rowid(self.connection._conn))

    def execute(self, sql: str, parameters: Optional[Sequence[Any]] = None) -> "Cursor":
        with self.connection._lock:
            return self._execute_locked(sql, parameters)

    def _execute_locked(self, sql: str, parameters: Optional[Sequence[Any]] = None) -> "Cursor":
        self._check()
        self._close_stmt()
        self._description = None
        self._rowcount = -1
        self._lastrowid = None
        self._column_count = 0
        if not isinstance(sql, str):
            raise ProgrammingError("SQL must be a string")
        conn = self.connection
        self._stmt = conn._acquire_stmt(sql)
        self._stmt_sql = sql
        expected = conn._expected_bind_count(sql, self._stmt)
        try:
            self._bind_params(parameters or (), expected)
            self._status = self._lib.sqlpp_step(self._stmt)
        except Exception:
            self._close_stmt()
            raise
        if self._status not in (SQLPP_ROW, SQLPP_DONE):
            msg = conn._stmt_error(self._stmt)
            self._close_stmt()
            raise _exception_for(self._status, msg or f"step failed: {self._status}")
        self._refresh_metadata()
        if self._description is None:
            self._rowcount = int(self._lib.sqlpp_changes(conn._conn))
        self._lastrowid = None
        return self

    def executemany(self, sql: str, seq_of_parameters: Iterable[Sequence[Any]]) -> "Cursor":
        with self.connection._lock:
            self._check()
            self._close_stmt()
            self._description = None
            self._rowcount = -1
            if not isinstance(sql, str):
                raise ProgrammingError("SQL must be a string")
            conn = self.connection
            self._stmt = conn._acquire_stmt(sql)
            self._stmt_sql = sql
            total = 0
            expected = conn._expected_bind_count(sql, self._stmt)
            try:
                for params in seq_of_parameters:
                    vals = tuple(params)
                    if len(vals) != expected:
                        raise ProgrammingError(f"Incorrect number of bindings supplied. The current statement uses {expected}, and there are {len(vals)} supplied.")
                    rc_reset = self._lib.sqlpp_reset(self._stmt)
                    if rc_reset != SQLPP_OK:
                        conn._raise_conn(rc_reset)
                    self._bind_params(vals, expected)
                    st = self._lib.sqlpp_step(self._stmt)
                    if st not in (SQLPP_ROW, SQLPP_DONE):
                        msg = conn._stmt_error(self._stmt)
                        raise _exception_for(st, msg or f"step failed: {st}")
                    total += int(self._lib.sqlpp_changes(conn._conn))
            except Exception:
                self._close_stmt()
                raise
            self._rowcount = total
            self._lastrowid = int(self._lib.sqlpp_last_insert_rowid(conn._conn))
            return self

    def _fetchone_locked(self) -> Optional[tuple]:
        if self._stmt == 0:
            raise ProgrammingError("no statement executed")
        if self._description is None:
            return None
        if self._status == SQLPP_DONE:
            return None
        if self._status != SQLPP_ROW:
            raise InterfaceError(f"unexpected cursor state {self._status}")
        row = self._read_row()
        self._status = SQLPP_ROW if self._last_has_more else SQLPP_DONE
        return row

    def fetchone(self) -> Optional[tuple]:
        with self.connection._lock:
            self._check()
            return self._fetchone_locked()

    def fetchmany(self, size: Optional[int] = None) -> list[tuple]:
        n = self.arraysize if size is None else int(size)
        rows: list[tuple] = []
        with self.connection._lock:
            self._check()
            for _ in range(n):
                row = self._fetchone_locked()
                if row is None:
                    break
                rows.append(row)
        return rows

    def fetchall(self) -> list[tuple]:
        conn = self.connection
        with conn._lock:
            self._check()
            if self._stmt == 0:
                raise ProgrammingError("no statement executed")
            if self._description is None or self._status == SQLPP_DONE:
                return []
            if self._status != SQLPP_ROW:
                raise InterfaceError(f"unexpected cursor state {self._status}")
            rows: list[tuple] = []
            while self._status == SQLPP_ROW:
                row = self._read_row()
                self._status = SQLPP_ROW if self._last_has_more else SQLPP_DONE
                rows.append(row)
            return rows

    def __iter__(self) -> "Cursor":
        return self

    def __next__(self) -> tuple:
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self) -> None:
        if self._closed:
            return
        with self.connection._lock:
            self._close_stmt()
            self._closed = True
            self._description = None
            try:
                self.connection._cursors.discard(self)
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self._close_stmt()
        except Exception:
            pass

    def setinputsizes(self, sizes: Any) -> None:
        pass

    def setoutputsize(self, size: Any, column: Optional[int] = None) -> None:
        pass


def connect(database: str, **kwargs: Any) -> Connection:
    return Connection(database, **kwargs)


def abi_version() -> int:
    return int(_get_lib().sqlpp_abi_version())
