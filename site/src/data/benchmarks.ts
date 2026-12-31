export type BenchGroup = 'vs-sqlite' | 'engineering';

export interface BenchBar {
  label: string;
  value: number;
  display: string;
  own?: boolean;
}

export interface BenchPanel {
  id: string;
  label: string;
  group: BenchGroup;
  badge: string;
  title: string;
  number: string;
  unit: string;
  ratio: string;
  columns?: [string, string];
  context: string;
  bars: BenchBar[];
  metrics: [string, string, string][];
  foot: string;
  recorded: string;
  sample: string;
}

export interface Highlight {
  value: string;
  unit: string;
  label: string;
  note: string;
  bench: string;
  kind: 'vs-sqlite' | 'engineering' | 'honest';
  featured?: boolean;
  stats?: { label: string; value: string }[];
}

export const highlights: Highlight[] = [
  {
    value: '4.2–5.0',
    unit: '×',
    label: 'Multi-writer writes vs SQLite3 WAL',
    note: '16 workers × 2,000 explicit tx · NVMe single sample · 0 conflicts vs ~159M SQLite busy retries',
    bench: 'multi-writer-writes',
    kind: 'vs-sqlite',
    featured: true,
    stats: [
      { label: 'disjoint', value: '4.99×' },
      { label: 'ranges', value: '4.20×' },
      { label: 'hot leaf', value: '4.47×' },
    ],
  },
  {
    value: '5.86',
    unit: '×',
    label: 'Go stress vs SQLite3',
    note: '60 s NVMe · higher throughput and 11.6× lower p95 latency',
    bench: 'go-stress',
    kind: 'vs-sqlite',
  },
  {
    value: '8.07',
    unit: '×',
    label: 'FastAPI + k6',
    note: 'Also 4.52× Python mixed OLTP · both vs SQLite3 · 60 s NVMe',
    bench: 'fastapi-stress',
    kind: 'vs-sqlite',
  },
  {
    value: '147.6',
    unit: 'k',
    label: 'tx/s at 16 writers',
    note: '166% of one Sqlite++ writer · tmpfs scaling, not a SQLite comparison',
    bench: 'parallel-scaling',
    kind: 'engineering',
  },
  {
    value: '1.15',
    unit: '×',
    label: 'Read-heavy mixed tmpfs',
    note: 'Honest weak spot: +15% throughput, better tail latency, slower read p50',
    bench: 'mixed-tmpfs',
    kind: 'honest',
  },
];

// All numbers below are recorded runs from docs/BENCHMARKS.md. Keep the date,
// sample kind and caveat next to the number so the site never looks newer than
// the evidence behind it.
export const panels: BenchPanel[] = [
  {
    id: 'multi-writer-writes',
    label: 'Multi-writer writes',
    group: 'vs-sqlite',
    badge: 'vs SQLite3 · pure write contention',
    title: 'Multi-writer explicit writes',
    number: '4.2–5.0×',
    unit: '16 writers × 2,000 tx · local NVMe single sample',
    ratio: '788 / 668 / 698 vs 158 / 159 / 156 tx/s',
    context:
      'benchmarks/compare_sqlite3.py: 16 worker processes × 2,000 explicit transactions each (32,000 tx/phase), identical prepared UPDATE ... WHERE id = ? with bound parameters and rowcount == 1 checked. disjoint = one table per worker; ranges = disjoint row ranges in one shared table; hot leaf = one row per worker on a shared leaf page. SQLite3 3.53.4 uses WAL + synchronous=FULL + wal_autocheckpoint=0 + busy_timeout=0 with immediate busy retry.',
    bars: [
      { label: 'disjoint · Sqlite++', value: 788, display: '788 tx/s', own: true },
      { label: 'disjoint · SQLite3 WAL', value: 158, display: '158 tx/s' },
      { label: 'ranges · Sqlite++', value: 668, display: '668 tx/s', own: true },
      { label: 'ranges · SQLite3 WAL', value: 159, display: '159 tx/s' },
      { label: 'hot leaf · Sqlite++', value: 698, display: '698 tx/s', own: true },
      { label: 'hot leaf · SQLite3 WAL', value: 156, display: '156 tx/s' },
    ],
    metrics: [
      ['disjoint', '788 tx/s · 4.99×', '158 tx/s'],
      ['ranges', '668 tx/s · 4.20×', '159 tx/s'],
      ['hot leaf', '698 tx/s · 4.47×', '156 tx/s'],
      ['SQLite busy retries', '0 conflicts', '158–161M retries'],
      ['transactions', '32,000 / phase', '32,000 / phase'],
      ['workload', '16 workers × 2,000 tx', 'same SQL · WAL FULL'],
    ],
    foot: 'Single run on local encrypted-btrfs NVMe (SQLite3 3.53.4); SQLite busy counts are retry loops, not failed commits. Tmpfs is much closer: a historical paired run measured 1.4–1.7× and a later paired tmpfs run 1.02–1.10×. Reproduce: python3 benchmarks/compare_sqlite3.py --workers 16 --txns 2000 --sqlpp /tmp/sqlpp.',
    recorded: '2026-12-23',
    sample: 'single sample, local encrypted-btrfs NVMe',
  },
  {
    id: 'go-stress',
    label: 'Go stress',
    group: 'vs-sqlite',
    badge: 'vs SQLite3',
    title: 'Go direct stress',
    number: '5.86×',
    unit: 'throughput · 60 s NVMe',
    ratio: '1,706 vs 291 req/s',
    context:
      '16 writers, 3,000 client goroutines, 5,000 accounts / 1,000 products / 5,000 seed orders. 60 s window, seed 42, local encrypted-btrfs NVMe; SQLite3 uses WAL + FULL sync + BEGIN IMMEDIATE.',
    bars: [
      { label: 'Sqlite++ · Go cgo driver', value: 1706, display: '1,706 req/s', own: true },
      { label: 'SQLite3 · Go driver', value: 291, display: '291 req/s' },
    ],
    metrics: [
      ['p50 latency', '1.69 s', '7.13 s'],
      ['p95 latency', '2.40 s', '27.88 s'],
      ['p99 latency', '3.72 s', '40.56 s'],
      ['max latency', '5.18 s', '67.97 s'],
      ['retries / failures', '4,231 / 0', '6 / 0'],
    ],
    foot: 'Single paired 60 s run per engine (106,123 vs 20,255 requests); invariants exact, 0 failures. Previous runs: 2.67× and 3.00×; host spread on this noisy NVMe is ~±7–15%.',
    recorded: '2026-12-30',
    sample: 'single paired 60 s run, post-Pass 7/8',
  },
  {
    id: 'fastapi-stress',
    label: 'FastAPI + k6',
    group: 'vs-sqlite',
    badge: 'vs SQLite3',
    title: 'FastAPI + k6 mixed stress',
    number: '8.07×',
    unit: 'throughput · 60 s NVMe',
    ratio: '2,351 vs 291 req/s',
    context:
      '16 FastAPI workers, 3,000 k6 virtual users, 60 s mixed read/order/transfer traffic, 10,000 accounts seeded once. Sqlite++ uses a bounded pool of 2 connections per worker.',
    bars: [
      { label: 'Sqlite++ · FastAPI', value: 2351, display: '2,351 req/s', own: true },
      { label: 'SQLite3 · FastAPI', value: 291, display: '291 req/s' },
    ],
    metrics: [
      ['p95 latency', '2.26 s', '24.18 s'],
      ['avg latency', '1.24 s', '9.32 s'],
      ['failed checks', '0', '0'],
      ['orders created', '29,382', '4,814'],
    ],
    foot: 'Single paired 60 s run (145,045 vs 21,545 requests); balance conserved, checkpoint during traffic and backup/restore passed. Previous run recorded 5.64×. Contention stress example, not a latency SLO.',
    recorded: '2026-12-30',
    sample: 'single paired 60 s run, post-Pass 7/8',
  },
  {
    id: 'python-workload',
    label: 'Python OLTP',
    group: 'vs-sqlite',
    badge: 'vs SQLite3',
    title: 'Python mixed OLTP',
    number: '4.52×',
    unit: 'throughput · 60 s NVMe',
    ratio: '1,552 vs 343 req/s',
    context:
      '12 worker processes × 60 s, 55% reads / 45% explicit order transactions, 5,000 accounts / 1,000 products / 5,000 seed orders, seed 42. SQLite3 uses WAL FULL + BEGIN IMMEDIATE.',
    bars: [
      { label: 'Sqlite++ · Python DB-API', value: 1552, display: '1,552 req/s', own: true },
      { label: 'SQLite3 · Python', value: 343, display: '343 req/s' },
    ],
    metrics: [
      ['combined p50 / p95', '7.93 / 16.72 ms', '3.74 / 95.46 ms'],
      ['read p50 / p95', '0.45 / 16.36 ms', '0.05 / 4.31 ms'],
      ['write p50 / p95', '11.35 / 16.95 ms', '4.91 / 432.97 ms'],
      ['retries / failures', '91 / 0', '0 / 0'],
    ],
    foot: 'Single paired 60 s run (93,208 vs 20,684 requests), invariants exact. SQLite keeps lower read/combined p50; Sqlite++ completes 4.52× total work and cuts write p95 from 433 ms to 17 ms. Previous runs: 3.89× and 3.61×.',
    recorded: '2026-12-30',
    sample: 'single paired 60 s run, post-Pass 7/8',
  },
  {
    id: 'mixed-tmpfs',
    label: 'Mixed tmpfs',
    group: 'vs-sqlite',
    badge: 'vs SQLite3 · honest result',
    title: 'Read-heavy mixed OLTP + analytics',
    number: '1.15×',
    unit: 'throughput · 60 s tmpfs',
    ratio: '2,604 vs 2,266 req/s',
    context:
      'Python driver, 4 workers × 60 s, 55% point/join/correlated/grouped reads and 45% explicit transactions; 5,000 accounts / 1,000 products / 5,000 seed orders, warmup 20, seed 42, /dev/shm tmpfs.',
    bars: [
      { label: 'Sqlite++ · Python', value: 2604, display: '2,604 req/s', own: true },
      { label: 'SQLite3 WAL · Python', value: 2266, display: '2,266 req/s' },
    ],
    metrics: [
      ['read p50 / p95', '0.12 / 15.12 ms', '0.02 / 19.53 ms'],
      ['write p50 / p95', '0.19 / 0.40 ms', '0.05 / 0.35 ms'],
      ['max latency', '29.4 ms', '66.3 ms'],
      ['retries / failures', '23 / 0', '0 / 0'],
    ],
    foot: 'Single paired 60 s run, 75,353 vs 66,242 orders. Honest weak spot: only +15% throughput and SQLite has lower read/write p50; Sqlite++ wins on max tail here. Host variance is significant.',
    recorded: '2026-12-30',
    sample: 'single paired 60 s run, Pass 7 phase 2',
  },
  {
    id: 'parallel-scaling',
    label: 'Multi-writer scaling',
    group: 'engineering',
    badge: 'Sqlite++ scaling · vs 1 own writer',
    title: 'Multi-writer scaling',
    number: '1.66×',
    unit: '16 writers vs 1 Sqlite++ writer · tmpfs',
    ratio: '147.6k vs 89.0k tx/s',
    context:
      'Same-engine scaling check (not SQLite): 12-core host, /tmp tmpfs, median-of-3 --bench-scaling 2000 with disjoint tables and explicit Snapshot transactions. 16 writers reach 166% of one writer.',
    bars: [
      { label: '16 Sqlite++ writers', value: 147575, display: '147.6k tx/s', own: true },
      { label: '1 Sqlite++ writer', value: 89011, display: '89.0k tx/s' },
      { label: '16 writers · Phase 1', value: 70411, display: '70.4k tx/s' },
    ],
    metrics: [
      ['16w vs 1w', '147,575 tx/s / 166%', '89,011 tx/s / 100%'],
      ['profile critical section', '4 µs', '12 µs (Phase 1)'],
      ['--bench-writers disjoint', '145,850 tx/s', '49,294 tx/s (Phase 1)'],
      ['mw2 mixed writers / readers', '44,734 tx/s / 544k sel/s', '21,382 tx/s / 253k sel/s'],
    ],
    foot: 'Same-engine comparison; NVMe scaling is lower (~1.5k tx/s, fsync-bound) and publish critical is 77 µs there. Phase 2 shortened the publish hull; read/durability details and raw runs are in BENCHMARKS.md.',
    recorded: '2026-12-30',
    sample: 'median-of-3, tmpfs',
  },
  {
    id: 'pass9-hot',
    label: 'Hot-key transfers',
    group: 'engineering',
    badge: 'Sqlite++ engineering · vs earlier baseline',
    title: 'Commutative hot-key transfers',
    number: '4.85×',
    unit: 'commit throughput vs pre-Pass-9 Sqlite++',
    ratio: '101.5k vs 20.9k commits / 3 s',
    columns: ['Pass 9', 'Earlier baseline'],
    context:
      'Same-engine feature comparison: 8 workers transferring between one hot account pair (2 accounts, 8×3 s, kill-every 0), median-of-3. Pass 9 merges same-key additive balance/stock deltas and disjoint rows.',
    bars: [
      { label: 'Pass 9 · commits / 3 s', value: 101533, display: '101.5k commits', own: true },
      { label: 'Earlier baseline · commits / 3 s', value: 20936, display: '20.9k commits' },
    ],
    metrics: [
      ['hot-transfer conflicts', '0', '17,122'],
      ['delta conflicts / attempts', '0 / 32,000', '71,241 / 103,241'],
      ['delta p99 tx latency', '8.3 ms', '15.7 ms'],
      ['balance sum / min', '2,000 / ≥0', '2,000 / ≥0'],
    ],
    foot: 'Not a SQLite comparison — it measures the gain from commutative merge-on-conflict inside Sqlite++. Non-additive updates, complex CHECK constraints, removals and Serializable transactions still conflict.',
    recorded: '2026-12-30',
    sample: 'median-of-3, tmpfs',
  },
  {
    id: 'windows-wait',
    label: 'Windows events',
    group: 'engineering',
    badge: 'Windows CI · single sample',
    title: 'Event-driven Windows lock waits',
    number: '2.08×',
    unit: 'cross-process queue tx/s · CI single sample',
    ratio: '633 vs 305 tx/s',
    columns: ['After Pass 17', 'Before'],
    context:
      'Same-engine comparison on windows-latest CI: cross-process mw_probe queue, 4 workers × 40 txns × 4. Pass 17 replaces timed Sleep polling with named auto-reset events for lock release and group-sync wakeups.',
    bars: [
      { label: 'event wakeups (Pass 17)', value: 633, display: '633 tx/s', own: true },
      { label: 'timed polling (Pass 16)', value: 305, display: '305 tx/s' },
    ],
    metrics: [
      ['queue tx/s', '633', '305'],
      ['conflicts/tx', '0.07', '0.01'],
      ['verdict', 'PASS / exact rows', 'PASS / exact rows'],
      ['Linux futex path', 'unchanged', 'unchanged'],
    ],
    foot: 'Single hosted windows-latest CI sample; noisy and short. Structural win: immediate event wakeup instead of fixed timeout polling. Windows x64 now runs core, CLI, C ABI, Python, Node and Go CI suites.',
    recorded: '2026-12-31',
    sample: 'single CI sample, 4×40×4 queue probe',
  },
];
