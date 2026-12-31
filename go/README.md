# Sqlite++ Go driver (cgo)

The package lives in `go/sqlpp` (module `sqlpp`). It links the stateful C ABI.

Build the native library first:

```sh
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
cd go/sqlpp
CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go test ./...
```

**Windows x64:** cgo requires a MinGW-w64 GCC toolchain on `PATH` (the Clang
release archive used for Blood is MSVC-targeted and cannot consume Go's GNU
linker response scripts). Build `libsqlpp.dll` and `libsqlpp.lib`, then link
the MSVC import library explicitly or generate a GNU import library with
`dlltool`/`gendef`:

```powershell
blood build sqlpp --emit cdylib -o $env:TEMP\libsqlpp.dll
$env:CC = "gcc"
$env:CGO_ENABLED = "1"
$env:CGO_CFLAGS = "-I$((Resolve-Path include).Path -replace '\\','/')"
$env:CGO_LDFLAGS = "-L$($env:TEMP -replace '\\','/') -l:libsqlpp.lib"
cd go/sqlpp
go test ./...
```

Usage:

```go
package main

import (
    "fmt"
    "sqlpp"
)

func main() {
    db, err := sqlpp.Open("/tmp/app.db") // shared by default
    if err != nil { panic(err) }
    defer db.Close()
    if _, err := db.Exec("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)"); err != nil { panic(err) }
    if _, err := db.Run("INSERT INTO users VALUES (?, ?)", 1, "alice"); err != nil { panic(err) }
    rows, err := db.Query("SELECT id, name FROM users WHERE id = ?", 1)
    if err != nil { panic(err) }
    for rows.Next() {
        var id int64
        var name any
        if err := rows.Scan(&id, &name); err != nil { panic(err) }
        fmt.Println(id, name)
    }
}
```

API summary:
- `Open(path, ...Option)` with `Shared(bool)` and `LaneQuota(uint64)`; `Close`.
- `Exec(script)`, `Run(sql, args...)`, `Query(sql, args...)`, `QueryInt64`, `Changes`, `LastInsertRowid`.
- `Prepare(sql)` -> `Stmt` with `BindCount`, `Bind`, `BindAll`, `Reset`, `ClearBindings`, `Exec`, `Query`, `Close`.
- `Rows` (fully materialized): `Columns`, `Next`, `Row`, `Scan`, `Close`, `Err`.
- `Begin`, `Commit`, `Rollback`, `InTransaction`, `Checkpoint`, `SetLaneQuota`, `LaneBytes`, `Backup`.
- `Error{Code, Message}` with `ErrorCode(err)`; constants `Code*`, `Type*`.

Type adapters: `time.Time` binds as canonical UTC timestamp text and scans back from TEXT timestamps; UUID/DECIMAL/JSON/DATE/TIME pass through as canonical strings. Limits: rows are materialized; `REAL` (`float64`) and `BLOB` (`[]byte`) are supported; one connection serializes calls via mutex (safe for goroutines, but concurrent transactions should use separate `Conn`s).
