/* Minimal N-API binding for the Sqlite++ stateful C ABI. */
#define NAPI_VERSION 8
#include <node_api.h>
#include <sqlpp.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

static char *js_to_str(napi_env env, napi_value val, size_t *out_len) {
    size_t len = 0;
    if (napi_get_value_string_utf8(env, val, NULL, 0, &len) != napi_ok) return NULL;
    char *buf = (char *)malloc(len + 1);
    if (!buf) return NULL;
    if (napi_get_value_string_utf8(env, val, buf, len + 1, &len) != napi_ok) {
        free(buf);
        return NULL;
    }
    *out_len = len;
    return buf;
}

static int js_to_u64(napi_env env, napi_value val, uint64_t *out) {
    napi_valuetype t;
    if (napi_typeof(env, val, &t) != napi_ok) return 0;
    if (t == napi_bigint) {
        bool lossless = false;
        if (napi_get_value_bigint_uint64(env, val, out, &lossless) != napi_ok) return 0;
        return 1;
    }
    int64_t v = 0;
    if (napi_get_value_int64(env, val, &v) != napi_ok) return 0;
    *out = (uint64_t)v;
    return 1;
}

static int js_to_i64(napi_env env, napi_value val, int64_t *out) {
    napi_valuetype t;
    if (napi_typeof(env, val, &t) != napi_ok) return 0;
    if (t == napi_bigint) {
        bool lossless = false;
        if (napi_get_value_bigint_int64(env, val, out, &lossless) != napi_ok) return 0;
        return 1;
    }
    if (napi_get_value_int64(env, val, out) != napi_ok) return 0;
    return 1;
}

static int js_to_i32(napi_env env, napi_value val, int32_t *out) {
    int64_t v = 0;
    if (!js_to_i64(env, val, &v)) return 0;
    *out = (int32_t)v;
    return 1;
}

static napi_value make_string(napi_env env, const char *ptr, size_t len) {
    napi_value s;
    if (napi_create_string_utf8(env, ptr ? ptr : "", len, &s) != napi_ok) return NULL;
    return s;
}

static napi_value throw_msg(napi_env env, const char *msg) {
    napi_throw_error(env, NULL, msg);
    return NULL;
}

static napi_value make_code_bigint(napi_env env, int32_t code, uint64_t handle) {
    napi_value arr, cval, hval;
    napi_create_array_with_length(env, 2, &arr);
    napi_create_int32(env, code, &cval);
    napi_set_element(env, arr, 0, cval);
    napi_create_bigint_uint64(env, handle, &hval);
    napi_set_element(env, arr, 1, hval);
    return arr;
}

static napi_value fn_abi_version(napi_env env, napi_callback_info info) {
    (void)info;
    napi_value r;
    napi_create_uint32(env, sqlpp_abi_version(), &r);
    return r;
}

/* Explicit arg helpers avoid tricky variadic packing. */
static napi_value fn_open(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "open(path, flags)");
    size_t plen = 0; char *path = js_to_str(env, argv[0], &plen);
    if (!path) return throw_msg(env, "path must be a string");
    int32_t flags = 0;
    if (!js_to_i32(env, argv[1], &flags)) { free(path); return throw_msg(env, "flags must be a number"); }
    uint64_t conn = 0;
    int32_t rc = sqlpp_open((const uint8_t *)path, plen, (uint32_t)flags, &conn);
    free(path);
    return make_code_bigint(env, rc, conn);
}
static napi_value fn_close(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "close(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_create_int32(env, sqlpp_close(conn), &r); return r;
}
static napi_value fn_exec(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "exec(conn, sql)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    size_t slen = 0; char *sql = js_to_str(env, argv[1], &slen);
    if (!sql) return throw_msg(env, "sql must be a string");
    napi_value r; napi_create_int32(env, sqlpp_exec(conn, (const uint8_t *)sql, slen), &r);
    free(sql); return r;
}
static napi_value fn_prepare(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "prepare(conn, sql)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    size_t slen = 0; char *sql = js_to_str(env, argv[1], &slen);
    if (!sql) return throw_msg(env, "sql must be a string");
    uint64_t stmt = 0;
    int32_t rc = sqlpp_prepare(conn, (const uint8_t *)sql, slen, &stmt);
    free(sql);
    return make_code_bigint(env, rc, stmt);
}
static napi_value fn_stmt_close(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "stmtClose(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_int32(env, sqlpp_stmt_close(st), &r); return r;
}
static napi_value fn_bind_i64(napi_env env, napi_callback_info info) {
    size_t argc = 3; napi_value argv[3];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 3) return throw_msg(env, "bindI64(stmt, idx, val)");
    uint64_t st = 0; int32_t idx = 0; int64_t val = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &idx) || !js_to_i64(env, argv[2], &val)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_bind_i64(st, (uint32_t)idx, val), &r); return r;
}
static napi_value fn_bind_text(napi_env env, napi_callback_info info) {
    size_t argc = 3; napi_value argv[3];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 3) return throw_msg(env, "bindText(stmt, idx, text)");
    uint64_t st = 0; int32_t idx = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &idx)) return throw_msg(env, "bad args");
    size_t len = 0; char *s = js_to_str(env, argv[2], &len);
    if (!s) return throw_msg(env, "text must be a string");
    napi_value r; napi_create_int32(env, sqlpp_bind_text(st, (uint32_t)idx, (const uint8_t *)s, len), &r);
    free(s); return r;
}
static napi_value fn_bind_null(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "bindNull(stmt, idx)");
    uint64_t st = 0; int32_t idx = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &idx)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_bind_null(st, (uint32_t)idx), &r); return r;
}
static napi_value fn_bind_real(napi_env env, napi_callback_info info) {
    size_t argc = 3; napi_value argv[3];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 3) return throw_msg(env, "bindReal(stmt, idx, val)");
    uint64_t st = 0; int32_t idx = 0; double val = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &idx) || napi_get_value_double(env, argv[2], &val) != napi_ok) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_bind_real(st, (uint32_t)idx, val), &r); return r;
}
static napi_value fn_bind_blob(napi_env env, napi_callback_info info) {
    size_t argc = 3; napi_value argv[3];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 3) return throw_msg(env, "bindBlob(stmt, idx, buf)");
    uint64_t st = 0; int32_t idx = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &idx)) return throw_msg(env, "bad args");
    bool isbuf = false;
    if (napi_is_buffer(env, argv[2], &isbuf) != napi_ok || !isbuf) return throw_msg(env, "bindBlob expects a Buffer");
    void *data = NULL; size_t len = 0;
    if (napi_get_buffer_info(env, argv[2], &data, &len) != napi_ok) return throw_msg(env, "bad buffer");
    napi_value r; napi_create_int32(env, sqlpp_bind_blob(st, (uint32_t)idx, (const uint8_t *)data, len), &r); return r;
}
static napi_value fn_bind_count(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "bindCount(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_uint32(env, sqlpp_bind_count(st), &r); return r;
}
static napi_value fn_reset(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "reset(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_int32(env, sqlpp_reset(st), &r); return r;
}
static napi_value fn_clear_bindings(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "clearBindings(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_int32(env, sqlpp_clear_bindings(st), &r); return r;
}
static napi_value fn_step(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "step(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_int32(env, sqlpp_step(st), &r); return r;
}
static napi_value fn_column_count(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "columnCount(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    napi_value r; napi_create_uint32(env, sqlpp_column_count(st), &r); return r;
}
static napi_value fn_column_type(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnType(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_column_type(st, (uint32_t)col), &r); return r;
}
static napi_value fn_column_real(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnReal(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    napi_value r; napi_create_double(env, sqlpp_column_real(st, (uint32_t)col), &r); return r;
}
static napi_value fn_column_blob(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnBlob(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    size_t cap = 64;
    for (;;) {
        uint8_t *buf = (uint8_t *)malloc(cap);
        if (!buf) return throw_msg(env, "out of memory");
        int64_t n = sqlpp_column_blob(st, (uint32_t)col, buf, cap);
        if (n >= 0) {
            napi_value r = NULL;
            if (napi_create_buffer_copy(env, (size_t)n, buf, NULL, &r) != napi_ok) { free(buf); return NULL; }
            free(buf); return r;
        }
        free(buf);
        if (n == -1) { napi_value nul; napi_get_null(env, &nul); return nul; }
        cap = (size_t)(-n - 2);
    }
}
static napi_value fn_column_i64(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnI64(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    napi_value r; napi_create_double(env, (double)sqlpp_column_i64(st, (uint32_t)col), &r); return r;
}
static napi_value fn_column_name(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnName(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    size_t cap = 64;
    for (;;) {
        uint8_t *buf = (uint8_t *)malloc(cap);
        if (!buf) return throw_msg(env, "out of memory");
        int64_t n = sqlpp_column_name(st, (uint32_t)col, buf, cap);
        if (n >= 0) { napi_value r = make_string(env, (const char *)buf, (size_t)n); free(buf); return r; }
        free(buf);
        if (n == -1) return NULL;
        cap = (size_t)(-n - 2);
    }
}
static napi_value fn_column_text(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "columnText(stmt, col)");
    uint64_t st = 0; int32_t col = 0;
    if (!js_to_u64(env, argv[0], &st) || !js_to_i32(env, argv[1], &col)) return throw_msg(env, "bad args");
    size_t cap = 64;
    for (;;) {
        uint8_t *buf = (uint8_t *)malloc(cap);
        if (!buf) return throw_msg(env, "out of memory");
        int64_t n = sqlpp_column_text(st, (uint32_t)col, buf, cap);
        if (n >= 0) { napi_value r = make_string(env, (const char *)buf, (size_t)n); free(buf); return r; }
        free(buf);
        if (n == -1) { napi_value nul; napi_get_null(env, &nul); return nul; }
        cap = (size_t)(-n - 2);
    }
}
static napi_value fn_last_insert_rowid(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "lastInsertRowid(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_create_double(env, (double)sqlpp_last_insert_rowid(conn), &r); return r;
}
static napi_value fn_changes(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "changes(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_create_double(env, (double)sqlpp_changes(conn), &r); return r;
}
static napi_value fn_errmsg(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "errmsg(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    size_t cap = 64;
    for (;;) {
        uint8_t *buf = (uint8_t *)malloc(cap);
        int64_t n = sqlpp_errmsg(conn, buf, cap);
        if (n >= 0) { napi_value r = make_string(env, (const char *)buf, (size_t)n); free(buf); return r; }
        free(buf);
        if (n == -1) return make_string(env, "", 0);
        cap = (size_t)(-n - 2);
    }
}
static napi_value fn_stmt_errmsg(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "stmtErrmsg(stmt)");
    uint64_t st = 0; if (!js_to_u64(env, argv[0], &st)) return throw_msg(env, "bad stmt");
    size_t cap = 64;
    for (;;) {
        uint8_t *buf = (uint8_t *)malloc(cap);
        int64_t n = sqlpp_stmt_errmsg(st, buf, cap);
        if (n >= 0) { napi_value r = make_string(env, (const char *)buf, (size_t)n); free(buf); return r; }
        free(buf);
        if (n == -1) return make_string(env, "", 0);
        cap = (size_t)(-n - 2);
    }
}
static napi_value fn_tx(napi_env env, napi_callback_info info, int which) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "conn required");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    int32_t rc = which == 0 ? sqlpp_begin(conn) : (which == 1 ? sqlpp_commit(conn) : sqlpp_rollback(conn));
    napi_value r; napi_create_int32(env, rc, &r); return r;
}
static napi_value fn_begin(napi_env env, napi_callback_info info) { return fn_tx(env, info, 0); }
static napi_value fn_commit(napi_env env, napi_callback_info info) { return fn_tx(env, info, 1); }
static napi_value fn_rollback(napi_env env, napi_callback_info info) { return fn_tx(env, info, 2); }
static napi_value fn_in_transaction(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "inTransaction(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_get_boolean(env, sqlpp_in_transaction(conn) != 0, &r); return r;
}
static napi_value fn_checkpoint(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "checkpoint(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_create_int32(env, sqlpp_checkpoint(conn), &r); return r;
}
static napi_value fn_set_lane_quota(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "setLaneQuota(conn, bytes)");
    uint64_t conn = 0, bytes = 0;
    if (!js_to_u64(env, argv[0], &conn) || !js_to_u64(env, argv[1], &bytes)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_set_lane_quota(conn, bytes), &r); return r;
}
static napi_value fn_set_tx_quota(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "setTxQuotaPages(conn, pages)");
    uint64_t conn = 0, pages = 0;
    if (!js_to_u64(env, argv[0], &conn) || !js_to_u64(env, argv[1], &pages)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_set_tx_quota(conn, pages), &r); return r;
}
static napi_value fn_set_page_quota(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "setPageQuotaPages(conn, pages)");
    uint64_t conn = 0, pages = 0;
    if (!js_to_u64(env, argv[0], &conn) || !js_to_u64(env, argv[1], &pages)) return throw_msg(env, "bad args");
    napi_value r; napi_create_int32(env, sqlpp_set_page_quota(conn, pages), &r); return r;
}
static napi_value fn_lane_bytes(napi_env env, napi_callback_info info) {
    size_t argc = 1; napi_value argv[1];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 1) return throw_msg(env, "laneBytes(conn)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    napi_value r; napi_create_double(env, (double)sqlpp_lane_bytes(conn), &r); return r;
}
static napi_value fn_backup(napi_env env, napi_callback_info info) {
    size_t argc = 2; napi_value argv[2];
    if (napi_get_cb_info(env, info, &argc, argv, NULL, NULL) != napi_ok || argc < 2) return throw_msg(env, "backup(conn, path)");
    uint64_t conn = 0; if (!js_to_u64(env, argv[0], &conn)) return throw_msg(env, "bad conn");
    size_t len = 0; char *s = js_to_str(env, argv[1], &len);
    if (!s) return throw_msg(env, "path must be a string");
    napi_value r; napi_create_int32(env, sqlpp_backup(conn, (const uint8_t *)s, len), &r);
    free(s); return r;
}

#define EXPORT(name, fn) do { napi_value f; if (napi_create_function(env, name, NAPI_AUTO_LENGTH, fn, NULL, &f) != napi_ok) return NULL; if (napi_set_named_property(env, exports, name, f) != napi_ok) return NULL; } while (0)

NAPI_MODULE_INIT() {
    (void)env;
    (void)exports;
    EXPORT("abiVersion", fn_abi_version);
    EXPORT("open", fn_open);
    EXPORT("close", fn_close);
    EXPORT("exec", fn_exec);
    EXPORT("prepare", fn_prepare);
    EXPORT("stmtClose", fn_stmt_close);
    EXPORT("bindI64", fn_bind_i64);
    EXPORT("bindText", fn_bind_text);
    EXPORT("bindNull", fn_bind_null);
    EXPORT("bindReal", fn_bind_real);
    EXPORT("bindBlob", fn_bind_blob);
    EXPORT("bindCount", fn_bind_count);
    EXPORT("reset", fn_reset);
    EXPORT("clearBindings", fn_clear_bindings);
    EXPORT("step", fn_step);
    EXPORT("columnCount", fn_column_count);
    EXPORT("columnName", fn_column_name);
    EXPORT("columnType", fn_column_type);
    EXPORT("columnI64", fn_column_i64);
    EXPORT("columnReal", fn_column_real);
    EXPORT("columnBlob", fn_column_blob);
    EXPORT("columnText", fn_column_text);
    EXPORT("changes", fn_changes);
    EXPORT("lastInsertRowid", fn_last_insert_rowid);
    EXPORT("errmsg", fn_errmsg);
    EXPORT("stmtErrmsg", fn_stmt_errmsg);
    EXPORT("begin", fn_begin);
    EXPORT("commit", fn_commit);
    EXPORT("rollback", fn_rollback);
    EXPORT("inTransaction", fn_in_transaction);
    EXPORT("checkpoint", fn_checkpoint);
    EXPORT("setLaneQuota", fn_set_lane_quota);
    EXPORT("setTxQuotaPages", fn_set_tx_quota);
    EXPORT("setPageQuotaPages", fn_set_page_quota);
    EXPORT("laneBytes", fn_lane_bytes);
    EXPORT("backup", fn_backup);
    return exports;
}
