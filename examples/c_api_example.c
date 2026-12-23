/* Minimal C use of the embedded Sqlite++ cdylib:
   blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o libsqlpp.so
   cc -Iinclude examples/c_api_example.c -L. -lsqlpp -Wl,-rpath,. -o c_api_example
*/
#include "sqlpp.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

static int run_query(const char *db, const char *sql, char *buf, size_t cap) {
    int64_t n = sqlpp_query((const uint8_t *)db, strlen(db),
                            (const uint8_t *)sql, strlen(sql),
                            (uint8_t *)buf, cap);
    if (n >= 0) { buf[n] = 0; return 0; }
    if (n < -1) {
        size_t need = (size_t)(-n - 2);
        char *big = malloc(need + 1);
        int64_t m = sqlpp_query((const uint8_t *)db, strlen(db),
                                (const uint8_t *)sql, strlen(sql),
                                (uint8_t *)big, need);
        if (m < 0) { free(big); return 1; }
        big[m] = 0;
        snprintf(buf, cap, "%s", big);
        free(big);
        return 0;
    }
    return 1;
}

int main(void) {
    const char *db = "/tmp/sqlpp-c-api-example.db";
    remove(db);
    char out[128];
    int rc = run_query(db,
        "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT); "
        "INSERT INTO t VALUES (1, 'a'), (2, 'b'); "
        "SELECT id, v FROM t ORDER BY id;", out, sizeof(out));
    if (rc != 0) { puts("sqlpp_query failed"); return 1; }
    printf("%s", out);
    return strcmp(out, "id\tv\n1\ta\n2\tb\n") == 0 ? 0 : 2;
}
