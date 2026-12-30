import datetime
import decimal
import os
import shutil
import tempfile
import threading
import unittest

import sqlpp


class SqlppDBAPITest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sqlpp-py-")
        self.db = os.path.join(self.tmp, "main.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_module_contract(self):
        self.assertEqual(sqlpp.apilevel, "2.0")
        self.assertEqual(sqlpp.paramstyle, "qmark")
        self.assertIn(sqlpp.threadsafety, (1, 2, 3))
        for cls in (sqlpp.Warning, sqlpp.Error, sqlpp.InterfaceError, sqlpp.DatabaseError,
                    sqlpp.DataError, sqlpp.OperationalError, sqlpp.IntegrityError,
                    sqlpp.InternalError, sqlpp.ProgrammingError, sqlpp.NotSupportedError):
            self.assertTrue(issubclass(cls, Exception))
        self.assertTrue(issubclass(sqlpp.InterfaceError, sqlpp.Error))
        self.assertTrue(issubclass(sqlpp.OperationalError, sqlpp.DatabaseError))
        self.assertGreaterEqual(sqlpp.abi_version(), 1)

    def test_crud_flow_and_description(self):
        conn = sqlpp.connect(self.db, shared=True)
        try:
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
            cur = conn.execute("INSERT INTO users VALUES (?, ?)", (1, "alice"))
            self.assertEqual(cur.rowcount, 1)
            cur = conn.execute("INSERT INTO users VALUES (?, ?)", (2, None))
            self.assertEqual(cur.rowcount, 1)

            cur = conn.execute("SELECT id, name FROM users ORDER BY id")
            self.assertIsNotNone(cur.description)
            self.assertEqual([d[0] for d in cur.description], ["id", "name"])
            self.assertEqual(cur.rowcount, -1)
            self.assertEqual(cur.fetchone(), (1, "alice"))
            self.assertEqual(cur.fetchall(), [(2, None)])
            self.assertIsNone(cur.fetchone())

            cur = conn.execute("SELECT id FROM users WHERE id = ?", (99,))
            self.assertIsNotNone(cur.description)
            self.assertEqual(cur.fetchall(), [])
        finally:
            conn.close()

    def test_fetchmany_and_iteration(self):
        with sqlpp.connect(self.db) as conn:
            conn.execute("CREATE TABLE t (v INTEGER PRIMARY KEY)")
            cur = conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(1, 6)])
            self.assertEqual(cur.rowcount, 5)
            rows = conn.execute("SELECT v FROM t ORDER BY v")
            self.assertEqual(rows.fetchmany(2), [(1,), (2,)])
            self.assertEqual(rows.fetchone(), (3,))
            self.assertEqual(list(rows), [(4,), (5,)])

    def test_executemany_rollback_and_commit(self):
        conn = sqlpp.connect(self.db)
        try:
            conn.execute("CREATE TABLE t (v INTEGER PRIMARY KEY)")
            conn.begin()
            self.assertTrue(conn.in_transaction)
            conn.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
            conn.rollback()
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone(), (0,))
            conn.begin()
            conn.executemany("INSERT INTO t VALUES (?)", [(3,), (4,)])
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone(), (2,))
            conn.commit()  # no-op outside transaction
            conn.rollback()
        finally:
            conn.close()

    def test_bind_null_and_type_errors(self):
        with sqlpp.connect(self.db) as conn:
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES (?)", (None,))
            self.assertEqual(conn.execute("SELECT v FROM t").fetchone(), (None,))
            with self.assertRaises(sqlpp.ProgrammingError):
                conn.execute("SELECT ? WHERE ? = ?", (1,))
            with self.assertRaises(sqlpp.InterfaceError):
                conn.execute("SELECT v FROM t WHERE v = ?", (object(),))

    def test_sql_and_integrity_errors(self):
        with sqlpp.connect(self.db) as conn:
            with self.assertRaises(sqlpp.ProgrammingError) as cm:
                conn.execute("SELECT FROM nowhere")
            self.assertGreater(len(str(cm.exception)), 0)
            conn.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
            conn.execute("INSERT INTO u VALUES (1, 'a@x')")
            with self.assertRaises(sqlpp.IntegrityError) as im:
                conn.execute("INSERT INTO u VALUES (1, 'b@x')")
            self.assertEqual(im.exception.code, sqlpp.SQLPP_SQL)
            with self.assertRaises(sqlpp.IntegrityError):
                conn.execute("INSERT INTO u VALUES (2, 'a@x')")

    def test_executescript_checkpoint_backup(self):
        conn = sqlpp.connect(self.db, lane_quota=64 * 1024)
        try:
            cur = conn.executescript(
                "CREATE TABLE s (id INTEGER PRIMARY KEY, v TEXT);"
                "INSERT INTO s VALUES (1, 'a'), (2, 'b');"
            )
            self.assertEqual(cur.rowcount, 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM s").fetchone(), (2,))
            self.assertGreater(conn.lane_bytes, 0)
            self.assertTrue(conn.checkpoint())
            bak = os.path.join(self.tmp, "backup.db")
            conn.backup(bak)
            with sqlpp.connect(bak) as bc:
                self.assertEqual(bc.execute("SELECT COUNT(*) FROM s").fetchone(), (2,))
        finally:
            conn.close()


    def test_real_and_blob_roundtrip_parameters(self):
        with sqlpp.connect(self.db) as conn:
            conn.execute("CREATE TABLE rb (id INTEGER PRIMARY KEY, price REAL, data BLOB)")
            conn.execute("INSERT INTO rb VALUES (?, ?, ?)", (1, 1.5, b"\x00\xffhi"))
            conn.execute("INSERT INTO rb VALUES (?, ?, ?)", (2, 2, b""))  # int coerced to REAL
            conn.execute("INSERT INTO rb VALUES (?, ?, ?)", (3, -0.25, None))
            cur = conn.execute("SELECT id, price, data FROM rb ORDER BY id")
            self.assertEqual(cur.fetchall(), [
                (1, 1.5, b"\x00\xffhi"),
                (2, 2.0, b""),
                (3, -0.25, None),
            ])
            cur = conn.execute("SELECT id FROM rb WHERE price > ? ORDER BY id", (0.0,))
            self.assertEqual(cur.fetchall(), [(1,), (2,)])
            conn.execute("UPDATE rb SET price = ?, data = ? WHERE id = ?", (3.75, b"\x01\x02", 2))
            cur = conn.execute("SELECT price, data FROM rb WHERE id = ?", (2,))
            self.assertEqual(cur.fetchone(), (3.75, b"\x01\x02"))

    def test_checkpoint_during_concurrent_commits_keeps_database_valid(self):
        # Regression: a commit that staged lane pages before another connection
        # checked in a new epoch must not publish references to the old lane
        # offsets/epoch (force_wal_pages fallback).
        import sqlpp as _sqlpp
        setup = sqlpp.connect(self.db, shared=True)
        setup.execute("CREATE TABLE race (id INTEGER PRIMARY KEY, v TEXT)")
        setup.close()
        writer = sqlpp.connect(self.db, shared=True)
        ckpt = sqlpp.connect(self.db, shared=True)
        stop = False
        errors = []

        def checkpoint_loop():
            try:
                while not stop:
                    ckpt.checkpoint()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=checkpoint_loop)
        t.start()
        try:
            for batch in range(25):
                params = [(batch * 50 + i, "x" * 100) for i in range(1, 51)]
                writer.begin()
                writer.executemany("INSERT INTO race VALUES (?, ?)", params)
                writer.commit()
        except Exception:
            stop = True
            t.join()
            raise
        finally:
            stop = True
            t.join()
            writer.close()
            ckpt.close()
        self.assertEqual(errors, [])
        check = sqlpp.connect(self.db, shared=True)
        try:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM race").fetchone(), (25 * 50,))
            self.assertEqual(check.execute("SELECT COUNT(*) FROM race WHERE id = 1").fetchone(), (1,))
            self.assertTrue(check.checkpoint())
        finally:
            check.close()

    def test_closed_handles_and_context_manager(self):
        conn = sqlpp.connect(self.db)
        cur = conn.execute("CREATE TABLE t (v INTEGER PRIMARY KEY)")
        cur.close()
        with self.assertRaises(sqlpp.ProgrammingError):
            cur.execute("SELECT 1")
        conn.begin()
        conn.execute("INSERT INTO t VALUES (1)")
        conn.rollback()
        conn.close()
        with self.assertRaises(sqlpp.ProgrammingError):
            conn.cursor()
        # context manager rolls back on exception, commits otherwise
        with self.assertRaises(RuntimeError):
            with sqlpp.connect(self.db) as c2:
                c2.begin()
                c2.execute("INSERT INTO t VALUES (2)")
                raise RuntimeError("boom")
        with sqlpp.connect(self.db) as c3:
            self.assertEqual(c3.execute("SELECT COUNT(*) FROM t").fetchone(), (0,))
            c3.begin()
            c3.execute("INSERT INTO t VALUES (3)")
        with sqlpp.connect(self.db) as c4:
            self.assertEqual(c4.execute("SELECT v FROM t").fetchall(), [(3,)])

    def test_multithreaded_serialized_connection(self):
        conn = sqlpp.connect(self.db)
        try:
            conn.execute("CREATE TABLE mt (v INTEGER PRIMARY KEY)")
            errors = []

            def worker(base):
                try:
                    for i in range(base, base + 20):
                        with conn._lock:
                            conn.execute("INSERT INTO mt VALUES (?)", (i,))
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(t * 20,)) for t in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mt").fetchone(), (80,))
        finally:
            conn.close()

    def test_multiple_connections_concurrent(self):
        setup = sqlpp.connect(self.db)
        setup.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
        setup.close()
        errors = []

        def worker(wid):
            try:
                c = sqlpp.connect(self.db, shared=True)
                for i in range(10):
                    c.execute("INSERT INTO t VALUES (?, ?)", (wid * 10 + i, i))
                c.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        with sqlpp.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM t").fetchone(), (40,))


    def test_sync_modes(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE sm (id INTEGER PRIMARY KEY, v TEXT)")
            self.assertEqual(conn.sync_mode, sqlpp.SQLPP_SYNC_FULL)
            conn.set_sync_mode(sqlpp.SQLPP_SYNC_NORMAL)
            self.assertEqual(conn.sync_mode, sqlpp.SQLPP_SYNC_NORMAL)
            conn.execute("INSERT INTO sm VALUES (1, 'n')")
            conn.set_sync_mode(sqlpp.SQLPP_SYNC_OFF)
            self.assertEqual(conn.sync_mode, sqlpp.SQLPP_SYNC_OFF)
            conn.execute("INSERT INTO sm VALUES (2, 'o')")
            with self.assertRaises(sqlpp.InterfaceError):
                conn.set_sync_mode(99)
            conn.set_sync_mode(sqlpp.SQLPP_SYNC_FULL)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sm").fetchone(), (2,))
            self.assertTrue(conn.checkpoint())
        with sqlpp.connect(self.db, shared=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sm").fetchone(), (2,))
        with self.assertRaises(sqlpp.InterfaceError):
            sqlpp.connect(self.db).set_sync_mode(99)


    def test_explain_query_plan_and_prepared(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE ep (id INTEGER PRIMARY KEY, a INTEGER NOT NULL, b INTEGER NOT NULL)")
            conn.execute("INSERT INTO ep VALUES (1, 1, 30), (2, 1, 10), (3, 2, 20)")
            conn.execute("CREATE INDEX ep_ab ON ep (a, b)")
            cur = conn.execute("EXPLAIN QUERY PLAN SELECT id FROM ep WHERE a = ? ORDER BY b DESC LIMIT 2", (1,))
            self.assertEqual([d[0] for d in cur.description], ["id", "parent", "notused", "detail"])
            rows = cur.fetchall()
            self.assertEqual(len(rows), 2)
            self.assertIn("SEARCH ep USING INDEX ep_ab", rows[0][3])
            self.assertIn("USE INDEX ep_ab FOR ORDER BY", rows[1][3])
            got = conn.execute("SELECT id FROM ep WHERE a = ? ORDER BY b DESC LIMIT 2", (1,)).fetchall()
            self.assertEqual(got, [(1,), (2,)])
            # Prepared statement cache + explain reuse across execute calls.
            again = conn.execute("EXPLAIN QUERY PLAN SELECT id FROM ep WHERE a = ? ORDER BY b DESC", (2,)).fetchall()
            self.assertIn("USE INDEX ep_ab FOR ORDER BY", again[1][3])

    def test_transact_retries_typed_conflicts_only(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE tr (id INTEGER PRIMARY KEY, v INTEGER NOT NULL)")
            calls = {"n": 0}

            def flaky(c):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise sqlpp.OperationalError("synthetic conflict", sqlpp.SQLPP_CONFLICT)
                c.execute("INSERT INTO tr VALUES (1, 7)")
                return 42

            self.assertEqual(conn.transact(flaky), 42)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(conn.execute("SELECT v FROM tr WHERE id = 1").fetchone(), (7,))
            self.assertTrue(sqlpp.is_retryable(sqlpp.OperationalError("x", sqlpp.SQLPP_BUSY)))
            self.assertFalse(sqlpp.is_retryable(sqlpp.OperationalError("x", sqlpp.SQLPP_SQL)))

            calls2 = {"n": 0}

            def bad(c):
                calls2["n"] += 1
                raise sqlpp.DatabaseError("syntax error", sqlpp.SQLPP_SQL)

            with self.assertRaises(sqlpp.DatabaseError):
                conn.transact(bad)
            self.assertEqual(calls2["n"], 1)


    def test_lastrowid_and_rowid_column(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            cur = conn.execute("CREATE TABLE r (a TEXT, b INTEGER)")
            self.assertEqual(cur.lastrowid, 0)
            cur = conn.execute("INSERT INTO r VALUES ('q', 7), ('r', 8)")
            self.assertEqual(cur.lastrowid, 2)
            self.assertEqual(conn.execute("SELECT last_insert_rowid() FROM r").fetchone(), (2,))
            self.assertEqual(
                conn.execute("SELECT rowid, a FROM r WHERE rowid = 2").fetchall(),
                [(2, "r")],
            )
            self.assertEqual(
                conn.execute("SELECT rowid FROM r ORDER BY rowid DESC").fetchall(),
                [(2,), (1,)],
            )
            cur = conn.execute("UPDATE r SET b = 9 WHERE rowid = 1")
            self.assertEqual(cur.lastrowid, 2)


    def test_resource_quota_returns_typed_error(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.set_tx_quota_pages(1)
            with self.assertRaises(sqlpp.DatabaseError) as ctx:
                conn.execute("CREATE TABLE q (id INTEGER PRIMARY KEY, v TEXT)")
            self.assertEqual(getattr(ctx.exception, "code", 0), sqlpp.SQLPP_QUOTA)
            conn.set_tx_quota_pages(0)
            conn.execute("CREATE TABLE q (id INTEGER PRIMARY KEY, v TEXT)")
            conn.set_page_quota_pages(1)
            with self.assertRaises(sqlpp.DatabaseError) as ctx2:
                conn.execute("INSERT INTO q VALUES (1, 'a')")
            self.assertEqual(getattr(ctx2.exception, "code", 0), sqlpp.SQLPP_QUOTA)
            conn.set_page_quota_pages(0)
            conn.execute("INSERT INTO q VALUES (1, 'a')")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM q").fetchone(), (1,))

    def test_strict_type_adapters(self):
        import uuid
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute(
                "CREATE TABLE ta (id INTEGER PRIMARY KEY, flag BOOLEAN, u UUID, d DATE, "
                "t TIME, ts TIMESTAMP, j JSON, m DECIMAL(10,2))"
            )
            uid = uuid.UUID("550E8400-E29B-41D4-A716-446655440000")
            dt = datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
            cur = conn.execute(
                "INSERT INTO ta (flag, u, d, t, ts, j, m) VALUES (?,?,?,?,?,?,?)",
                (True, uid, datetime.date(2024, 2, 29), datetime.time(12, 34, 56, 700000),
                 dt, '{"a":1}', decimal.Decimal("0.30")),
            )
            self.assertEqual(cur.lastrowid, 1)
            row = conn.execute("SELECT flag, u, d, t, ts, j, m FROM ta").fetchone()
            self.assertEqual(row, (1, "550e8400-e29b-41d4-a716-446655440000", "2024-02-29",
                                    "12:34:56.700", "2024-01-01T10:00:00.000Z", '{"a":1}', "0.30"))
            with self.assertRaises(sqlpp.DatabaseError):
                conn.execute("INSERT INTO ta (m) VALUES (?)", (decimal.Decimal("1.234"),))
            with self.assertRaises(sqlpp.DatabaseError):
                conn.execute("INSERT INTO ta (j) VALUES (?)", ('{"bad":}',))


if __name__ == "__main__":
    unittest.main()
