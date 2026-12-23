# k6 load tests

Both scripts are simple mixed workloads (reads + order writes + transfers)
with balance-conservation check in teardown.

```sh
# FastAPI (port 18081 by default)
BASE_URL=http://127.0.0.1:18081 VUS=16 DURATION=5s ACCOUNTS=16 \
  k6 run -e BASE_URL=$BASE_URL -e VUS=16 -e DURATION=5s -e ACCOUNTS=16 examples/web/k6/fastapi.js

# Express (port 18082 by default)
k6 run -e BASE_URL=http://127.0.0.1:18082 -e VUS=16 -e DURATION=5s -e ACCOUNTS=16 examples/web/k6/express.js
```
