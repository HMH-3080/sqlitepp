# Sqlite++ web samples (FastAPI + Express) + ordinary SQLite comparison + k6 load tests

These samples exercise the Python DB-API driver and Node N-API driver end-to-end
against a shared Sqlite++ database with multiple worker processes.

## Prerequisites

```sh
# native C library + Node addon
blood build sqlpp --emit cdylib -o /tmp/libsqlpp.so
SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh

# Python driver deps (use a venv)
python3 -m venv /tmp/sqlpp-web-venv
/tmp/sqlpp-web-venv/bin/pip install -r examples/web/fastapi/requirements.txt

# Node dependency
(cd examples/web/express && npm install)
```

`k6` is used for load tests (v2.x). If k6 is not installed, install it or pass
`K6=/path/to/k6` / `--k6`.

## Run a sample

```sh
# FastAPI (2 uvicorn workers, shared DB, seeded accounts)
cd examples/web/fastapi
PYTHONPATH=../../../python SQLPP_LIBRARY=/tmp/libsqlpp.so \
SQLPP_DB_PATH=/tmp/sqlpp_web_fastapi.db SQLPP_SEED_COUNT=16 \
/tmp/sqlpp-web-venv/bin/uvicorn app:app --host 127.0.0.1 --port 18081 --workers 2
```

```sh
# Express (2 cluster workers)
cd examples/web/express
SQLPP_LIBRARY=/tmp/libsqlpp.so SQLPP_DB_PATH=/tmp/sqlpp_web_express.db \
SQLPP_SEED_COUNT=16 PORT=18082 WEB_CONCURRENCY=2 node app.js
```

Both apps expose the same API:
`GET /health`, `POST/GET/DELETE /users`, `POST/GET/DELETE /orders`,
`POST/GET /accounts`, `POST /transfer` (atomic, retry on conflict),
`GET /admin/summary`, `POST /admin/checkpoint`, `POST /admin/backup`.

## One-command smoke + k6 load test

```sh
# FastAPI
python3 examples/web/loadtest.py --app fastapi \
  --python /tmp/sqlpp-web-venv/bin/python --vus 16 --duration 5s --workers 2

# Express
python3 examples/web/loadtest.py --app express --vus 16 --duration 5s --workers 2
```

`--dir /path/on/disk` moves temporary DB/backup/log files off `/tmp` (e.g. to an NVMe mount for real-disk measurements; default `/tmp`).

`loadtest.py`:
1. starts the app with 2 worker processes on a fresh shared DB seeded with 16 accounts (balance 1,000,000 each),
2. checks `/health` and initial `/admin/summary`,
3. runs `examples/web/k6/<app>.js` (mixed reads + order inserts + transfers, teardown verifies balance conservation),
4. calls `/admin/checkpoint` while k6 traffic is in flight,
5. verifies final balance conservation + account count,
6. runs a clean checkpoint + binary `/admin/backup`,
7. copies backup main+sum to a fresh path and verifies the restored DB through the Python driver.

## Equivalent ordinary SQLite apps (for production comparison)

`examples/web/fastapi_sqlite/` and `examples/web/express_sqlite/` implement the
same API with Python stdlib `sqlite3` and Node built-in `node:sqlite`
(WAL, `synchronous=FULL`, `busy_timeout=5000`, `BEGIN IMMEDIATE`). Run the same
k6 load test and consistency/backup checks:

```sh
python3 examples/web/loadtest.py --app fastapi-sqlite \
  --python /tmp/sqlpp-web-venv/bin/python --vus 16 --duration 5s --workers 2
python3 examples/web/loadtest.py --app express-sqlite --vus 16 --duration 5s --workers 2
```

`express_sqlite` reuses `express` from `examples/web/express/node_modules` via `NODE_PATH` set by `loadtest.py` (install there) or you can `npm install` inside `express_sqlite`. `node:sqlite` requires a
recent Node (tested on Node 26).

### Recorded comparison (16 VUs × 5s, 2 workers, tmpfs)

| stack | Sqlite++ req/s | SQLite3 req/s | Sqlite++ / SQLite | Sqlite++ p95 | SQLite3 p95 | failed checks |
|---|---:|---:|---:|---:|---:|---:|
| FastAPI 2 workers | 1,907 | **2,296** | 0.83× | 16.05 ms | **13.40 ms** | 0 / 9,600 vs 0 / 11,534 |
| Express 2 workers | 2,674 | **6,373** | 0.42× | 13.05 ms | **5.94 ms** | 0 / 13,470 vs 0 / 31,907 |

All runs conserved balance (16,000,000), checkpointed during traffic, and passed
backup/restore verification.

### Higher-concurrency comparison (8 workers × 32 VUs × 5s, tmpfs)

At 2 workers SQLite wins simple CRUD/tiny-transfer traffic (mature C driver).
Increasing app workers to 8 flips the result toward Sqlite++'s multi-writer engine:

| workload | stack | Sqlite++ req/s | SQLite3 req/s | ratio | Sqlite++ p95 | SQLite3 p95 |
|---|---|---:|---:|---:|---:|---:|
| mixed, 16 accounts | FastAPI 8w | **3,739** | 3,115 | **1.20×** | 20.30 ms | 35.62 ms |
| mixed, 16 accounts | Express 8w | **9,075** | 6,993 | **1.30×** | 7.37 ms | 14.37 ms |
| transfers only, 256 accounts | FastAPI 8w | **3,333** | 1,577 | **2.11×** | 20.17 ms | 83.72 ms |
| transfers only, 256 accounts | Express 8w | **5,850** | 4,083 | **1.43×** | 10.78 ms | 27.50 ms |

Reproduce:

```sh
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
python3 examples/web/loadtest.py --app fastapi-sqlite --python /tmp/sqlpp-web-venv/bin/python \
  --workers 8 --vus 32 --duration 5s --mix mixed --accounts 16
# write-heavy: add --mix transfers --accounts 256 (and express/express-sqlite)
```

All 8 goes: 0 HTTP failures, balance conserved, checkpoint during traffic Done,
backup/restore PASS. See `../../docs/BENCHMARKS.md` for full caveats.

### Strong stress test: 16 app workers × 3,000 virtual clients (local NVMe)

Same Express schema/API, pre-seeded once by `loadtest.py` (3,000 users +
3,000 accounts for the historical Express 5 s run; **10,000** for the latest
FastAPI 60 s run), 16 cluster/uvicorn workers (`WORKERS` cap raised to 32), k6
3,000 VUs (5 s Express / 60 s FastAPI), `--mix mixed` (reads + orders +
transfers), temp DB under an encrypted btrfs NVMe directory (`--dir`). SQLite3
app uses WAL/FULL/`busy_timeout=5000`/`BEGIN IMMEDIATE`. Latest Express run
verified balance conservation `3,000,000,000`; latest FastAPI run verified
`10,000,000,000`; both checkpointed during traffic and passed binary backup +
restore.

| stack (16 workers × 3,000 VUs × 5 s Express; 60 s FastAPI, mixed, NVMe) | Sqlite++ | SQLite3 | ratio |
|---|---:|---:|---:|
| Express requests | **13,199** | 5,225 | **2.53×** |
| Express req/s | **2,028** | 601 | **3.38×** |
| Express failed checks | **0** (0.00%) | 12 (0.22%) | — |
| Express avg / p95 / max | **1.15 s / 5.16 s / 6.13 s** | 3.33 s / 5.97 s / 8.34 s | avg 2.90× lower |
| Express orders created | **2,637** | 1,042 | 2.53× |
| FastAPI requests (latest 2026-12-30 60 s run) | **145,045** | 21,545 | **6.73×** |
| FastAPI req/s | **2,351** | 291 | **8.07×** |
| FastAPI failed checks | **0** (0.00%) | 0 (0.00%) | — |
| FastAPI avg / p95 / max | **1.24 s / 2.26 s / 4.74 s** | 9.32 s / 24.18 s / 48.37 s | avg 7.5× / p95 10.7× / max 10.2× lower |
| FastAPI orders created | **29,382** | 4,814 | **6.10×** |
| balance/checkpoint/backup | PASS | PASS | — |

FastAPI Sqlite++ result is after removing the global `threading.RLock` and using
a per-worker connection pool (`SQLPP_CONN_POOL`, default 2; uvicorn 16 workers ×
2 = 32 writers). Latest 60 s run (2026-12-30, post-Pass-7/8) with 10,000 accounts measured
**145,045 requests / 2,351 req/s vs 21,545 / 291 req/s** (8.07×; avg/p95/max
1.24/2.26/4.74 s vs 9.32/24.18/48.37 s), 0 failed checks, balance conserved,
checkpoint during load and backup/restore PASS; previous 2026-12-28 run was
1,580 vs 280 (5.64×). Express rows above are the earlier 5 s recorded run with
3,000 accounts.
Both stacks crossed the k6 p95<1.5s threshold because 3,000 VUs saturate the
local 12-core host; this is a contention/soak stress example, not a latency SLO
benchmark. Reproduce:

```sh
mkdir -p /path/on/SSD/sqlpp-web
SQLPP_LIBRARY=/tmp/libsqlpp.so SQLPP_LANE_QUOTA=8388608 \
python3 examples/web/loadtest.py --app express --workers 16 --vus 3000 --duration 5s \
  --accounts 3000 --mix mixed --dir /path/on/SSD/sqlpp-web
python3 examples/web/loadtest.py --app express-sqlite --workers 16 --vus 3000 --duration 5s \
  --accounts 3000 --mix mixed --dir /path/on/SSD/sqlpp-web
python3 examples/web/loadtest.py --app fastapi --python /tmp/sqlpp-web-venv/bin/python \
  --workers 16 --vus 3000 --duration 60s --accounts 10000 --mix mixed --dir /path/on/SSD/sqlpp-web
python3 examples/web/loadtest.py --app fastapi-sqlite --python /tmp/sqlpp-web-venv/bin/python \
  --workers 16 --vus 3000 --duration 60s --accounts 10000 --mix mixed --dir /path/on/SSD/sqlpp-web
```

### k6 scripts

`examples/web/k6/fastapi.js` and `express.js` accept env vars:
`BASE_URL`, `VUS` (default 16), `DURATION` (`5s`), `ACCOUNTS` (`16`).
They mix `GET /accounts/{id}`, `GET /users/{id}`, `POST /orders`, and
`POST /transfer` with unique order ids per run; teardown asserts total balance
is unchanged.

## Notes/limits

- `/admin/backup` now streams a pinned snapshot and works while other connections
  are active (the sample runner still calls backup after k6 stops for a clean
  consistency check). Checkpoint itself runs online too.
- Seed startup handles concurrent uvicorn workers idempotently; use a fresh DB per
  load-test run (the runner does).
- SQLite++ SQL subset is still limited (no views/CTE/REAL/BLOB/expressions yet),
  so the samples use simple columns + explicit balance arithmetic in app code.
