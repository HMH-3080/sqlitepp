# Sqlite++ web samples (FastAPI + Express) + k6 load tests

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

`loadtest.py`:
1. starts the app with 2 worker processes on a fresh shared DB seeded with 16 accounts (balance 1,000,000 each),
2. checks `/health` and initial `/admin/summary`,
3. runs `examples/web/k6/<app>.js` (mixed reads + order inserts + transfers, teardown verifies balance conservation),
4. calls `/admin/checkpoint` while k6 traffic is in flight,
5. verifies final balance conservation + account count,
6. runs a clean checkpoint + binary `/admin/backup`,
7. copies backup main+sum to a fresh path and verifies the restored DB through the Python driver.

### k6 scripts

`examples/web/k6/fastapi.js` and `express.js` accept env vars:
`BASE_URL`, `VUS` (default 16), `DURATION` (`5s`), `ACCOUNTS` (`16`).
They mix `GET /accounts/{id}`, `GET /users/{id}`, `POST /orders`, and
`POST /transfer` with unique order ids per run; teardown asserts total balance
is unchanged.

## Notes/limits

- `/admin/backup` returns `503` when an active transaction prevents a complete
  binary backup (checkpoint itself can run online while readers/writers are active,
  but binary main-file copy needs all transactions finished). The load-test runner
  calls backup after k6 stops.
- Seed startup handles concurrent uvicorn workers idempotently; use a fresh DB per
  load-test run (the runner does).
- SQLite++ SQL subset is still limited (no views/CTE/REAL/BLOB/expressions yet),
  so the samples use simple columns + explicit balance arithmetic in app code.
