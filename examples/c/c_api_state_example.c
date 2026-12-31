/* Stateful C ABI example/test for Sqlite++.
 * Build:
 *   blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
 *   cc -Iinclude examples/c/c_api_state_example.c /tmp/libsqlpp.so -Wl,-rpath,/tmp -o /tmp/c_api_state_example
 * Run: /tmp/c_api_state_example /tmp/sqlpp_state_example.db
 */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include "sqlpp.h"

#define CHECK(cond) do { if (!(cond)) { fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); return 1; } } while (0)

static int copy_msg(int64_t n, const unsigned char *buf, char *dst, size_t cap) {
    if (n < 0) return -1;
    if ((size_t)n >= cap) return -1;
    memcpy(dst, buf, (size_t)n);
    dst[n] = 0;
    return (int)n;
}

int main(int argc, char **argv) {
    const char *path = argc > 1 ? argv[1] : "/tmp/sqlpp_state_example.db";
    CHECK(sqlpp_abi_version() == 1);
    uint64_t conn = 0;
    CHECK(sqlpp_open((const uint8_t *)path, strlen(path), SQLPP_OPEN_SHARED, &conn) == SQLPP_OK);
    CHECK(conn != 0);

    const char *create = "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)";
    CHECK(sqlpp_exec(conn, (const uint8_t *)create, strlen(create)) == SQLPP_OK);
    const char *ins = "INSERT INTO users VALUES (1, 'alice'), (2, 'bob')";
    CHECK(sqlpp_exec(conn, (const uint8_t *)ins, strlen(ins)) == SQLPP_OK);
    CHECK(sqlpp_changes(conn) == 2);

    uint64_t st = 0;
    const char *sel = "SELECT id, name FROM users ORDER BY id";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)sel, strlen(sel), &st) == SQLPP_OK);
    CHECK(st != 0);
    CHECK(sqlpp_bind_count(st) == 0);
    CHECK(sqlpp_step(st) == SQLPP_ROW);
    CHECK(sqlpp_column_count(st) == 2);
    unsigned char namebuf[32];
    int64_t n = sqlpp_column_name(st, 1, namebuf, sizeof(namebuf));
    CHECK(n == 4 && memcmp(namebuf, "name", 4) == 0);
    CHECK(sqlpp_column_type(st, 0) == SQLPP_INTEGER);
    CHECK(sqlpp_column_i64(st, 0) == 1);
    CHECK(sqlpp_column_type(st, 1) == SQLPP_TEXT);
    n = sqlpp_column_text(st, 1, namebuf, sizeof(namebuf));
    CHECK(n == 5 && memcmp(namebuf, "alice", 5) == 0);
    /* Too-small buffer reports -(needed+2). */
    CHECK(sqlpp_column_text(st, 1, namebuf, 2) == -(5 + 2));
    CHECK(sqlpp_step(st) == SQLPP_ROW);
    CHECK(sqlpp_column_i64(st, 0) == 2);
    n = sqlpp_column_text(st, 1, namebuf, sizeof(namebuf));
    CHECK(n == 3 && memcmp(namebuf, "bob", 3) == 0);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_stmt_close(st) == SQLPP_OK);

    const char *iprep = "INSERT INTO users VALUES (?, ?)";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)iprep, strlen(iprep), &st) == SQLPP_OK);
    CHECK(sqlpp_bind_count(st) == 2);
    CHECK(sqlpp_bind_i64(st, 1, 3) == SQLPP_OK);
    CHECK(sqlpp_bind_text(st, 2, (const uint8_t *)"carol", 5) == SQLPP_OK);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_changes(conn) == 1);
    CHECK(sqlpp_reset(st) == SQLPP_OK);
    CHECK(sqlpp_bind_i64(st, 1, 4) == SQLPP_OK);
    CHECK(sqlpp_bind_text(st, 2, (const uint8_t *)"dave", 4) == SQLPP_OK);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_reset(st) == SQLPP_OK);
    CHECK(sqlpp_bind_i64(st, 3, 99) == SQLPP_RANGE);
    CHECK(sqlpp_bind_real(st, 1, 1.5) == SQLPP_OK);
    CHECK(sqlpp_stmt_close(st) == SQLPP_OK);

    CHECK(sqlpp_begin(conn) == SQLPP_OK);
    CHECK(sqlpp_in_transaction(conn) == 1);
    const char *x = "UPDATE users SET name = 'ALICE' WHERE id = 1";
    CHECK(sqlpp_exec(conn, (const uint8_t *)x, strlen(x)) == SQLPP_OK);
    CHECK(sqlpp_commit(conn) == SQLPP_OK);
    CHECK(sqlpp_in_transaction(conn) == 0);

    const char *one = "SELECT name FROM users WHERE id = 1";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)one, strlen(one), &st) == SQLPP_OK);
    CHECK(sqlpp_step(st) == SQLPP_ROW);
    n = sqlpp_column_text(st, 0, namebuf, sizeof(namebuf));
    CHECK(n == 5 && memcmp(namebuf, "ALICE", 5) == 0);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_stmt_close(st) == SQLPP_OK);

    /* SQL error + message retrieval. */
    uint64_t bad = 0;
    const char *bad_sql = "SELECT FROM nowhere";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)bad_sql, strlen(bad_sql), &bad) < 0);
    CHECK(bad == 0);
    char msg[256];
    CHECK(copy_msg(sqlpp_errmsg(conn, (unsigned char *)msg, sizeof(msg)), (const unsigned char *)msg, msg, sizeof(msg)) >= 0);
    CHECK(sqlpp_stmt_errmsg(st, (unsigned char *)msg, sizeof(msg)) < 0);

    /* REAL + BLOB bindings/columns. */
    const char *rb = "CREATE TABLE rb (id INTEGER PRIMARY KEY, price REAL, data BLOB)";
    CHECK(sqlpp_exec(conn, (const uint8_t *)rb, strlen(rb)) == SQLPP_OK);
    const char *ip = "INSERT INTO rb VALUES (?, ?, ?)";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)ip, strlen(ip), &st) == SQLPP_OK);
    CHECK(sqlpp_bind_i64(st, 1, 1) == SQLPP_OK);
    CHECK(sqlpp_bind_real(st, 2, 1.5) == SQLPP_OK);
    const uint8_t blob_in[3] = {0x00, 0xff, 0x10};
    CHECK(sqlpp_bind_blob(st, 3, blob_in, 3) == SQLPP_OK);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_stmt_close(st) == SQLPP_OK);
    const char *sb = "SELECT price, data FROM rb WHERE id = 1";
    CHECK(sqlpp_prepare(conn, (const uint8_t *)sb, strlen(sb), &st) == SQLPP_OK);
    CHECK(sqlpp_step(st) == SQLPP_ROW);
    CHECK(sqlpp_column_type(st, 0) == SQLPP_REAL);
    CHECK(sqlpp_column_real(st, 0) == 1.5);
    CHECK(sqlpp_column_type(st, 1) == SQLPP_BLOB);
    unsigned char bbuf[3];
    CHECK(sqlpp_column_blob(st, 1, bbuf, sizeof(bbuf)) == 3);
    CHECK(bbuf[0] == 0x00 && bbuf[1] == 0xff && bbuf[2] == 0x10);
    CHECK(sqlpp_step(st) == SQLPP_DONE);
    CHECK(sqlpp_stmt_close(st) == SQLPP_OK);

    CHECK(sqlpp_set_lane_quota(conn, 64 * 1024) == SQLPP_OK);
    CHECK(sqlpp_lane_bytes(conn) > 0);
    int ck = sqlpp_checkpoint(conn);
    CHECK(ck == SQLPP_OK || ck == 1);
    char bak[1024];
    snprintf(bak, sizeof(bak), "%s.bak", path);
    remove(bak);
    CHECK(sqlpp_backup(conn, (const uint8_t *)bak, strlen(bak)) == SQLPP_OK);

    CHECK(sqlpp_close(conn) == SQLPP_OK);
    printf("stateful C API OK\n");
    return 0;
}
