// Go high-concurrency workload: 16 DB writer connections + 3000 virtual client
// goroutines, mixed reads and explicit order transactions, Sqlite++ vs SQLite3.
package main

import (
	"database/sql"
	"errors"
	"flag"
	"fmt"
	"math/rand"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	sqlite3 "github.com/mattn/go-sqlite3"
	"sqlpp"
)

const (
	seedAccounts = 5000
	seedProducts = 1000
	seedOrders   = 5000
)

var schema = []string{
	"CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, balance INTEGER NOT NULL CHECK (balance >= 0))",
	"CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, price INTEGER NOT NULL CHECK (price > 0), stock INTEGER NOT NULL CHECK (stock >= 0))",
	"CREATE TABLE orders (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, product_id INTEGER NOT NULL, qty INTEGER NOT NULL CHECK (qty > 0), total INTEGER NOT NULL CHECK (total > 0), created_at INTEGER NOT NULL)",
	"CREATE INDEX idx_orders_account ON orders (account_id, id)",
	"CREATE INDEX idx_orders_product ON orders (product_id)",
}

type seedData struct {
	prices []int64
}

func makeSeed(seed int64) seedData {
	rng := rand.New(rand.NewSource(seed))
	prices := make([]int64, seedProducts+1)
	for i := 1; i <= seedProducts; i++ {
		prices[i] = int64(100 + rng.Intn(1901))
	}
	return seedData{prices: prices}
}

func setupSqlpp(path string, seed seedData) (*sqlpp.Conn, error) {
	c, err := sqlpp.Open(path, sqlpp.LaneQuota(8*1024*1024))
	if err != nil {
		return nil, err
	}
	for _, stmt := range schema {
		if _, err := c.Exec(stmt); err != nil {
			c.Close()
			return nil, err
		}
	}
	if err := c.Begin(); err != nil {
		c.Close()
		return nil, err
	}
	for i := 1; i <= seedAccounts; i++ {
		if _, err := c.Run("INSERT INTO accounts VALUES (?, ?, ?)", int64(i), fmt.Sprintf("acct-%04d", i), int64(100000000)); err != nil {
			c.Rollback()
			c.Close()
			return nil, err
		}
	}
	for i := 1; i <= seedProducts; i++ {
		if _, err := c.Run("INSERT INTO products VALUES (?, ?, ?, ?, ?)", int64(i), fmt.Sprintf("SKU-%04d", i), fmt.Sprintf("Product %d", i), seed.prices[i], int64(1000000)); err != nil {
			c.Rollback()
			c.Close()
			return nil, err
		}
	}
	rng := rand.New(rand.NewSource(seed.prices[0] + 17))
	for oid := 1; oid <= seedOrders; oid++ {
		aid := int64(1 + rng.Intn(seedAccounts))
		pid := int64(1 + rng.Intn(seedProducts))
		qty := int64(1 + rng.Intn(3))
		if _, err := c.Run("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", int64(oid), aid, pid, qty, seed.prices[pid]*qty, int64(oid)); err != nil {
			c.Rollback()
			c.Close()
			return nil, err
		}
	}
	if err := c.Commit(); err != nil {
		c.Close()
		return nil, err
	}
	return c, nil
}

func sqliteDSN(path string) string {
	return "file:" + path + "?_journal_mode=WAL&_synchronous=FULL&_busy_timeout=5000&_txlock=immediate"
}

func setupSqlite(path string, seed seedData) (*sql.DB, error) {
	db, err := sql.Open("sqlite3", sqliteDSN(path))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(16)
	db.SetMaxIdleConns(16)
	for _, stmt := range schema {
		if _, err := db.Exec(stmt); err != nil {
			db.Close()
			return nil, err
		}
	}
	tx, err := db.Begin()
	if err != nil {
		db.Close()
		return nil, err
	}
	for i := 1; i <= seedAccounts; i++ {
		if _, err := tx.Exec("INSERT INTO accounts VALUES (?, ?, ?)", int64(i), fmt.Sprintf("acct-%04d", i), int64(100000000)); err != nil {
			tx.Rollback()
			db.Close()
			return nil, err
		}
	}
	for i := 1; i <= seedProducts; i++ {
		if _, err := tx.Exec("INSERT INTO products VALUES (?, ?, ?, ?, ?)", int64(i), fmt.Sprintf("SKU-%04d", i), fmt.Sprintf("Product %d", i), seed.prices[i], int64(1000000)); err != nil {
			tx.Rollback()
			db.Close()
			return nil, err
		}
	}
	rng := rand.New(rand.NewSource(seed.prices[0] + 17))
	for oid := 1; oid <= seedOrders; oid++ {
		aid := int64(1 + rng.Intn(seedAccounts))
		pid := int64(1 + rng.Intn(seedProducts))
		qty := int64(1 + rng.Intn(3))
		if _, err := tx.Exec("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", int64(oid), aid, pid, qty, seed.prices[pid]*qty, int64(oid)); err != nil {
			tx.Rollback()
			db.Close()
			return nil, err
		}
	}
	if err := tx.Commit(); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}

func baselineSqlpp(c *sqlpp.Conn) (bal, stock int64, err error) {
	bal, _, err = c.QueryInt64("SELECT COALESCE(SUM(balance), 0) FROM accounts")
	if err != nil {
		return 0, 0, err
	}
	stock, _, err = c.QueryInt64("SELECT COALESCE(SUM(stock), 0) FROM products")
	return bal, stock, err
}

func baselineSqlite(db *sql.DB) (bal, stock int64, err error) {
	if err = db.QueryRow("SELECT COALESCE(SUM(balance), 0) FROM accounts").Scan(&bal); err != nil {
		return
	}
	err = db.QueryRow("SELECT COALESCE(SUM(stock), 0) FROM products").Scan(&stock)
	return
}

func sqlppRead(c *sqlpp.Conn, clientID int, rng *rand.Rand) error {
	kind := rng.Intn(4)
	switch kind {
	case 0:
		_, err := c.Query("SELECT a.name, a.balance, (SELECT COALESCE(SUM(o.total), 0) FROM orders o WHERE o.account_id = a.id) AS spent FROM accounts a WHERE a.id = ?", int64(clientID))
		return err
	case 1:
		sku := fmt.Sprintf("SKU-%04d", 1+rng.Intn(seedProducts))
		_, err := c.Query("SELECT sku, name, price, stock FROM products WHERE sku = ?", sku)
		return err
	case 2:
		_, err := c.Query("SELECT o.id, o.qty, o.total, p.name FROM orders o JOIN products p ON p.id = o.product_id WHERE o.account_id = ? ORDER BY o.id DESC LIMIT 5", int64(clientID))
		return err
	default:
		_, err := c.Query("SELECT product_id, SUM(qty) AS units, SUM(total) AS revenue, COUNT(*) AS n FROM orders WHERE created_at >= 0 GROUP BY product_id ORDER BY revenue DESC LIMIT 5")
		return err
	}
}

func sqliteRead(db *sql.DB, clientID int, rng *rand.Rand) error {
	kind := rng.Intn(4)
	switch kind {
	case 0:
		var name string
		var balance int64
		var spent int64
		return db.QueryRow("SELECT a.name, a.balance, (SELECT COALESCE(SUM(o.total), 0) FROM orders o WHERE o.account_id = a.id) AS spent FROM accounts a WHERE a.id = ?", int64(clientID)).Scan(&name, &balance, &spent)
	case 1:
		sku := fmt.Sprintf("SKU-%04d", 1+rng.Intn(seedProducts))
		var s, n string
		var p, st int64
		return db.QueryRow("SELECT sku, name, price, stock FROM products WHERE sku = ?", sku).Scan(&s, &n, &p, &st)
	case 2:
		rows, err := db.Query("SELECT o.id, o.qty, o.total, p.name FROM orders o JOIN products p ON p.id = o.product_id WHERE o.account_id = ? ORDER BY o.id DESC LIMIT 5", int64(clientID))
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var id, qty, total int64
			var name string
			if err := rows.Scan(&id, &qty, &total, &name); err != nil {
				return err
			}
		}
		return rows.Err()
	default:
		rows, err := db.Query("SELECT product_id, SUM(qty) AS units, SUM(total) AS revenue, COUNT(*) AS n FROM orders WHERE created_at >= 0 GROUP BY product_id ORDER BY revenue DESC LIMIT 5")
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var pid, units, rev, n int64
			if err := rows.Scan(&pid, &units, &rev, &n); err != nil {
				return err
			}
		}
		return rows.Err()
	}
}

func retryDelay(clientID, attempt int) time.Duration {
	// Deterministic exponential backoff + jitter (no RNG consumption, so both
	// engines keep the same workload sequence). Breaks hot-key retry storms.
	shift := attempt
	if shift > 3 {
		shift = 3
	}
	d := (500 * time.Microsecond) << shift
	jitter := time.Duration((int64(clientID)*37+int64(attempt)*53)%500) * time.Microsecond
	d += jitter
	if d > 5*time.Millisecond {
		d = 5 * time.Millisecond
	}
	return d
}

type runResult struct {
	engine    string
	requests  int64
	reads     int64
	writes    int64
	retries   int64
	failures  int64
	elapsed   time.Duration
	rate      float64
	p50Ms     float64
	p95Ms     float64
	p99Ms     float64
	maxMs     float64
	invariant bool
	detail    string
	dirBytes  int64
}

func latencyStats(latencies []int64, elapsed time.Duration) (p50, p95, p99, max float64) {
	if len(latencies) == 0 {
		return
	}
	sort.Slice(latencies, func(i, j int) bool { return latencies[i] < latencies[j] })
	ms := func(ns int64) float64 { return float64(ns) / 1e6 }
	p50 = ms(latencies[len(latencies)*50/100])
	p95 = ms(latencies[min(len(latencies)-1, len(latencies)*95/100)])
	p99 = ms(latencies[min(len(latencies)-1, len(latencies)*99/100)])
	max = ms(latencies[len(latencies)-1])
	return
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func dirSize(path string) int64 {
	var total int64
	filepath.Walk(path, func(_ string, info os.FileInfo, err error) error {
		if err == nil && !info.IsDir() {
			total += info.Size()
		}
		return nil
	})
	return total
}

func runSqlppEngine(cfg *config, dbPath string, seed seedData, endTime time.Time) runResult {
	res := runResult{engine: "sqlpp"}
	setupConn, err := setupSqlpp(dbPath, seed)
	if err != nil {
		res.failures = 1
		res.detail = fmt.Sprintf("setup failed: %v", err)
		return res
	}
	baseBal, baseStock, err := baselineSqlpp(setupConn)
	if err != nil {
		setupConn.Close()
		res.failures = 1
		res.detail = fmt.Sprintf("baseline failed: %v", err)
		return res
	}
	setupConn.Close()

	conns := make(chan *sqlpp.Conn, cfg.writers)
	allConns := make([]*sqlpp.Conn, 0, cfg.writers)
	for i := 0; i < cfg.writers; i++ {
		c, err := sqlpp.Open(dbPath, sqlpp.LaneQuota(8*1024*1024))
		if err != nil {
			res.failures = 1
			res.detail = fmt.Sprintf("open failed: %v", err)
			for _, oc := range allConns {
				oc.Close()
			}
			return res
		}
		allConns = append(allConns, c)
		conns <- c
	}
	var reads, writes, retries, failures, nextOrderID int64
	nextOrderID = seedOrders
	start := time.Now()
	endTime = start.Add(cfg.duration)
	resultsCh := make(chan struct {
		latencies []int64
		reads     int64
		writes    int64
		retries   int64
		failures  int64
	}, cfg.clients)
	var startWG sync.WaitGroup
	startWG.Add(1)
	for cid := 1; cid <= cfg.clients; cid++ {
		go func(clientID int) {
			startWG.Wait()
			rng := rand.New(rand.NewSource(cfg.seed*1009 + int64(clientID)))
			lats := make([]int64, 0, 16)
			cr := struct {
				latencies []int64
				reads     int64
				writes    int64
				retries   int64
				failures  int64
			}{}
			for time.Now().Before(endTime) {
				t0 := time.Now()
				if rng.Float64() < 0.55 {
					conn := <-conns
					err := sqlppRead(conn, clientID, rng)
					// Reads normally cannot conflict, but transient retryable
					// statuses (busy/stale/snapshot pressure) are safe to retry
					// like writes instead of counting as hard worker failures.
					for attempt := 0; err != nil && sqlpp.IsRetryable(err) && attempt < 8; attempt++ {
						cr.retries++
						time.Sleep(retryDelay(clientID, attempt))
						err = sqlppRead(conn, clientID, rng)
					}
					conns <- conn
					if err != nil {
						cr.failures++
					} else {
						cr.reads++
					}
				} else {
					pid := 1 + rng.Intn(seedProducts)
					qty := int64(1 + rng.Intn(3))
					orderID := atomic.AddInt64(&nextOrderID, 1)
					done := false
					for attempt := 0; attempt < 200 && !done; attempt++ {
						conn := <-conns
						err := func(c *sqlpp.Conn) error {
							if err := c.Begin(); err != nil {
								return err
							}
							rollback := func() { _ = c.Rollback() }
							balRows, err := c.Query("SELECT balance FROM accounts WHERE id = ?", int64(clientID))
							if err != nil {
								rollback()
								return err
							}
							if len(balRows.Data) == 0 {
								rollback()
								return nil
							}
							balance, _ := balRows.Data[0][0].(int64)
							prodRows, err := c.Query("SELECT price, stock FROM products WHERE id = ?", int64(pid))
							if err != nil {
								rollback()
								return err
							}
							if len(prodRows.Data) == 0 {
								rollback()
								return nil
							}
							price, _ := prodRows.Data[0][0].(int64)
							stock, _ := prodRows.Data[0][1].(int64)
							total := price * qty
							if balance < total || stock < qty {
								rollback()
								return nil
							}
							if _, err := c.Run("UPDATE accounts SET balance = balance - ? WHERE id = ?", total, int64(clientID)); err != nil {
								rollback()
								return err
							}
							if _, err := c.Run("UPDATE products SET stock = stock - ? WHERE id = ?", qty, int64(pid)); err != nil {
								rollback()
								return err
							}
							if _, err := c.Run("INSERT INTO orders (id, account_id, product_id, qty, total, created_at) VALUES (?, ?, ?, ?, ?, ?)", orderID, int64(clientID), int64(pid), qty, total, int64(attempt)); err != nil {
								rollback()
								return err
							}
							if err := c.Commit(); err != nil {
								_ = c.Rollback()
								return err
							}
							return nil
						}(conn)
						conns <- conn
						if err == nil {
							cr.writes++
							done = true
							break
						}
						if sqlpp.IsRetryable(err) {
							cr.retries++
							time.Sleep(retryDelay(clientID, attempt))
							continue
						}
						cr.failures++
						break
					}
					if !done {
						cr.failures++
					}
				}
				lats = append(lats, int64(time.Since(t0)))
				// Avoid unbounded memory in long runs: keep up to 4096 samples/client.
				if len(lats) >= 4096 {
					lats = lats[:0]
				}
			}
			cr.latencies = lats
			resultsCh <- cr
		}(cid)
	}
	startWG.Done()
	var allLats []int64
	for i := 0; i < cfg.clients; i++ {
		cr := <-resultsCh
		allLats = append(allLats, cr.latencies...)
		reads += cr.reads
		writes += cr.writes
		retries += cr.retries
		failures += cr.failures
	}
	elapsed := time.Since(start)
	for _, c := range allConns {
		c.Close()
	}
	// Verify from a fresh connection.
	verifyConn, err := sqlpp.Open(dbPath, sqlpp.LaneQuota(8*1024*1024))
	if err == nil {
		var bal, stock, cnt, newCnt, newTotal, newQty, minBal, minStock int64
		ok := true
		if bal, _, err = verifyConn.QueryInt64("SELECT COALESCE(SUM(balance),0) FROM accounts"); err != nil {
			ok = false
		}
		if stock, _, err = verifyConn.QueryInt64("SELECT COALESCE(SUM(stock),0) FROM products"); err != nil {
			ok = false
		}
		if cnt, _, err = verifyConn.QueryInt64("SELECT COUNT(*) FROM orders"); err != nil {
			ok = false
		}
		if newCnt, _, err = verifyConn.QueryInt64("SELECT COUNT(*) FROM orders WHERE id > ?", int64(seedOrders)); err != nil {
			ok = false
		}
		if newTotal, _, err = verifyConn.QueryInt64("SELECT COALESCE(SUM(total),0) FROM orders WHERE id > ?", int64(seedOrders)); err != nil {
			ok = false
		}
		if newQty, _, err = verifyConn.QueryInt64("SELECT COALESCE(SUM(qty),0) FROM orders WHERE id > ?", int64(seedOrders)); err != nil {
			ok = false
		}
		if minBal, _, err = verifyConn.QueryInt64("SELECT MIN(balance) FROM accounts"); err != nil {
			ok = false
		}
		if minStock, _, err = verifyConn.QueryInt64("SELECT MIN(stock) FROM products"); err != nil {
			ok = false
		}
		verifyConn.Close()
		res.invariant = ok && cnt == seedOrders+writes && newCnt == writes && bal == baseBal-newTotal && stock == baseStock-newQty && minBal >= 0 && minStock >= 0 && failures == 0
		res.detail = fmt.Sprintf("orders=%d new=%d new_total=%d balance_ok=%v stock_ok=%v min_balance=%d min_stock=%d", cnt, newCnt, newTotal, bal == baseBal-newTotal, stock == baseStock-newQty, minBal, minStock)
	} else {
		res.invariant = false
		res.detail = fmt.Sprintf("verify open failed: %v", err)
	}
	res.requests = reads + writes
	res.reads = reads
	res.writes = writes
	res.retries = retries
	res.failures = failures
	res.elapsed = elapsed
	if elapsed > 0 {
		res.rate = float64(res.requests) / elapsed.Seconds()
	}
	res.p50Ms, res.p95Ms, res.p99Ms, res.maxMs = latencyStats(allLats, elapsed)
	res.dirBytes = dirSize(filepath.Dir(dbPath))
	return res
}

func sqliteIsBusy(err error) bool {
	if err == nil {
		return false
	}
	var se sqlite3.Error
	if errors.As(err, &se) {
		return se.Code == sqlite3.ErrBusy || se.Code == sqlite3.ErrLocked
	}
	low := strings.ToLower(err.Error())
	return strings.Contains(low, "database is locked") || strings.Contains(low, "database table is locked") || strings.Contains(low, "busy")
}

func runSqliteEngine(cfg *config, dbPath string, seed seedData, _ time.Time) runResult {
	res := runResult{engine: "sqlite"}
	db, err := setupSqlite(dbPath, seed)
	if err != nil {
		res.failures = 1
		res.detail = fmt.Sprintf("setup failed: %v", err)
		return res
	}
	baseBal, baseStock, err := baselineSqlite(db)
	if err != nil {
		db.Close()
		res.failures = 1
		res.detail = fmt.Sprintf("baseline failed: %v", err)
		return res
	}
	var reads, writes, retries, failures, nextOrderID int64
	nextOrderID = seedOrders
	start := time.Now()
	endTime := start.Add(cfg.duration)
	resultsCh := make(chan struct {
		latencies []int64
		reads     int64
		writes    int64
		retries   int64
		failures  int64
	}, cfg.clients)
	var startWG sync.WaitGroup
	startWG.Add(1)
	for cid := 1; cid <= cfg.clients; cid++ {
		go func(clientID int) {
			startWG.Wait()
			rng := rand.New(rand.NewSource(cfg.seed*1009 + int64(clientID)))
			lats := make([]int64, 0, 16)
			cr := struct {
				latencies []int64
				reads     int64
				writes    int64
				retries   int64
				failures  int64
			}{}
			for time.Now().Before(endTime) {
				t0 := time.Now()
				if rng.Float64() < 0.55 {
					if err := sqliteRead(db, clientID, rng); err != nil {
						cr.failures++
					} else {
						cr.reads++
					}
				} else {
					pid := int64(1 + rng.Intn(seedProducts))
					qty := int64(1 + rng.Intn(3))
					orderID := atomic.AddInt64(&nextOrderID, 1)
					done := false
					for attempt := 0; attempt < 200 && !done; attempt++ {
						tx, err := db.Begin()
						if err == nil {
							rollback := func() { _ = tx.Rollback() }
							var balance int64
							if qerr := tx.QueryRow("SELECT balance FROM accounts WHERE id = ?", int64(clientID)).Scan(&balance); qerr != nil {
								rollback()
								err = qerr
							} else {
								var price, stock int64
								if qerr := tx.QueryRow("SELECT price, stock FROM products WHERE id = ?", pid).Scan(&price, &stock); qerr != nil {
									rollback()
									err = qerr
								} else {
									total := price * qty
									if balance >= total && stock >= qty {
										if _, xerr := tx.Exec("UPDATE accounts SET balance = balance - ? WHERE id = ?", total, int64(clientID)); xerr != nil {
											rollback()
											err = xerr
										} else if _, xerr := tx.Exec("UPDATE products SET stock = stock - ? WHERE id = ?", qty, pid); xerr != nil {
											rollback()
											err = xerr
										} else if _, xerr := tx.Exec("INSERT INTO orders (id, account_id, product_id, qty, total, created_at) VALUES (?, ?, ?, ?, ?, ?)", orderID, int64(clientID), pid, qty, total, int64(attempt)); xerr != nil {
											rollback()
											err = xerr
										} else if xerr := tx.Commit(); xerr != nil {
											rollback()
											err = xerr
										} else {
											cr.writes++
											done = true
											break
										}
									} else {
										rollback()
										err = nil
										done = true
										break
									}
								}
							}
						}
						if err == nil {
							// skipped due to balance/stock
							done = true
							break
						}
						if sqliteIsBusy(err) {
							cr.retries++
							time.Sleep(retryDelay(clientID, attempt))
							continue
						}
						cr.failures++
						break
					}
					if !done {
						cr.failures++
					}
				}
				lats = append(lats, int64(time.Since(t0)))
				if len(lats) >= 4096 {
					lats = lats[:0]
				}
			}
			cr.latencies = lats
			resultsCh <- cr
		}(cid)
	}
	startWG.Done()
	var allLats []int64
	for i := 0; i < cfg.clients; i++ {
		cr := <-resultsCh
		allLats = append(allLats, cr.latencies...)
		reads += cr.reads
		writes += cr.writes
		retries += cr.retries
		failures += cr.failures
	}
	elapsed := time.Since(start)
	db.Close()
	// Verify from a fresh connection.
	vdb, err := sql.Open("sqlite3", sqliteDSN(dbPath))
	if err == nil {
		vdb.SetMaxOpenConns(1)
		var bal, stock, cnt, newCnt, newTotal, newQty, minBal, minStock int64
		ok := true
		fail := func(e error) {
			if e != nil {
				ok = false
			}
		}
		var e error
		e = vdb.QueryRow("SELECT COALESCE(SUM(balance),0) FROM accounts").Scan(&bal)
		fail(e)
		e = vdb.QueryRow("SELECT COALESCE(SUM(stock),0) FROM products").Scan(&stock)
		fail(e)
		e = vdb.QueryRow("SELECT COUNT(*) FROM orders").Scan(&cnt)
		fail(e)
		e = vdb.QueryRow("SELECT COUNT(*) FROM orders WHERE id > ?", int64(seedOrders)).Scan(&newCnt)
		fail(e)
		e = vdb.QueryRow("SELECT COALESCE(SUM(total),0) FROM orders WHERE id > ?", int64(seedOrders)).Scan(&newTotal)
		fail(e)
		e = vdb.QueryRow("SELECT COALESCE(SUM(qty),0) FROM orders WHERE id > ?", int64(seedOrders)).Scan(&newQty)
		fail(e)
		e = vdb.QueryRow("SELECT MIN(balance) FROM accounts").Scan(&minBal)
		fail(e)
		e = vdb.QueryRow("SELECT MIN(stock) FROM products").Scan(&minStock)
		fail(e)
		vdb.Close()
		res.invariant = ok && cnt == seedOrders+writes && newCnt == writes && bal == baseBal-newTotal && stock == baseStock-newQty && minBal >= 0 && minStock >= 0 && failures == 0
		res.detail = fmt.Sprintf("orders=%d new=%d new_total=%d balance_ok=%v stock_ok=%v min_balance=%d min_stock=%d", cnt, newCnt, newTotal, bal == baseBal-newTotal, stock == baseStock-newQty, minBal, minStock)
	} else {
		res.invariant = false
		res.detail = fmt.Sprintf("verify open failed: %v", err)
	}
	res.requests = reads + writes
	res.reads = reads
	res.writes = writes
	res.retries = retries
	res.failures = failures
	res.elapsed = elapsed
	if elapsed > 0 {
		res.rate = float64(res.requests) / elapsed.Seconds()
	}
	res.p50Ms, res.p95Ms, res.p99Ms, res.maxMs = latencyStats(allLats, elapsed)
	res.dirBytes = dirSize(filepath.Dir(dbPath))
	return res
}

type config struct {
	engine   string
	writers  int
	clients  int
	duration time.Duration
	seed     int64
	dir      string
	repeat   int
	order    string
}

func cleanupFiles(path string) {
	matches, _ := filepath.Glob(path + "*")
	for _, m := range matches {
		_ = os.RemoveAll(m)
	}
}

func runOne(cfg *config, engine string, workDir string) runResult {
	dbPath := filepath.Join(workDir, "stress."+engine+".db")
	cleanupFiles(dbPath)
	seed := makeSeed(cfg.seed)
	var res runResult
	if engine == "sqlpp" {
		res = runSqlppEngine(cfg, dbPath, seed, time.Time{})
	} else {
		res = runSqliteEngine(cfg, dbPath, seed, time.Time{})
	}
	return res
}

func medianFloat(vals []float64) float64 {
	if len(vals) == 0 {
		return 0
	}
	cp := append([]float64(nil), vals...)
	sort.Float64s(cp)
	return cp[len(cp)/2]
}

func medianInt(vals []int64) int64 {
	if len(vals) == 0 {
		return 0
	}
	cp := append([]int64(nil), vals...)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	return cp[len(cp)/2]
}

func main() {
	var cfg config
	var durationStr string
	flag.StringVar(&cfg.engine, "engine", "both", "sqlpp|sqlite|both")
	flag.IntVar(&cfg.writers, "writers", 16, "DB writer connections")
	flag.IntVar(&cfg.clients, "clients", 3000, "virtual client goroutines")
	flag.StringVar(&durationStr, "duration", "3s", "run duration")
	flag.Int64Var(&cfg.seed, "seed", 42, "seed")
	flag.StringVar(&cfg.dir, "dir", "", "parent dir for temp DB (default OS temp)")
	flag.IntVar(&cfg.repeat, "repeat", 1, "number of repeats (medians reported)")
	flag.StringVar(&cfg.order, "order", "alternate", "engine order per repeat: alternate|sqlpp-first|sqlite-first")
	flag.Parse()
	d, err := time.ParseDuration(durationStr)
	if err != nil || d <= 0 {
		fmt.Fprintln(os.Stderr, "invalid --duration")
		os.Exit(2)
	}
	cfg.duration = d
	if cfg.clients < 1 || cfg.writers < 1 || cfg.repeat < 1 {
		fmt.Fprintln(os.Stderr, "clients/writers/repeat must be >= 1")
		os.Exit(2)
	}
	baseDir := cfg.dir
	if baseDir == "" {
		baseDir = os.TempDir()
	}
	if err := os.MkdirAll(baseDir, 0o755); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	workDir, err := os.MkdirTemp(baseDir, "sqlpp-go-stress-")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	defer os.RemoveAll(workDir)
	engines := []string{"sqlpp", "sqlite"}
	if cfg.engine == "sqlpp" || cfg.engine == "sqlite" {
		engines = []string{cfg.engine}
	}
	byEngine := map[string][]runResult{}
	ok := true
	for r := 0; r < cfg.repeat; r++ {
		order := append([]string(nil), engines...)
		if cfg.order == "sqlite-first" || (cfg.order == "alternate" && r%2 == 1 && len(order) == 2) {
			order[0], order[1] = order[1], order[0]
		}
		for _, e := range order {
			res := runOne(&cfg, e, workDir)
			byEngine[e] = append(byEngine[e], res)
			fmt.Printf("go_stress %s repeat=%d/%d: writers=%d clients=%d duration=%s requests=%d reads=%d writes=%d retries=%d failures=%d rate=%.0f req/s p50=%.2fms p95=%.2fms p99=%.2fms max=%.2fms dir=%dMiB invariant=%v (%s)\n",
				e, r+1, cfg.repeat, cfg.writers, cfg.clients, cfg.duration, res.requests, res.reads, res.writes, res.retries, res.failures, res.rate, res.p50Ms, res.p95Ms, res.p99Ms, res.maxMs, res.dirBytes/(1024*1024), res.invariant, res.detail)
			if !res.invariant {
				ok = false
			}
			cleanupFiles(filepath.Join(workDir, "stress."+e+".db"))
		}
	}
	medians := map[string]runResult{}
	for _, e := range engines {
		rs := byEngine[e]
		var rates, p50s, p95s, p99s, maxs []float64
		var requests, reads, writes, retries, failures, dirs []int64
		elapsed := int64(0)
		inv := true
		for _, x := range rs {
			rates = append(rates, x.rate)
			p50s = append(p50s, x.p50Ms)
			p95s = append(p95s, x.p95Ms)
			p99s = append(p99s, x.p99Ms)
			maxs = append(maxs, x.maxMs)
			requests = append(requests, x.requests)
			reads = append(reads, x.reads)
			writes = append(writes, x.writes)
			retries = append(retries, x.retries)
			failures = append(failures, x.failures)
			dirs = append(dirs, x.dirBytes)
			elapsed += int64(x.elapsed)
			inv = inv && x.invariant
		}
		m := runResult{engine: e, requests: medianInt(requests), reads: medianInt(reads), writes: medianInt(writes), retries: medianInt(retries), failures: medianInt(failures), rate: medianFloat(rates), p50Ms: medianFloat(p50s), p95Ms: medianFloat(p95s), p99Ms: medianFloat(p99s), maxMs: medianFloat(maxs), dirBytes: medianInt(dirs), invariant: inv}
		m.elapsed = time.Duration(elapsed / int64(len(rs)))
		m.detail = "median of repeats"
		medians[e] = m
		fmt.Printf("go_stress %s MEDIAN(%d): requests=%d rate=%.0f req/s p50=%.2fms p95=%.2fms p99=%.2fms max=%.2fms invariant=%v\n", e, cfg.repeat, m.requests, m.rate, m.p50Ms, m.p95Ms, m.p99Ms, m.maxMs, m.invariant)
	}
	if len(engines) == 2 {
		a, b := medians["sqlpp"], medians["sqlite"]
		ratio := 0.0
		if b.rate > 0 {
			ratio = a.rate / b.rate
		}
		fmt.Printf("comparison: go sqlpp/sqlite median throughput = %.2fx (p95 %.2fx lower, max %.2fx lower)\n", ratio, safeRatio(b.p95Ms, a.p95Ms), safeRatio(b.maxMs, a.maxMs))
	}
	if !ok {
		os.Exit(1)
	}
}

func safeRatio(a, b float64) float64 {
	if b == 0 {
		return 0
	}
	return a / b
}
