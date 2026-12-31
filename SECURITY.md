# Security Policy

## Supported Versions

Sqlite++ is currently a pre-1.0 early release (`0.1.x`). Security fixes are
applied to the `main` branch and included in the next release; there are no
long-term support branches yet.

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |
| < 0.1   | :x:                |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues,
discussions, or pull requests.**

Send reports privately by email to:

**hasanmo3080vr@gmail.com**

Use a subject such as `[SECURITY] sqlitepp: <short summary>`. If GitHub private
vulnerability reporting is enabled for this repository, you may also submit the
report through GitHub's private advisory form; email is the primary contact.

Please include as much of the following as you can:

- A clear description of the vulnerability and its impact.
- The affected component (engine, WAL/recovery, shared-memory lock, checkpoint,
  backup/restore, SQL parser/executor, C ABI, Python/Node/Go driver, CLI, or
  site).
- Affected version, commit hash, operating system, toolchain version, and
  whether the database was opened in shared or exclusive mode.
- Minimal reproduction steps, SQL, crash inputs, or a proof of concept.
- Any suggested mitigation or fix.
- Whether you intend to publish the report, and your preferred credit name.

## What to Expect

- **Acknowledgement:** best effort within 3 business days.
- **Initial triage:** best effort within 7 business days, including a
  confirmation of whether the report is accepted and its severity.
- **Updates:** periodic status updates while the issue is investigated and
  fixed.
- **Coordinated disclosure:** we aim to agree on a disclosure timeline with the
  reporter, typically within 90 days of acknowledgement. Please keep the report
  confidential until a fix or mitigation is released, unless we agree otherwise
  in writing.
- **Credit:** we will credit reporters in the release notes or security
  advisory unless you prefer to remain anonymous.

This is a volunteer project and no bug bounty is offered.

## Scope

In scope:

- The storage engine: optimistic commit/validation, WAL and recovery,
  snapshot/checkpoint/GC, checksum and sidecar handling, and shared-memory
  locking (`engine.blood`, `wal.blood`, `storage.blood`, `btree.blood`,
  `engine/native/shm_lock.c`).
- Data integrity bugs reachable through normal API use, such as committed-data
  loss, silent corruption, cross-transaction isolation violations, or backup and
  restore producing inconsistent databases.
- Memory-safety issues in the stateful C ABI, N-API addon, or native shims.
- Driver-level issues (Python, Node, Go) such as auth/connection misuse,
  injection through parameter binding, or unintended data exposure.
- CLI/REPL and `restore`/`import` paths handling untrusted input.
- Vulnerabilities in the project's site or build/release configuration that
  could compromise users of the repository.

Out of scope:

- The Blood compiler and toolchain itself. Report those to
  [anomalyco/blood](https://github.com/anomalyco/blood) following its security
  policy.
- Issues that require an attacker to already have local read/write access to
  the database files, sidecars (`-wal`, `-shm`, `-sum`, `-meta`, lanes), or the
  process memory, unless the project explicitly claims to defend against that
  attacker.
- Documented limitations, including but not limited to: no network server or
  authentication layer, no resource isolation for untrusted SQL, supported
  platforms limited to Linux x86_64 and Windows x64 (macOS not yet supported),
  no migration from CAT8 and earlier formats, backup requiring no active
  transaction, release artifacts carrying checksums but no code signature yet,
  and the durability trade-offs of `NORMAL`/`OFF` sync modes (see
  [README.md](README.md) and [DESIGN.md](docs/DESIGN.md)).
- Denial of service caused by a trusted local caller deliberately issuing
  expensive queries or writing unbounded data.
- Reports produced solely by automated scanners without a demonstrated,
  exploitable impact.

## Safe Harbor

We support good-faith security research. If you follow this policy and avoid
privacy violations, data destruction, service disruption, and accessing data
that is not yours, we will not pursue legal action or ask law enforcement to
investigate you. Test only against databases and systems you own or have
explicit permission to test.

## Known Prototype Status

Sqlite++ has not undergone an independent security audit and is not production
software. Its documented threat model is an embedded, single-server database
used by trusted local application code. Reports that help close the documented
gaps in [README.md](README.md) and [DESIGN.md](docs/DESIGN.md) are welcome.
