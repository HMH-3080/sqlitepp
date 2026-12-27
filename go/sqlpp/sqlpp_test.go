package sqlpp

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func testDB(t *testing.T) (string, string) {
	t.Helper()
	dir := t.TempDir()
	return dir, filepath.Join(dir, "main.db")
}

func mustOpen(t *testing.T, path string, opts ...Option) *Conn {
	t.Helper()
	c, err := Open(path, opts...)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	return c
}

func TestCRUDAndQuery(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)"); err != nil {
		t.Fatal(err)
	}
	res, err := c.Run("INSERT INTO users VALUES (?, ?)", 1, "alice")
	if err != nil || res.Changes != 1 {
		t.Fatalf("insert: %+v %v", res, err)
	}
	if _, err := c.Run("INSERT INTO users VALUES (?, ?)", 2, nil); err != nil {
		t.Fatal(err)
	}
	rows, err := c.Query("SELECT id, name FROM users ORDER BY id")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	if len(rows.Columns) != 2 || rows.Columns[0] != "id" || rows.Columns[1] != "name" {
		t.Fatalf("columns: %v", rows.Columns)
	}
	type user struct {
		id   int64
		name any
	}
	var got []user
	for rows.Next() {
		var id int64
		var name any
		if err := rows.Scan(&id, &name); err != nil {
			t.Fatal(err)
		}
		got = append(got, user{id, name})
	}
	if len(got) != 2 || got[0].id != 1 || got[0].name != "alice" || got[1].id != 2 || got[1].name != nil {
		t.Fatalf("rows: %+v", got)
	}
	// Empty SELECT still exposes description columns.
	erows, err := c.Query("SELECT id, name FROM users WHERE id = ?", 99)
	if err != nil {
		t.Fatal(err)
	}
	if len(erows.Columns) != 2 || len(erows.Data) != 0 {
		t.Fatalf("empty rows: cols=%v data=%v", erows.Columns, erows.Data)
	}
}

func TestPreparedReuse(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)"); err != nil {
		t.Fatal(err)
	}
	ins, err := c.Prepare("INSERT INTO t VALUES (?, ?)")
	if err != nil {
		t.Fatal(err)
	}
	defer ins.Close()
	if ins.BindCount() != 2 {
		t.Fatalf("BindCount=%d", ins.BindCount())
	}
	for i := 1; i <= 3; i++ {
		res, err := ins.Exec(i, "v")
		if err != nil || res.Changes != 1 {
			t.Fatalf("exec %d: %+v %v", i, res, err)
		}
	}
	sel, err := c.Prepare("SELECT COUNT(*) FROM t")
	if err != nil {
		t.Fatal(err)
	}
	defer sel.Close()
	n, ok, err := c.QueryInt64("SELECT COUNT(*) FROM t")
	if err != nil || !ok || n != 3 {
		t.Fatalf("count=%d ok=%v err=%v", n, ok, err)
	}
}

func TestTransactionsAndRollback(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE t (v INTEGER PRIMARY KEY)"); err != nil {
		t.Fatal(err)
	}
	if err := c.Begin(); err != nil {
		t.Fatal(err)
	}
	if ok, _ := c.InTransaction(); !ok {
		t.Fatal("expected in transaction")
	}
	if _, err := c.Run("INSERT INTO t VALUES (?)", 1); err != nil {
		t.Fatal(err)
	}
	if err := c.Rollback(); err != nil {
		t.Fatal(err)
	}
	if n, _, _ := c.QueryInt64("SELECT COUNT(*) FROM t"); n != 0 {
		t.Fatalf("after rollback count=%d", n)
	}
	if err := c.Begin(); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Run("INSERT INTO t VALUES (?)", 2); err != nil {
		t.Fatal(err)
	}
	if err := c.Commit(); err != nil {
		t.Fatal(err)
	}
	if err := c.Commit(); err != nil { // no-op
		t.Fatal(err)
	}
	if n, _, _ := c.QueryInt64("SELECT COUNT(*) FROM t"); n != 1 {
		t.Fatalf("after commit count=%d", n)
	}
}

func TestErrorsAndTypes(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)"); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Run("INSERT INTO u VALUES (?, ?)", 1, "a@x"); err != nil {
		t.Fatal(err)
	}
	_, err := c.Run("INSERT INTO u VALUES (?, ?)", 1, "b@x")
	if err == nil || ErrorCode(err) != CodeSQL {
		t.Fatalf("expected SQL error, got %v code=%d", err, ErrorCode(err))
	}
	_, err = c.Run("INSERT INTO u VALUES (?, ?)", 2, "a@x")
	if err == nil {
		t.Fatal("expected unique error")
	}
	if _, err = c.Prepare("SELECT FROM nowhere"); err == nil {
		t.Fatal("expected prepare error")
	}
	var ee *Error
	_, err = c.Prepare("SELECT FROM nowhere")
	if !errors.As(err, &ee) || ee.Code != CodeSQL || ee.Message == "" {
		t.Fatalf("typed error: %v", err)
	}
	if _, err = c.Run("SELECT id FROM u WHERE id = ?", struct{}{}); ErrorCode(err) != CodeMisuse {
		t.Fatalf("unsupported type err=%v code=%d", err, ErrorCode(err))
	}
	s, err := c.Prepare("SELECT id FROM u WHERE id = ?")
	if err != nil {
		t.Fatal(err)
	}
	if err := s.BindAll(); ErrorCode(err) == 0 {
		t.Fatal("expected parameter count error")
	}
	_ = s.Close()
}

func TestRealAndBlob(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE rb (id INTEGER PRIMARY KEY, price REAL, data BLOB)"); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Run("INSERT INTO rb VALUES (?, ?, ?)", 1, 1.5, []byte{0, 255, 'h', 'i'}); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Run("INSERT INTO rb VALUES (?, ?, ?)", 2, 2, []byte{}); err != nil {
		t.Fatal(err)
	}
	rows, err := c.Query("SELECT id, price, data FROM rb ORDER BY id")
	if err != nil {
		t.Fatal(err)
	}
	var id int64
	var price float64
	var data []byte
	if !rows.Next() {
		t.Fatal("missing row 1")
	}
	if err := rows.Scan(&id, &price, &data); err != nil {
		t.Fatal(err)
	}
	if id != 1 || price != 1.5 || len(data) != 4 || data[0] != 0 || data[1] != 255 || data[2] != 'h' || data[3] != 'i' {
		t.Fatalf("row1=%d,%v,%v", id, price, data)
	}
	if !rows.Next() {
		t.Fatal("missing row 2")
	}
	if err := rows.Scan(&id, &price, &data); err != nil {
		t.Fatal(err)
	}
	if id != 2 || price != 2.0 || len(data) != 0 {
		t.Fatalf("row2=%d,%v,%v", id, price, data)
	}
	if rows.Next() {
		t.Fatal("unexpected extra row")
	}
	rows2, err := c.Query("SELECT id FROM rb WHERE price > ? ORDER BY id", 0.5)
	if err != nil {
		t.Fatal(err)
	}
	defer rows2.Close()
	var got []int64
	for rows2.Next() {
		var rid int64
		if err := rows2.Scan(&rid); err != nil {
			t.Fatal(err)
		}
		got = append(got, rid)
	}
	if len(got) != 2 || got[0] != 1 || got[1] != 2 {
		t.Fatalf("got=%v", got)
	}
}

func TestCheckpointBackupLaneQuota(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db, LaneQuota(64*1024))
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE s (id INTEGER PRIMARY KEY, v TEXT)"); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Exec("INSERT INTO s VALUES (1, 'a'), (2, 'b')"); err != nil {
		t.Fatal(err)
	}
	if b, err := c.LaneBytes(); err != nil || b == 0 {
		t.Fatalf("lane bytes=%d err=%v", b, err)
	}
	if ok, err := c.Checkpoint(); err != nil || !ok {
		t.Fatalf("checkpoint ok=%v err=%v", ok, err)
	}
	bak := filepath.Join(dir, "backup.db")
	if err := c.Backup(bak); err != nil {
		t.Fatal(err)
	}
	bc := mustOpen(t, bak)
	defer bc.Close()
	if n, ok, err := bc.QueryInt64("SELECT COUNT(*) FROM s"); err != nil || !ok || n != 2 {
		t.Fatalf("backup count=%d ok=%v err=%v", n, ok, err)
	}
}

func TestConcurrentConnectionsDisjointTables(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	setup := mustOpen(t, db)
	if _, err := setup.Exec("CREATE TABLE t1 (id INTEGER PRIMARY KEY, v TEXT); CREATE TABLE t2 (id INTEGER PRIMARY KEY, v TEXT);"); err != nil {
		t.Fatal(err)
	}
	setup.Close()
	var wg sync.WaitGroup
	errs := make(chan error, 2)
	for i, table := range []string{"t1", "t2"} {
		wg.Add(1)
		go func(idx int, tbl string) {
			defer wg.Done()
			c, err := Open(db)
			if err != nil {
				errs <- err
				return
			}
			defer c.Close()
			if err := c.Begin(); err != nil {
				errs <- err
				return
			}
			if _, err := c.Run("INSERT INTO "+tbl+" VALUES (?, ?)", idx, "v"); err != nil {
				errs <- err
				return
			}
			if err := c.Commit(); err != nil {
				errs <- err
				return
			}
		}(i+1, table)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("worker err: %v", err)
	}
	c := mustOpen(t, db)
	defer c.Close()
	if n, _, _ := c.QueryInt64("SELECT COUNT(*) FROM t1"); n != 1 {
		t.Fatalf("t1 count=%d", n)
	}
	if n, _, _ := c.QueryInt64("SELECT COUNT(*) FROM t2"); n != 1 {
		t.Fatalf("t2 count=%d", n)
	}
}

func TestExplainQueryPlanAndCompositeOrder(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE ep (id INTEGER PRIMARY KEY, a INTEGER NOT NULL, b INTEGER NOT NULL); INSERT INTO ep VALUES (1,1,30),(2,1,10),(3,2,20); CREATE INDEX ep_ab ON ep (a,b);"); err != nil {
		t.Fatal(err)
	}
	plan, err := c.Query("EXPLAIN QUERY PLAN SELECT id FROM ep WHERE a = ? ORDER BY b DESC LIMIT 2", 1)
	if err != nil {
		t.Fatal(err)
	}
	defer plan.Close()
	if len(plan.Columns) != 4 || plan.Columns[3] != "detail" || len(plan.Data) < 2 {
		t.Fatalf("plan columns/data: %v %v", plan.Columns, plan.Data)
	}
	d0, _ := plan.Data[0][3].(string)
	d1, _ := plan.Data[1][3].(string)
	if !strings.Contains(d0, "SEARCH ep USING INDEX ep_ab") || !strings.Contains(d1, "USE INDEX ep_ab FOR ORDER BY") {
		t.Fatalf("plan details: %q %q", d0, d1)
	}
	rows, err := c.Query("SELECT id FROM ep WHERE a = ? ORDER BY b DESC LIMIT 2", 1)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	if len(rows.Data) != 2 {
		t.Fatalf("rows=%v", rows.Data)
	}
	id0, _ := rows.Data[0][0].(int64)
	id1, _ := rows.Data[1][0].(int64)
	if id0 != 1 || id1 != 2 {
		t.Fatalf("ordered rows=%v", rows.Data)
	}
}

func TestTransactRetriesTypedConflictsOnly(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE tr (id INTEGER PRIMARY KEY, v INTEGER NOT NULL)"); err != nil {
		t.Fatal(err)
	}
	calls := 0
	err := c.Transact(func() error {
		calls++
		if calls < 3 {
			return &Error{Code: CodeConflict, Message: "synthetic conflict"}
		}
		_, err := c.Exec("INSERT INTO tr VALUES (1, 7)")
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	if calls != 3 {
		t.Fatalf("calls=%d, want 3", calls)
	}
	if !IsRetryable(&Error{Code: CodeBusy}) || IsRetryable(&Error{Code: CodeSQL}) {
		t.Fatal("IsRetryable classification wrong")
	}
	badCalls := 0
	err = c.Transact(func() error {
		badCalls++
		return &Error{Code: CodeSQL, Message: "syntax error"}
	})
	if err == nil || badCalls != 1 {
		t.Fatalf("non-retryable: err=%v calls=%d, want immediate propagation", err, badCalls)
	}
	n, ok, err := c.QueryInt64("SELECT COUNT(*) FROM tr")
	if err != nil || !ok {
		t.Fatalf("count query: ok=%v err=%v", ok, err)
	}
	if n != 1 {
		t.Fatalf("rows=%d, want 1", n)
	}
}

func TestLastInsertRowidAndRowidColumn(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE r (a TEXT, b INTEGER)"); err != nil {
		t.Fatal(err)
	}
	rid, err := c.LastInsertRowid()
	if err != nil || rid != 0 {
		t.Fatalf("initial last rowid=%d err=%v", rid, err)
	}
	if _, err := c.Exec("INSERT INTO r VALUES ('q', 7), ('r', 8)"); err != nil {
		t.Fatal(err)
	}
	rid, err = c.LastInsertRowid()
	if err != nil || rid != 2 {
		t.Fatalf("after insert last rowid=%d err=%v", rid, err)
	}
	rows, err := c.Query("SELECT rowid, last_insert_rowid() FROM r WHERE rowid = 2")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	if len(rows.Data) != 1 {
		t.Fatalf("rows=%v", rows.Data)
	}
	gotRowid, _ := rows.Data[0][0].(int64)
	gotLast, _ := rows.Data[0][1].(int64)
	if gotRowid != 2 || gotLast != 2 {
		t.Fatalf("row=%v", rows.Data[0])
	}
	if _, err := c.Exec("UPDATE r SET b = 9 WHERE rowid = 1"); err != nil {
		t.Fatal(err)
	}
	rid, err = c.LastInsertRowid()
	if err != nil || rid != 2 {
		t.Fatalf("after update last rowid=%d err=%v", rid, err)
	}
}

func TestStrictTypeAdapters(t *testing.T) {
	dir, db := testDB(t)
	defer os.RemoveAll(dir)
	c := mustOpen(t, db)
	defer c.Close()
	if _, err := c.Exec("CREATE TABLE ta (id INTEGER PRIMARY KEY, flag BOOLEAN, u UUID, d DATE, ts TIMESTAMP, j JSON, m DECIMAL(10,2))"); err != nil {
		t.Fatal(err)
	}
	instant := time.Date(2024, 1, 1, 12, 0, 0, 0, time.FixedZone("EET", 2*3600))
	if _, err := c.Run("INSERT INTO ta (flag, u, d, ts, j, m) VALUES (?,?,?,?,?,?)",
		true, "550E8400-E29B-41D4-A716-446655440000", instant, instant, `{"a":1}`, "0.30"); err != nil {
		t.Fatal(err)
	}
	rows, err := c.Query("SELECT flag, u, d, ts, j, m FROM ta")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	if len(rows.Data) != 1 {
		t.Fatalf("rows=%v", rows.Data)
	}
	if !rows.Next() {
		t.Fatal("no row")
	}
	var flag int64
	var u, d, ts, j, m string
	if err := rows.Scan(&flag, &u, &d, &ts, &j, &m); err != nil {
		t.Fatal(err)
	}
	if flag != 1 || u != "550e8400-e29b-41d4-a716-446655440000" || d != "2024-01-01" ||
		ts != "2024-01-01T10:00:00.000Z" || j != `{"a":1}` || m != "0.30" {
		t.Fatalf("got flag=%v u=%q d=%q ts=%q j=%q m=%q", flag, u, d, ts, j, m)
	}
	tsRows, err := c.Query("SELECT ts, d FROM ta")
	if err != nil {
		t.Fatal(err)
	}
	defer tsRows.Close()
	if !tsRows.Next() {
		t.Fatal("no ts row")
	}
	var gotTS, gotD time.Time
	if err := tsRows.Scan(&gotTS, &gotD); err != nil {
		t.Fatal(err)
	}
	if !gotTS.Equal(instant) || gotD.Format("2006-01-02") != "2024-01-01" {
		t.Fatalf("time scan: ts=%v d=%v", gotTS, gotD)
	}
	if _, err := c.Run("INSERT INTO ta (m) VALUES (?)", "1.234"); err == nil {
		t.Fatal("expected excess-scale decimal rejection")
	}
}
