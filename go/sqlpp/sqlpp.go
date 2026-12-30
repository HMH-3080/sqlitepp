// Package sqlpp is a Go wrapper over the Sqlite++ stateful C ABI.
package sqlpp

/*
#cgo CFLAGS: -I${SRCDIR}/../../include
#cgo LDFLAGS: -lsqlpp
#include <sqlpp.h>
#include <stdint.h>
#include <stdlib.h>

static int32_t sp_open(const char *p, size_t n, uint32_t flags, uint64_t *out) {
    return sqlpp_open((const uint8_t *)p, n, flags, out);
}
static int32_t sp_exec(uint64_t c, const char *s, size_t n) {
    return sqlpp_exec(c, (const uint8_t *)s, n);
}
static int32_t sp_prepare(uint64_t c, const char *s, size_t n, uint64_t *out) {
    return sqlpp_prepare(c, (const uint8_t *)s, n, out);
}
static int32_t sp_bind_text(uint64_t s, uint32_t i, const char *p, size_t n) {
    return sqlpp_bind_text(s, i, (const uint8_t *)p, n);
}
static int32_t sp_backup(uint64_t c, const char *p, size_t n) {
    return sqlpp_backup(c, (const uint8_t *)p, n);
}
static int64_t sp_col_name(uint64_t s, uint32_t col, char *out, size_t n) {
    return sqlpp_column_name(s, col, (uint8_t *)out, n);
}
static int64_t sp_col_text(uint64_t s, uint32_t col, char *out, size_t n) {
    return sqlpp_column_text(s, col, (uint8_t *)out, n);
}
static int32_t sp_bind_blob(uint64_t s, uint32_t i, const void *p, size_t n) {
    return sqlpp_bind_blob(s, i, (const uint8_t *)p, n);
}
static int64_t sp_col_blob(uint64_t s, uint32_t col, char *out, size_t n) {
    return sqlpp_column_blob(s, col, (uint8_t *)out, n);
}
static int64_t sp_errmsg(uint64_t c, char *out, size_t n) {
    return sqlpp_errmsg(c, (uint8_t *)out, n);
}
static int64_t sp_stmt_errmsg(uint64_t s, char *out, size_t n) {
    return sqlpp_stmt_errmsg(s, (uint8_t *)out, n);
}
*/
import "C"

import (
	"errors"
	"fmt"
	"math"
	"math/rand"
	"sync"
	"time"
	"unsafe"
)

const (
	CodeOK          int32 = 0
	CodeRow         int32 = 100
	CodeDone        int32 = 101
	CodeSQL         int32 = -1
	CodeBusy        int32 = -5
	CodeConflict    int32 = -6
	CodeIO          int32 = -10
	CodeCorrupt     int32 = -11
	CodeNotFound    int32 = -12
	CodeStale       int32 = -13
	CodeBadPage     int32 = -14
	CodeMisuse      int32 = -21
	CodeRange       int32 = -25
	CodeQuota       int32 = -26
	CodeTooManySnapshots int32 = -27
	CodeUnsupported int32 = -1001

	TypeInteger int32 = 1
	TypeReal    int32 = 2
	TypeText    int32 = 3
	TypeBlob    int32 = 4
	TypeNull    int32 = 5
)

// Error is a Sqlite++ error with the raw C ABI code.
type Error struct {
	Code    int32
	Message string
}

func (e *Error) Error() string {
	if e.Message == "" {
		return fmt.Sprintf("sqlpp error %d", e.Code)
	}
	return fmt.Sprintf("sqlpp: %s (code %d)", e.Message, e.Code)
}

// ErrorCode returns the SQLPP_* code carried by err, or 0 if unknown.
func ErrorCode(err error) int32 {
	var e *Error
	if errors.As(err, &e) {
		return e.Code
	}
	return 0
}

// IsRetryable reports whether err carries a typed conflict/busy/stale
// code that is safe to retry from scratch.
func IsRetryable(err error) bool {
	switch ErrorCode(err) {
	case CodeConflict, CodeBusy, CodeStale, CodeTooManySnapshots:
		return true
	}
	return false
}

func fail(code int32, msg string) error {
	return &Error{Code: code, Message: msg}
}

// Result summarizes a completed write statement.
type Result struct {
	Changes uint64
}

// Conn is a stateful database connection. Methods are serialized internally.
type Conn struct {
	mu       sync.Mutex
	handle   uint64
	closed   bool
	stmts    map[*Stmt]struct{}
	stmtLRU  map[string]*Stmt
	cacheMax int
}

type openConfig struct {
	shared    bool
	laneQuota *uint64
}

// Option configures Open.
type Option func(*openConfig)

// Shared selects the shared multi-writer open flags (default true).
func Shared(v bool) Option { return func(c *openConfig) { c.shared = v } }

// LaneQuota sets the per-engine lane quota in bytes (0 disables auto checkpoints).
func LaneQuota(bytes uint64) Option { return func(c *openConfig) { c.laneQuota = &bytes } }

// Open opens a database at path.
func Open(path string, opts ...Option) (*Conn, error) {
	cfg := openConfig{shared: true}
	for _, opt := range opts {
		opt(&cfg)
	}
	if path == "" {
		return nil, fail(CodeMisuse, "database path must be non-empty")
	}
	var flags C.uint32_t = C.SQLPP_OPEN_EXCLUSIVE
	if cfg.shared {
		flags = C.SQLPP_OPEN_SHARED
	}
	cp := C.CString(path)
	defer C.free(unsafe.Pointer(cp))
	var h C.uint64_t
	rc := int32(C.sp_open(cp, C.size_t(len(path)), flags, &h))
	if rc != CodeOK {
		return nil, fail(rc, "cannot open database "+path)
	}
	c := &Conn{handle: uint64(h), stmts: make(map[*Stmt]struct{}), stmtLRU: make(map[string]*Stmt), cacheMax: 64}
	if cfg.laneQuota != nil {
		if err := c.SetLaneQuota(*cfg.laneQuota); err != nil {
			_ = c.Close()
			return nil, err
		}
	}
	return c, nil
}

func (c *Conn) connErrLocked(rc int32, fallback string) error {
	msg := readCErr(func(buf *C.char, cap C.size_t) C.int64_t {
		return C.sp_errmsg(C.uint64_t(c.handle), buf, cap)
	})
	if msg == "" {
		msg = fallback
	}
	return fail(rc, msg)
}

func readCErr(fn func(buf *C.char, cap C.size_t) C.int64_t) string {
	cap := 64
	for {
		mem := C.malloc(C.size_t(cap))
		if mem == nil {
			return ""
		}
		n := fn((*C.char)(mem), C.size_t(cap))
		if n >= 0 {
			s := C.GoStringN((*C.char)(mem), C.int(n))
			C.free(mem)
			return s
		}
		C.free(mem)
		if n == -1 {
			return ""
		}
		cap = int(-n - 2)
	}
}

func readCBytes(fn func(buf *C.char, cap C.size_t) C.int64_t) ([]byte, bool) {
	cap := 64
	for {
		mem := C.malloc(C.size_t(cap))
		if mem == nil {
			return nil, false
		}
		n := fn((*C.char)(mem), C.size_t(cap))
		if n >= 0 {
			b := C.GoBytes(mem, C.int(n))
			C.free(mem)
			return b, true
		}
		C.free(mem)
		if n == -1 {
			return nil, false
		}
		cap = int(-n - 2)
	}
}

func (c *Conn) stmtErr(s *Stmt) string {
	msg := readCErr(func(buf *C.char, cap C.size_t) C.int64_t {
		return C.sp_stmt_errmsg(C.uint64_t(s.handle), buf, cap)
	})
	if msg == "" {
		msg = readCErr(func(buf *C.char, cap C.size_t) C.int64_t {
			return C.sp_errmsg(C.uint64_t(c.handle), buf, cap)
		})
	}
	return msg
}

func (c *Conn) checkOpenLocked() error {
	if c.closed {
		return fail(CodeMisuse, "connection is closed")
	}
	return nil
}

// Close finalizes outstanding statements and closes the connection.
func (c *Conn) Close() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return nil
	}
	for s := range c.stmts {
		if !s.closed {
			_ = int32(C.sqlpp_stmt_close(C.uint64_t(s.handle)))
			s.closed = true
		}
	}
	c.stmts = map[*Stmt]struct{}{}
	c.stmtLRU = map[string]*Stmt{}
	c.closed = true
	rc := int32(C.sqlpp_close(C.uint64_t(c.handle)))
	if rc != CodeOK {
		return c.connErrLocked(rc, "close failed")
	}
	return nil
}

// Exec runs a SQL script and returns total affected rows.
func (c *Conn) Exec(sql string) (Result, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return Result{}, err
	}
	cs := C.CString(sql)
	defer C.free(unsafe.Pointer(cs))
	rc := int32(C.sp_exec(C.uint64_t(c.handle), cs, C.size_t(len(sql))))
	if rc != CodeOK {
		return Result{}, c.connErrLocked(rc, "exec failed")
	}
	return Result{Changes: uint64(C.sqlpp_changes(C.uint64_t(c.handle)))}, nil
}

// Changes returns the connection's last changed-row count.
func (c *Conn) Changes() (uint64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return 0, err
	}
	return uint64(C.sqlpp_changes(C.uint64_t(c.handle))), nil
}

// LastInsertRowid returns the rowid of the most recent successful INSERT on
// this connection (0 before any insert, unchanged by UPDATE/DELETE/SELECT).
func (c *Conn) LastInsertRowid() (int64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return 0, err
	}
	return int64(C.sqlpp_last_insert_rowid(C.uint64_t(c.handle))), nil
}

// Begin starts an explicit SQL session transaction.
func (c *Conn) Begin() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	if rc := int32(C.sqlpp_begin(C.uint64_t(c.handle))); rc != CodeOK {
		return c.connErrLocked(rc, "begin failed")
	}
	return nil
}

// Commit commits the active transaction (no-op when none is active).
func (c *Conn) Commit() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	if C.sqlpp_in_transaction(C.uint64_t(c.handle)) == 0 {
		return nil
	}
	if rc := int32(C.sqlpp_commit(C.uint64_t(c.handle))); rc != CodeOK {
		return c.connErrLocked(rc, "commit failed")
	}
	return nil
}

// Rollback rolls back the active transaction (no-op when none is active).
func (c *Conn) Rollback() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	if C.sqlpp_in_transaction(C.uint64_t(c.handle)) == 0 {
		return nil
	}
	if rc := int32(C.sqlpp_rollback(C.uint64_t(c.handle))); rc != CodeOK {
		return c.connErrLocked(rc, "rollback failed")
	}
	return nil
}

// Transact runs work inside a session transaction, retrying the whole
// work function on typed conflict/busy/stale errors with exponential
// backoff (50us doubling, capped at 2ms) plus jitter — the same policy
// as the engine auto-commit loop. work must not manage the transaction
// itself; it is called again from scratch after each rollback.
// Non-retryable errors propagate immediately.
func (c *Conn) Transact(work func() error) error {
	delay := 50 * time.Microsecond
	for attempt := 1; ; attempt++ {
		err := func() error {
			if err := c.Begin(); err != nil {
				return err
			}
			if err := work(); err != nil {
				_ = c.Rollback()
				return err
			}
			return c.Commit()
		}()
		if err == nil {
			return nil
		}
		if attempt >= 16 || !IsRetryable(err) {
			return err
		}
		jitter := time.Duration(rand.Int63n(int64(delay/2) + 1))
		time.Sleep(delay + jitter)
		if delay < 2*time.Millisecond {
			delay *= 2
			if delay > 2*time.Millisecond {
				delay = 2 * time.Millisecond
			}
		}
	}
}

// InTransaction reports whether an explicit session transaction is active.
func (c *Conn) InTransaction() (bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return false, err
	}
	return C.sqlpp_in_transaction(C.uint64_t(c.handle)) != 0, nil
}

// Checkpoint runs a checkpoint; returns false when busy.
func (c *Conn) Checkpoint() (bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return false, err
	}
	rc := int32(C.sqlpp_checkpoint(C.uint64_t(c.handle)))
	if rc == CodeOK {
		return true, nil
	}
	if rc == 1 {
		return false, nil
	}
	return false, c.connErrLocked(rc, "checkpoint failed")
}

// SetTxQuotaPages configures the per-transaction dirty-page quota (0 disables).
func (c *Conn) SetTxQuotaPages(pages uint64) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	rc := int32(C.sqlpp_set_tx_quota(C.uint64_t(c.handle), C.uint64_t(pages)))
	if rc != CodeOK {
		return c.connErrLocked(rc, "set tx quota failed")
	}
	return nil
}

// SetPageQuotaPages configures the logical database page-count quota (0 disables).
func (c *Conn) SetPageQuotaPages(pages uint64) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	rc := int32(C.sqlpp_set_page_quota(C.uint64_t(c.handle), C.uint64_t(pages)))
	if rc != CodeOK {
		return c.connErrLocked(rc, "set page quota failed")
	}
	return nil
}

// SetLaneQuota configures the per-engine lane quota (0 disables auto checkpoints).
func (c *Conn) SetLaneQuota(bytes uint64) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	rc := int32(C.sqlpp_set_lane_quota(C.uint64_t(c.handle), C.uint64_t(bytes)))
	if rc != CodeOK {
		return c.connErrLocked(rc, "set lane quota failed")
	}
	return nil
}

// LaneBytes returns bytes staged in this connection's lane since last checkpoint.
func (c *Conn) LaneBytes() (uint64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return 0, err
	}
	return uint64(C.sqlpp_lane_bytes(C.uint64_t(c.handle))), nil
}

// Backup copies the main database and checksum sidecar to dest.
func (c *Conn) Backup(dest string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return err
	}
	cd := C.CString(dest)
	defer C.free(unsafe.Pointer(cd))
	rc := int32(C.sp_backup(C.uint64_t(c.handle), cd, C.size_t(len(dest))))
	if rc != CodeOK {
		return c.connErrLocked(rc, "backup failed")
	}
	return nil
}

// Stmt is a prepared statement bound to a Conn.
type Stmt struct {
	conn   *Conn
	handle uint64
	closed bool
}

// Prepare parses sql (with qmark placeholders) into a reusable statement.
func (c *Conn) Prepare(sql string) (*Stmt, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return nil, err
	}
	return c.prepareLocked(sql)
}

func (c *Conn) prepareLocked(sql string) (*Stmt, error) {
	cs := C.CString(sql)
	defer C.free(unsafe.Pointer(cs))
	var h C.uint64_t
	rc := int32(C.sp_prepare(C.uint64_t(c.handle), cs, C.size_t(len(sql)), &h))
	if rc != CodeOK {
		return nil, c.connErrLocked(rc, "prepare failed")
	}
	s := &Stmt{conn: c, handle: uint64(h)}
	c.stmts[s] = struct{}{}
	return s, nil
}

// cachedStmtLocked returns a reusable prepared statement for sql. Caller holds c.mu.
func (c *Conn) cachedStmtLocked(sql string) (*Stmt, error) {
	if s, ok := c.stmtLRU[sql]; ok {
		if s.closed {
			delete(c.stmtLRU, sql)
		} else {
			return s, nil
		}
	}
	if len(c.stmtLRU) >= c.cacheMax {
		for k, victim := range c.stmtLRU {
			delete(c.stmtLRU, k)
			if !victim.closed {
				_ = int32(C.sqlpp_stmt_close(C.uint64_t(victim.handle)))
				victim.closed = true
				delete(c.stmts, victim)
			}
			break
		}
	}
	s, err := c.prepareLocked(sql)
	if err != nil {
		return nil, err
	}
	c.stmtLRU[sql] = s
	return s, nil
}

func (s *Stmt) checkLocked() error {
	if s.closed {
		return fail(CodeMisuse, "statement is closed")
	}
	return s.conn.checkOpenLocked()
}

// Close finalizes the statement.
func (s *Stmt) Close() error {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	delete(s.conn.stmts, s)
	rc := int32(C.sqlpp_stmt_close(C.uint64_t(s.handle)))
	if rc != CodeOK && rc != CodeMisuse {
		return s.conn.connErrLocked(rc, "stmt close failed")
	}
	return nil
}

// BindCount returns the statement placeholder count.
func (s *Stmt) BindCount() int {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if s.closed {
		return 0
	}
	return int(uint32(C.sqlpp_bind_count(C.uint64_t(s.handle))))
}

// Bind binds one (1-based) parameter.
func (s *Stmt) Bind(idx int, value any) error {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if err := s.checkLocked(); err != nil {
		return err
	}
	if idx < 1 {
		return fail(CodeRange, "bind index is 1-based")
	}
	var rc int32
	switch v := value.(type) {
	case nil:
		rc = int32(C.sqlpp_bind_null(C.uint64_t(s.handle), C.uint32_t(idx)))
	case bool:
		n := int64(0)
		if v {
			n = 1
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(n)))
	case int:
		if int64(v) > math.MaxInt64 || int64(v) < math.MinInt64 {
			return fail(CodeRange, "int out of int64 range")
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case int32:
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case int64:
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case uint64:
		if v > math.MaxInt64 {
			return fail(CodeRange, "uint64 out of int64 range")
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case uint:
		if uint64(v) > math.MaxInt64 {
			return fail(CodeRange, "uint out of int64 range")
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case time.Time:
		txt := v.UTC().Format("2006-01-02T15:04:05.000Z")
		cs := C.CString(txt)
		rc = int32(C.sp_bind_text(C.uint64_t(s.handle), C.uint32_t(idx), cs, C.size_t(len(txt))))
		C.free(unsafe.Pointer(cs))
	case string:
		cs := C.CString(v)
		rc = int32(C.sp_bind_text(C.uint64_t(s.handle), C.uint32_t(idx), cs, C.size_t(len(v))))
		C.free(unsafe.Pointer(cs))
	case float32:
		rc = int32(C.sqlpp_bind_real(C.uint64_t(s.handle), C.uint32_t(idx), C.double(v)))
	case float64:
		rc = int32(C.sqlpp_bind_real(C.uint64_t(s.handle), C.uint32_t(idx), C.double(v)))
	case []byte:
		var ptr unsafe.Pointer
		if len(v) > 0 {
			ptr = C.CBytes(v)
			defer C.free(ptr)
		}
		rc = int32(C.sp_bind_blob(C.uint64_t(s.handle), C.uint32_t(idx), ptr, C.size_t(len(v))))
	default:
		return fail(CodeMisuse, fmt.Sprintf("unsupported parameter type %T", value))
	}
	if rc != CodeOK {
		return fail(rc, s.conn.stmtErr(s))
	}
	return nil
}

// BindAll binds positional qmark parameters (starting at slot 1).
func (s *Stmt) BindAll(args ...any) error {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if err := s.checkLocked(); err != nil {
		return err
	}
	expected := int(uint32(C.sqlpp_bind_count(C.uint64_t(s.handle))))
	if len(args) != expected {
		return fail(CodeSQL, fmt.Sprintf("expected %d parameters, got %d", expected, len(args)))
	}
	for i, v := range args {
		if err := s.bindLocked(i+1, v); err != nil {
			return err
		}
	}
	return nil
}

// bindLocked requires s.conn.mu held.
func (s *Stmt) bindLocked(idx int, value any) error {
	var rc int32
	switch v := value.(type) {
	case nil:
		rc = int32(C.sqlpp_bind_null(C.uint64_t(s.handle), C.uint32_t(idx)))
	case bool:
		n := int64(0)
		if v {
			n = 1
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(n)))
	case int:
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case int32:
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case int64:
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case uint64:
		if v > math.MaxInt64 {
			return fail(CodeRange, "uint64 out of int64 range")
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case uint:
		if uint64(v) > math.MaxInt64 {
			return fail(CodeRange, "uint out of int64 range")
		}
		rc = int32(C.sqlpp_bind_i64(C.uint64_t(s.handle), C.uint32_t(idx), C.int64_t(v)))
	case time.Time:
		txt := v.UTC().Format("2006-01-02T15:04:05.000Z")
		cs := C.CString(txt)
		rc = int32(C.sp_bind_text(C.uint64_t(s.handle), C.uint32_t(idx), cs, C.size_t(len(txt))))
		C.free(unsafe.Pointer(cs))
	case string:
		cs := C.CString(v)
		rc = int32(C.sp_bind_text(C.uint64_t(s.handle), C.uint32_t(idx), cs, C.size_t(len(v))))
		C.free(unsafe.Pointer(cs))
	case float32:
		rc = int32(C.sqlpp_bind_real(C.uint64_t(s.handle), C.uint32_t(idx), C.double(v)))
	case float64:
		rc = int32(C.sqlpp_bind_real(C.uint64_t(s.handle), C.uint32_t(idx), C.double(v)))
	case []byte:
		var ptr unsafe.Pointer
		if len(v) > 0 {
			ptr = C.CBytes(v)
			defer C.free(ptr)
		}
		rc = int32(C.sp_bind_blob(C.uint64_t(s.handle), C.uint32_t(idx), ptr, C.size_t(len(v))))
	default:
		return fail(CodeMisuse, fmt.Sprintf("unsupported parameter type %T", value))
	}
	if rc != CodeOK {
		return fail(rc, s.conn.stmtErr(s))
	}
	return nil
}

// Reset resets execution state while retaining bound values.
func (s *Stmt) Reset() error {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if err := s.checkLocked(); err != nil {
		return err
	}
	if rc := int32(C.sqlpp_reset(C.uint64_t(s.handle))); rc != CodeOK {
		return fail(rc, s.conn.stmtErr(s))
	}
	return nil
}

// ClearBindings resets all bound parameters to NULL.
func (s *Stmt) ClearBindings() error {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	if err := s.checkLocked(); err != nil {
		return err
	}
	if rc := int32(C.sqlpp_clear_bindings(C.uint64_t(s.handle))); rc != CodeOK {
		return fail(rc, s.conn.stmtErr(s))
	}
	return nil
}

func (s *Stmt) readRowLocked() ([]any, error) {
	ncol := int(uint32(C.sqlpp_column_count(C.uint64_t(s.handle))))
	if ncol == 0 {
		return nil, nil
	}
	row := make([]any, 0, ncol)
	for i := 0; i < ncol; i++ {
		t := int32(C.sqlpp_column_type(C.uint64_t(s.handle), C.uint32_t(i)))
		switch t {
		case TypeNull:
			row = append(row, nil)
		case TypeInteger:
			row = append(row, int64(C.sqlpp_column_i64(C.uint64_t(s.handle), C.uint32_t(i))))
		case TypeText:
			text := readCErr(func(buf *C.char, cap C.size_t) C.int64_t {
				return C.sp_col_text(C.uint64_t(s.handle), C.uint32_t(i), buf, cap)
			})
			row = append(row, text)
		case TypeReal:
			row = append(row, float64(C.sqlpp_column_real(C.uint64_t(s.handle), C.uint32_t(i))))
		case TypeBlob:
			b, ok := readCBytes(func(buf *C.char, cap C.size_t) C.int64_t {
				return C.sp_col_blob(C.uint64_t(s.handle), C.uint32_t(i), buf, cap)
			})
			if !ok {
				return nil, fail(CodeMisuse, "blob access failed")
			}
			row = append(row, b)
		default:
			return nil, fail(t, s.conn.stmtErr(s))
		}
	}
	return row, nil
}

func (s *Stmt) readColumnsLocked() ([]string, error) {
	ncol := int(uint32(C.sqlpp_column_count(C.uint64_t(s.handle))))
	cols := make([]string, 0, ncol)
	for i := 0; i < ncol; i++ {
		name := readCErr(func(buf *C.char, cap C.size_t) C.int64_t {
			return C.sp_col_name(C.uint64_t(s.handle), C.uint32_t(i), buf, cap)
		})
		cols = append(cols, name)
	}
	return cols, nil
}

// Exec binds args, runs the statement, and returns affected rows.
func (s *Stmt) Exec(args ...any) (Result, error) {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	return s.execLocked(args...)
}

func (s *Stmt) execLocked(args ...any) (Result, error) {
	if err := s.checkLocked(); err != nil {
		return Result{}, err
	}
	if err := s.resetLocked(); err != nil {
		return Result{}, err
	}
	if err := s.bindAllLocked(args...); err != nil {
		return Result{}, err
	}
	for {
		rc := int32(C.sqlpp_step(C.uint64_t(s.handle)))
		if rc == CodeRow {
			continue // discard rows
		}
		if rc == CodeDone {
			return Result{Changes: uint64(C.sqlpp_changes(C.uint64_t(s.conn.handle)))}, nil
		}
		return Result{}, fail(rc, s.conn.stmtErr(s))
	}
}

func (s *Stmt) resetLocked() error {
	if rc := int32(C.sqlpp_reset(C.uint64_t(s.handle))); rc != CodeOK {
		return fail(rc, s.conn.stmtErr(s))
	}
	return nil
}

func (s *Stmt) bindAllLocked(args ...any) error {
	expected := int(uint32(C.sqlpp_bind_count(C.uint64_t(s.handle))))
	if len(args) != expected {
		return fail(CodeSQL, fmt.Sprintf("expected %d parameters, got %d", expected, len(args)))
	}
	for i, v := range args {
		if err := s.bindLocked(i+1, v); err != nil {
			return err
		}
	}
	return nil
}

// Rows is a fully materialized result set returned by Query.
type Rows struct {
	Columns []string
	Data    [][]any
	pos     int
	closed  bool
}

// Next advances to the next row.
func (r *Rows) Next() bool {
	if r.closed {
		return false
	}
	if r.pos >= len(r.Data) {
		return false
	}
	r.pos++
	return true
}

// Row returns the current row slice (or nil before Next).
func (r *Rows) Row() []any {
	if r.pos == 0 || r.pos > len(r.Data) {
		return nil
	}
	return r.Data[r.pos-1]
}

func parseSQLTime(s string) (time.Time, error) {
	layouts := []string{
		"2006-01-02T15:04:05.000Z",
		time.RFC3339Nano,
		"2006-01-02 15:04:05",
		"2006-01-02",
	}
	var lastErr error
	for _, layout := range layouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t, nil
		} else {
			lastErr = err
		}
	}
	return time.Time{}, lastErr
}

// Scan copies the current row into destination pointers.
func (r *Rows) Scan(dest ...any) error {
	row := r.Row()
	if row == nil {
		return fail(CodeMisuse, "Scan called without an active row (call Next first)")
	}
	if len(dest) != len(row) {
		return fail(CodeMisuse, fmt.Sprintf("Scan expected %d destinations, got %d", len(row), len(dest)))
	}
	for i, d := range dest {
		v := row[i]
		switch p := d.(type) {
		case *any:
			*p = v
		case *int64:
			if v == nil {
				*p = 0
			} else if n, ok := v.(int64); ok {
				*p = n
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not INTEGER", i))
			}
		case *int:
			if v == nil {
				*p = 0
			} else if n, ok := v.(int64); ok {
				*p = int(n)
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not INTEGER", i))
			}
		case *string:
			if v == nil {
				*p = ""
			} else if s, ok := v.(string); ok {
				*p = s
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not TEXT", i))
			}
		case *float64:
			if v == nil {
				*p = 0
			} else if n, ok := v.(int64); ok {
				*p = float64(n)
			} else if f, ok := v.(float64); ok {
				*p = f
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not REAL", i))
			}
		case *[]byte:
			if v == nil {
				*p = nil
			} else if b, ok := v.([]byte); ok {
				*p = b
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not BLOB", i))
			}
		case *bool:
			if v == nil {
				*p = false
			} else if n, ok := v.(int64); ok {
				*p = n != 0
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not INTEGER", i))
			}
		case *time.Time:
			if v == nil {
				*p = time.Time{}
			} else if str, ok := v.(string); ok {
				parsed, err := parseSQLTime(str)
				if err != nil {
					return fail(CodeMisuse, fmt.Sprintf("column %d is not a valid TIMESTAMP: %v", i, err))
				}
				*p = parsed
			} else {
				return fail(CodeMisuse, fmt.Sprintf("column %d is not TEXT TIMESTAMP", i))
			}
		default:
			return fail(CodeMisuse, fmt.Sprintf("unsupported Scan destination %T", d))
		}
	}
	return nil
}

// Close releases the result set (materialized; safe no-op).
func (r *Rows) Close() error {
	r.closed = true
	return nil
}

// Err returns any stored error (always nil for materialized rows).
func (r *Rows) Err() error { return nil }

// Query binds args, executes, and returns all rows materialized.
func (s *Stmt) Query(args ...any) (*Rows, error) {
	s.conn.mu.Lock()
	defer s.conn.mu.Unlock()
	return s.queryLocked(args...)
}

func (s *Stmt) queryLocked(args ...any) (*Rows, error) {
	if err := s.checkLocked(); err != nil {
		return nil, err
	}
	if err := s.resetLocked(); err != nil {
		return nil, err
	}
	if err := s.bindAllLocked(args...); err != nil {
		return nil, err
	}
	cols := []string{}
	rows := [][]any{}
	gotDesc := false
	for {
		rc := int32(C.sqlpp_step(C.uint64_t(s.handle)))
		if rc == CodeDone {
			if !gotDesc {
				var err error
				cols, err = s.readColumnsLocked()
				if err != nil {
					return nil, err
				}
			}
			break
		}
		if rc != CodeRow {
			return nil, fail(rc, s.conn.stmtErr(s))
		}
		if !gotDesc {
			var err error
			cols, err = s.readColumnsLocked()
			if err != nil {
				return nil, err
			}
			gotDesc = true
		}
		row, err := s.readRowLocked()
		if err != nil {
			return nil, err
		}
		rows = append(rows, row)
	}
	return &Rows{Columns: cols, Data: rows}, nil
}

// Run executes sql with cached prepared-statement reuse.
func (c *Conn) Run(sql string, args ...any) (Result, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return Result{}, err
	}
	s, err := c.cachedStmtLocked(sql)
	if err != nil {
		return Result{}, err
	}
	res, err := s.execLocked(args...)
	if err != nil {
		// A failed statement stays reusable after reset, but drop cache entries
		// that failed to reset/close cleanly.
		return Result{}, err
	}
	return res, nil
}

// Query executes sql with cached prepared-statement reuse and materializes rows.
func (c *Conn) Query(sql string, args ...any) (*Rows, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.checkOpenLocked(); err != nil {
		return nil, err
	}
	s, err := c.cachedStmtLocked(sql)
	if err != nil {
		return nil, err
	}
	rows, err := s.queryLocked(args...)
	if err != nil {
		return nil, err
	}
	return rows, nil
}

// QueryInt64 is a tiny helper returning the first column of the first row.
func (c *Conn) QueryInt64(sql string, args ...any) (int64, bool, error) {
	rows, err := c.Query(sql, args...)
	if err != nil {
		return 0, false, err
	}
	defer rows.Close()
	if !rows.Next() {
		return 0, false, nil
	}
	row := rows.Row()
	if len(row) == 0 || row[0] == nil {
		return 0, false, nil
	}
	n, ok := row[0].(int64)
	if !ok {
		return 0, false, fail(CodeMisuse, "first column is not INTEGER")
	}
	return n, true, nil
}
