export const release = {
  version: '0.1.0',
  tag: 'v0.1.0',
  date: '2026-12-31',
  repo: 'https://github.com/HMH-3080/sqlitepp',
  releaseUrl: 'https://github.com/HMH-3080/sqlitepp/releases/tag/v0.1.0',
  rcUrl: 'https://github.com/HMH-3080/sqlitepp/releases/tag/v0.1.0-rc.1',
  downloadBase: 'https://github.com/HMH-3080/sqlitepp/releases/download/v0.1.0',
  changelogUrl: 'https://github.com/HMH-3080/sqlitepp/blob/main/CHANGELOG.md',
  conformanceUrl: 'https://github.com/HMH-3080/sqlitepp/blob/main/docs/SQL_CONFORMANCE.md',
  benchmarksUrl: 'https://github.com/HMH-3080/sqlitepp/blob/main/docs/BENCHMARKS.md',
  siteUrl: 'https://hmh-3080.github.io/sqlitepp/',
};

export interface ReleaseAsset {
  id: string;
  os: string;
  ext: string;
  title: string;
  file: string;
  desc: string;
  cta: string;
  href: string;
  featured?: boolean;
}

const assetUrl = (file: string) => `${release.downloadBase}/${file}`;

export const assets: ReleaseAsset[] = [
  {
    id: 'linux-core',
    os: 'linux x86_64',
    ext: 'tar.gz',
    title: 'CLI + C library',
    file: 'sqlpp-0.1.0-linux-x86_64.tar.gz',
    desc: 'bin/sqlpp, lib/libsqlpp.so, include/sqlpp.h, C ABI examples and docs.',
    cta: 'get the tarball',
    href: assetUrl('sqlpp-0.1.0-linux-x86_64.tar.gz'),
    featured: true,
  },
  {
    id: 'windows-core',
    os: 'windows x64',
    ext: 'zip',
    title: 'CLI + DLL + import lib',
    file: 'sqlpp-0.1.0-windows-x86_64.zip',
    desc: 'bin/sqlpp.exe, libsqlpp.dll, libsqlpp.lib, header, C ABI examples and docs.',
    cta: 'get the zip',
    href: assetUrl('sqlpp-0.1.0-windows-x86_64.zip'),
    featured: true,
  },
  {
    id: 'linux-wheel',
    os: 'linux x86_64',
    ext: 'whl',
    title: 'Python DB-API wheel',
    file: 'sqlpp-0.1.0-py3-none-linux_x86_64.whl',
    desc: 'pip-installable DB-API 2.0 driver with libsqlpp.so bundled inside sqlpp/.',
    cta: 'get the wheel',
    href: assetUrl('sqlpp-0.1.0-py3-none-linux_x86_64.whl'),
  },
  {
    id: 'windows-wheel',
    os: 'windows x64',
    ext: 'whl',
    title: 'Python DB-API wheel',
    file: 'sqlpp-0.1.0-py3-none-win_amd64.whl',
    desc: 'pip-installable DB-API 2.0 driver with libsqlpp.dll bundled inside sqlpp/.',
    cta: 'get the wheel',
    href: assetUrl('sqlpp-0.1.0-py3-none-win_amd64.whl'),
  },
];

export const checksumsUrl = `${release.downloadBase}/SHA256SUMS`;

export const releaseHighlights = [
  {
    value: '4.2–5.0',
    unit: '×',
    title: 'multi-writer writes vs SQLite3 WAL',
    note: '16 workers × 2,000 explicit tx on local NVMe single sample; tmpfs is closer (1.4–1.7×).',
    href: `${release.siteUrl}#benchmarks`,
  },
  {
    value: '175',
    unit: '+',
    title: 'Blood tests, 45 driver tests',
    note: '126 differential SQL statements × 8 seeds, 3 consecutive full verification cycles.',
    href: `${release.siteUrl}#inside`,
  },
  {
    value: '5',
    unit: 'types',
    title: 'strict types beyond SQLite3',
    note: 'BOOLEAN, UUID, DATE/TIME/TIMESTAMP, JSON and exact DECIMAL(p,s) — validated on write.',
    href: `${release.siteUrl}#types`,
  },
  {
    value: '2',
    unit: 'targets',
    title: 'Linux x86_64 + Windows x64',
    note: 'CI green for core, CLI, C ABI, Python, Node and Go on both native platforms.',
    href: `${release.siteUrl}#limits`,
  },
];

export const releaseFeatures = [
  {
    label: 'engine',
    text: 'Optimistic Snapshot / Serializable transactions, leaf-level merges for disjoint writes, commutative hot-key additive deltas, CAT9 catalog, WAL v2 framed/RLE page records, shared-memory snapshot registry, online checkpoint and binary backup/restore.',
  },
  {
    label: 'SQL',
    text: 'SQLite-like dialect: joins, CTEs, views, subqueries, set operations, UPSERT, RETURNING, savepoints, immediate FK delete actions, prepared ? bindings, EXPLAIN QUERY PLAN.',
  },
  {
    label: 'drivers',
    text: 'Stateful C ABI (sqlpp.h), interactive CLI/REPL, Python DB-API 2.0, Node N-API addon + sync wrapper, Go cgo package, all exercised in Linux and Windows CI.',
  },
  {
    label: 'durability',
    text: 'Per-page CRC sidecars, torn WAL recovery, poisoned handles on IO faults, configurable quotas and snapshot capacity errors, FULL sync by default.',
  },
];

export const verificationRows = [
  {
    gate: 'Linux CI',
    result: 'green',
    detail: 'Blood 175/175 · differential 126 statements × 8 seeds · Python 24 · Node 10 · Go 11 · C ABI · perf gate · site build',
  },
  {
    gate: 'Windows x64 CI',
    result: 'green',
    detail: 'Blood 175/175 · CLI + DLL · Python 24 · Node 10 · Go 11 · C ABI · differential seed 42 · cross-process queue probe',
  },
  {
    gate: 'local RC cycles',
    result: '3 / 3 green',
    detail: 'Three consecutive full cycles: Blood tests, 126×8 differential, C examples, 45 driver tests, perf gate, soak (8 workers × 5 s) and site build',
  },
  {
    gate: 'release workflow',
    result: 'green',
    detail: 'release-mode Linux + Windows archives · Python wheels · archive CLI/C smoke tests · wheel install + query smoke tests',
  },
  {
    gate: 'release candidate',
    result: 'v0.1.0-rc.1',
    detail: 'published 2026-12-31 with Linux/Windows assets, wheels and SHA256SUMS; final v0.1.0 is the same verified source line',
  },
];

export const honestNotes = [
  'Early preview, not production software. No independent security audit has been performed.',
  'Supported targets for this release are Linux x86_64 and Windows x64. macOS is deferred; Linux arm64 artifacts are not built yet.',
  'Sqlite++ uses its own CAT9 / WAL v2 file format. It does not open SQLite3 database files and is not byte-compatible with SQLite.',
  'Artifacts carry SHA-256 checksums only; there is no code signing or provenance attestation yet. Linux wheels use the generic linux_x86_64 tag and are not on PyPI.',
  'Node and Go drivers are source-first in this release (build against the packaged library). Static archives are not packaged yet.',
  'The read-heavy mixed tmpfs benchmark is only 1.15× SQLite3 WAL; NVMe multi-writer numbers are single-sample and tmpfs is much closer.',
];
