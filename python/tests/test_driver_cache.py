"""Regression tests for the Python driver's per-connection metadata caches."""
import os
import shutil
import tempfile
import unittest

import sqlpp


class DriverCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sqlpp-py-cache-")
        self.db = os.path.join(self.tmp, "main.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_repeated_execute_uses_cached_metadata(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.executemany(
                "INSERT INTO items VALUES (?, ?)",
                [(i, f"label-{i}") for i in range(1, 6)],
            )
            sql = "SELECT id, label FROM items WHERE id >= ? ORDER BY id"
            for threshold in (1, 3, 5, 99):
                cur = conn.execute(sql, (threshold,))
                self.assertEqual([d[0] for d in cur.description], ["id", "label"])
                expected = [(i, f"label-{i}") for i in range(threshold, 6)]
                self.assertEqual(cur.fetchall(), expected)
            self.assertEqual(conn._bind_count_cache[sql], 1)
            # Zero-parameter statement uses the cached bind count of 0.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone(), (5,))
            self.assertEqual(conn._bind_count_cache["SELECT COUNT(*) FROM items"], 0)

    def test_description_cache_invalidated_after_ddl(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE t (a INTEGER)")
            conn.execute("INSERT INTO t VALUES (7)")
            self.assertEqual([d[0] for d in conn.execute("SELECT * FROM t").description], ["a"])

            conn.execute("  alter table t add column b text")
            self.assertEqual(
                [d[0] for d in conn.execute("SELECT * FROM t").description],
                ["a", "b"],
            )
            self.assertEqual(conn.execute("SELECT * FROM t").fetchall(), [(7, None)])

            conn.executescript("DROP TABLE t; CREATE TABLE t (z INTEGER, y INTEGER);")
            self.assertEqual(
                [d[0] for d in conn.execute("SELECT * FROM t").description],
                ["z", "y"],
            )

            conn.execute("DROP TABLE t")
            conn.execute("CREATE TABLE t (only_one BLOB)")
            self.assertEqual(
                [d[0] for d in conn.execute("SELECT * FROM t").description],
                ["only_one"],
            )

    def test_cross_connection_ddl_add_column(self):
        with sqlpp.connect(self.db, shared=True) as conn1:
            conn1.execute("CREATE TABLE t (a INTEGER)")
            conn1.execute("INSERT INTO t VALUES (1)")
            cur = conn1.execute("SELECT * FROM t")
            self.assertEqual([d[0] for d in cur.description], ["a"])
            self.assertEqual(cur.fetchall(), [(1,)])

            with sqlpp.connect(self.db, shared=True) as conn2:
                conn2.execute("ALTER TABLE t ADD COLUMN b TEXT")
                conn2.execute("UPDATE t SET b = 'hello'")

            cur = conn1.execute("SELECT * FROM t")
            self.assertEqual([d[0] for d in cur.description], ["a", "b"])
            self.assertEqual(cur.fetchall(), [(1, "hello")])

            # Also cover DDL via executescript on a second connection.
            with sqlpp.connect(self.db, shared=True) as conn2:
                conn2.executescript("ALTER TABLE t ADD COLUMN c INTEGER;")
            cur = conn1.execute("SELECT * FROM t")
            self.assertEqual([d[0] for d in cur.description], ["a", "b", "c"])
            self.assertEqual(cur.fetchall(), [(1, "hello", None)])

    def test_cross_connection_rename_column_same_column_count(self):
        with sqlpp.connect(self.db, shared=True) as conn1:
            conn1.execute("CREATE TABLE t (a INTEGER, b TEXT)")
            conn1.execute("INSERT INTO t VALUES (1, 'x')")
            self.assertEqual(
                [d[0] for d in conn1.execute("SELECT * FROM t").description],
                ["a", "b"],
            )
            with sqlpp.connect(self.db, shared=True) as conn2:
                conn2.execute("ALTER TABLE t RENAME COLUMN a TO renamed")
            cur = conn1.execute("SELECT * FROM t")
            self.assertEqual([d[0] for d in cur.description], ["renamed", "b"])
            self.assertEqual(cur.fetchall(), [(1, "x")])

    def test_large_text_and_blob_grow_scratch_buffer(self):
        big_text = "é" * 4096
        big_blob = bytes(range(256)) * 40  # 10240 bytes
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, txt TEXT, raw BLOB)")
            conn.execute("INSERT INTO big VALUES (?, ?, ?)", (1, big_text, big_blob))
            row = conn.execute("SELECT txt, raw FROM big WHERE id = ?", (1,)).fetchone()
            self.assertEqual(row, (big_text, big_blob))
            self.assertGreaterEqual(conn._scratch_cap, 10240)
            # Reuse the grown buffer for short values and error messages.
            conn.execute("INSERT INTO big VALUES (?, ?, ?)", (2, "x", b"y"))
            self.assertEqual(
                conn.execute("SELECT txt, raw FROM big ORDER BY id").fetchall(),
                [(big_text, big_blob), ("x", b"y")],
            )
            with self.assertRaises(sqlpp.IntegrityError):
                conn.execute("INSERT INTO big VALUES (?, ?, ?)", (1, "dup", b""))

    def test_fetch_variants_and_errors_stay_consistent(self):
        with sqlpp.connect(self.db, shared=True) as conn:
            conn.execute("CREATE TABLE seq (v INTEGER PRIMARY KEY)")
            conn.executemany("INSERT INTO seq VALUES (?)", [(i,) for i in range(1, 8)])
            cur = conn.execute("SELECT v FROM seq ORDER BY v")
            self.assertEqual(cur.fetchmany(2), [(1,), (2,)])
            self.assertEqual(cur.fetchone(), (3,))
            self.assertEqual(cur.fetchmany(), [(4,)])
            self.assertEqual(list(cur), [(5,), (6,), (7,)])
            self.assertIsNone(cur.fetchone())
            self.assertEqual(cur.fetchall(), [])
            # A fresh execute on the same SQL starts from the first row again.
            self.assertEqual(conn.execute("SELECT v FROM seq ORDER BY v").fetchall(), [(i,) for i in range(1, 8)])
            with self.assertRaises(sqlpp.ProgrammingError):
                conn.execute("SELECT v FROM seq WHERE v = ?", (1, 2))
            with self.assertRaises(sqlpp.ProgrammingError):
                conn.execute("SELECT * FROM missing_table").fetchall()


if __name__ == "__main__":
    unittest.main()
