# Sqlite++ Roadmap — الطريق إلى v1.0

**آخر تحديث:** بعد M5a/M5b (`fa27e9a`) — **99 tests passing**، `blood check` ok، `blood lint *.blood` 0 findings.

## الهدف
قاعدة بيانات **embedded محلية على سيرفر واحد** (single-node) بمعمارية optimistic multi-writer، تحل مشاكل SQLite WAL في الكتابة المتزامنة، مع API/Drivers مريحة وSQL كافي لتطبيقات الويب، وموثوقية على قرص حقيقي.

## خارج النطاق (غير مستهدف في v1.0)
- Multi-node / distributed / sharding / replication cluster.
- مطابقة ملف SQLite بالبايت (byte-for-byte).
- Network server protocol (ممكن لاحقًا كطبقة local daemon اختيارية فوق نفس الـ Engine).
- تغطية SQL كاملة 100% مطابقة لـ SQLite (نستهدف subset قوي + feature matrix موثقة).

## ما تم إنجازه حتى الآن
- **M1–M4zk:** page store/WAL v2، snapshot isolation، optimistic multi-writer، B+tree/SQL/CLI، indexes/joins/aggregates، prepared statements، page cache، checksums، crash/fault tests، model checks، C ABI one-shot، shared locking/snapshots/WAL index/allocator.
- **M4zl:** lane-staged shared commits + process-shared spin/futex lock (`<path>-shm`).
- **M4zm:** per-engine append-only lane files (`<path>-lane-<id>`) بدون سقف 16 MiB.
- **M4zn:** online incremental checkpoint حسب أقدم snapshot (`horizon`) + WAL compaction/rename + snapshot-epoch GC + lane quota/auto-checkpoint.
- **M5a:** lane payload CRC-32، `<path>-meta` fallback للـ SimFs، incremental checkpoint fault sweep + crash recovery، dead-owner shm lock test، model check لـ online checkpoint.
- **M5b:** `SQLPP_BENCH_DIR` للـ real-disk benchmarks؛ أول قياس real-disk أظهر إن fsync/group commit هو عنق الأداء التالي.

---

# المراحل المتبقية بالترتيب

## المرحلة 1 — M5c: Real-Disk Performance & Durability Closure
**السبب:** tmpfs numbers لا تنتقل للقرص الحقيقي؛ كل commit حاليًا فيه lane fsync + serialized WAL fsync.

### العمل
1. **Group commit / batched durability**
   - دمج sync لعدة writers/commits أو تقليل عدد fsyncs بدون كسر durability.
   - سياسات sync واضحة: `FULL` (default) / `NORMAL`/async اختيارية وموثقة.
2. **Real-disk benchmark suite**
   - btrfs/ext4/NVMe/SSD.
   - single-writer وmulti-writer، أحمال short/heavy/app RMW.
   - قياس tx/s، p50/p95/p99 latency، disk size، RSS، fsync cost.
3. **Durability matrix على القرص الحقيقي**
   - مراجعة fsync/rename/dir sync لكل الملفات: `main`, `-wal`, `-lanes`, `-idx`, `-sum`, `-meta`, `-shm`.
   - توثيق semantics: إمتى الـ commit مضمون بعد crash.
4. **Soak/concurrency**
   - 16–32 processes mixed reads/writes/checkpoint/GC/quota + kill/crash عشوائي.

### Acceptance
- Real-disk benchmarks منشورة ومقارنة SQLite.
- Single-writer قريب من SQLite، multi-writer يكسب SQLite WAL.
- 0 committed data loss في fault/crash/soak.

---

## المرحلة 2 — M6: Embedding API + Drivers + Sample Web App
**السبب:** القيمة الفعلية لتطبيقات الويب تبدأ لما التطبيق يقدر يستخدمها بسهولة.

### M6a: Stateful C API
- `sqlpp_open/close`
- `prepare/bind/step/reset/finalize`
- Transactions: auto-commit / explicit / rollback
- Types: INTEGER/REAL/TEXT/BLOB/NULL + column names/types
- `changes` + `last_insert_rowid`
- Error codes: SQL / CONFLICT-BUSY / CORRUPT / IO / QUOTA / STALE
- Conflict retry helper + transaction retry
- Config: lane quota، sync mode، checkpoint policy
- Backup/checkpoint APIs
- Concurrency model موثق: اتصال لكل thread أو mutex داخلي + connection pool
- ABI versioning + stable headers

### M6b: Python Driver
- DB-API 2.0 أولًا (أهم driver لتطبيقات الويب).
- Threading/connection pooling/retry/transactions/errors.
- Tests + packaging.
- SQLAlchemy dialect كخطوة لاحقة بعد M7.

### M6c: Node + Go Drivers
- Node N-API/FFI wrapper.
- Go cgo wrapper.
- اختبارات + أمثلة.

### M6d: Sample Web App
- تطبيق FastAPI/Express بسيط: CRUD + concurrent writers + retries + backup/checkpoint.
- HTTP load test + مراقبة DB.

### Acceptance
- تطبيق ويب تجريبي شغال تحت حمل.
- Drivers مختبرة، الـ ABI مستقر، مفيش leaks/errors.

---

## المرحلة 3 — M7: SQL Core + Planner + Conformance
**السبب:** توسيع SQL بناءً على احتياجات التطبيقات/ORMs الحقيقية بعد M6.

### M7a: SQL Language Expansion
- Expressions: arithmetic، parentheses، CASE، CAST، COALESCE/NULLIF، scalar funcs (lower/upper/length/substr/trim/abs/round/...)
- Boolean: OR/NOT، IN/NOT IN، BETWEEN، LIKE + ESCAPE
- Placeholders في LIMIT/OFFSET/LIKE/DDL
- Joins: RIGHT/FULL، USING، comma joins، `alias.*`
- Subqueries: scalar + correlated + EXISTS/IN correlated
- Views، CTE/WITH، UNION/INTERSECT/EXCEPT
- DML/DDL: `IF EXISTS`، DEFAULT، AUTOINCREMENT، composite PK/UNIQUE، CHECK، UPSERT/ON CONFLICT، INSERT ... SELECT، RETURNING (لو محتاجها ORMs)
- REAL/BLOB/NULL/affinity/collation semantics
- ORDER BY expressions/ordinals، HAVING expressions، SAVEPOINT

### M7b: Planner & Indexes
- Cost model بسيط + selectivity
- Index usage: OR/IN/BETWEEN/LIKE prefix، composite leftmost prefix + ranges
- ORDER BY index، join index pushdown
- Aggregate/GROUP BY optimization
- `EXPLAIN QUERY PLAN` + planner stats

### M7c: Conformance
- Differential fuzz واسع ضد SQLite3 (SELECT/DML/DDL)
- SQL feature matrix + documented differences
- ORM smoke tests (SQLAlchemy/Prisma-like queries)
- Regression suite لكل feature

### Acceptance
- SQL كفاية لتطبيقات الويب/ORMs الأساسية.
- Differential/fuzz أخضر، مفيش silent wrong results، الفروقات موثقة.

---

## المرحلة 4 — M8: Engine Scaling, Caches, Limits & Portability
**السبب:** ضمان الاستقرار والاستخدام طويل الأمد قبل RC.

### M8a: Performance
- Persistent page cache + schema/catalog cache + prepared plan cache
- Prepared execution بدون AST clone/bind كل مرة
- لو profiling يطلب: lock-free begin/snapshot registration، شاردينج أقفال، group commit إضافي
- مراجعة checkpoint consolidation cost (segments/refcount لو بقت غالية)

### M8b: Resource Limits & Maintenance
- Configurable quotas: lanes، WAL، DB size، tx size، active snapshots (>64 dynamic/backpressure)
- Auto-checkpoint على أساس lane + WAL + lag
- Orphan/temp cleanup عند open
- Background/periodic maintenance
- Error codes واضحة عند الضغط (QUOTA / TOO_MANY_SNAPSHOTS)

### M8c: Portability
- macOS/Windows fallback للـ shm lock (Linux futex حاليًا)
- إزالة الاعتماد على `/proc` في PID liveness
- Builds: staticlib/dylib/cdylib + docs
- Linux هو الأساس، والباقي fallback واضح

### Acceptance
- استخدام مستقر تحت traffic مستمر، disk size bounded.
- 32–64 processes soak.
- Portability basics موثقة.

---

## المرحلة 5 — M9: Hardening, CI, Observability & Release

### M9a: CI + QA
- CI: blood check/lint/test، C API build، drivers tests، sample app، benchmark regression gates.
- Model check موسّع للـ online checkpoint/GC/quota/crash.
- Fuzz: SQL differential + process kill + corruption لكل sidecars + long soak.

### M9b: Observability & Tooling
- `Engine/Db.stats`: txids، base/last، WAL/lane bytes، GC pending، active snapshots/epochs، checkpoint lag، conflicts/retries، cache hits، latencies.
- CLI `.stats`، `.integrity_check`، `.vacuum`، `.import/.output`، history/completion، `EXPLAIN`.
- Logging وأخطاء واضحة.

### M9c: Docs, Versioning, Security
- On-disk format spec + versioning/migration rules.
- Backup/restore consistency docs + integrity checks.
- Security: file permissions، resource limits، untrusted SQL، no network surface.
- Known limitations صريحة.
- Release checklist + changelog.

### M9d: Release
- `v0.9.0-rc` → soak + sample app اختبار → إصلاحات → `v1.0.0`.

---

# Release Gates لـ v1.0
- **Durability:** crash/fault matrix أخضر، semantics موثقة، 0 committed data loss.
- **Real disk:** تقارير benchmarks منشورة؛ single-writer معقول، multi-writer يغلب SQLite WAL، مفيش stalls/timeouts.
- **API:** Stateful C API stable + Python/Node/Go + sample web app.
- **SQL:** ORM-core queries + differential fuzz + documented feature matrix.
- **Resources:** quotas/GC/auto-checkpoint/bounded disk تحت traffic مستمر.
- **Quality:** CI green، lint 0، tests/soak/fuzz/model checks، portability docs.
- **Honesty:** limitations واضحة: single-node، مش byte-compatible SQLite، مش full SQLite SQL، مفيش distributed.

---

# ترتيب التنفيذ المختصر
1. **M5c** — Group commit + real-disk durability/perf
2. **M6** — Stateful C API → Python → Node/Go → sample web app
3. **M7** — SQL core → planner → differential conformance
4. **M8** — Caches/lock-free/limits/portability
5. **M9** — CI/observability/docs → RC → v1.0

**الخطوة العملية التالية فورًا:** M5c — group commit وreal-disk benchmarks.
