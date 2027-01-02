# Contributing to Sqlite++

Thanks for your interest in improving Sqlite++! This project is an early
prototype working toward a reliable `v1.0` embedded multi-writer database, and
contributions of all sizes are welcome — bug reports, SQL conformance cases,
driver fixes, documentation, benchmarks, and engine work.

Please read this guide before opening an issue or pull request. By
participating, you agree to follow our
[Code of Conduct](CODE_OF_CONDUCT.md).

## Security issues

**Do not report security vulnerabilities in public issues, discussions, or pull
requests.** Follow [SECURITY.md](SECURITY.md) and email
**hasanmo3080vr@gmail.com** privately.

## Ways to contribute

- **Bug reports:** use the bug report issue template with a minimal reproducer.
- **Feature requests / design feedback:** open an issue before writing a large
  change and check the documented limitations in [README.md](README.md) and
  [DESIGN.md](docs/DESIGN.md) first.
- **SQL conformance:** add cases to `tools/differential_test.py` or
  `sql/sql_tests.blood` for behavior SQLite3 supports.
- **Drivers & examples:** improve Python/Node/Go drivers or web samples.
- **Benchmarks:** performance PRs are welcome when they include repeatable
  methodology, before/after results, and note host/disk caveats.
- **Documentation:** fix typos, clarify limits, or improve design notes.

## Workflow: branches and pull requests

**All changes must go through a branch and a pull request. Do not push directly
to `main`.** Direct pushes to `main` are reserved for the maintainer and even
maintainer changes should normally use the same review path.

1. **Open or find an issue first.** For anything non-trivial, describe the bug
   or proposal in an issue so the approach can be agreed on before you invest
   time. Link the issue from your PR.
2. **Create a branch from up-to-date `main`.** Use a short descriptive name:

   | Type | Branch prefix | Example |
   |---|---|---|
   | Feature | `feat/` | `feat/returning-clause` |
   | Bug fix | `fix/` | `fix/checkpoint-epoch-race` |
   | Performance | `perf/` | `perf/leaf-merge-allocation` |
   | Documentation | `docs/` | `docs/format-spec-cat8` |
   | Tests | `test/` | `test/correlated-cte` |
   | Maintenance | `chore/` | `chore/ci-driver-matrix` |

   If an issue exists, including its number is helpful:
   `feat/123-returning-clause`.
3. **Make focused changes.** Keep pull requests small enough to review. Do not
   mix unrelated refactors with behavior changes.
4. **Add tests and update docs.** See [Testing](#testing) and
   [Coding guidelines](#coding-guidelines) below.
5. **Commit with a clear message.** We follow Conventional Commits
   (`feat:`, `fix:`, `perf:`, `docs:`, `test:`, `refactor:`, `chore:`). Explain
   **why** in the body when the change is not obvious. Add a DCO sign-off:
   `git commit -s`.
6. **Push your branch and open a pull request against `main`.** Fill out the PR
   template, link the issue (`Closes #123`), summarize verification commands and
   results, and note any limitations or follow-up work.
7. **Keep CI green.** Every PR must pass `.github/workflows/ci.yml` (type
   check, lint, Blood tests, differential SQL tests, C ABI builds/examples,
   Python/Node/Go driver suites, and site build). Fix failures or explain why a
   failure is unrelated.
8. **Review.** At least one maintainer approval is required. Address review
   comments by pushing new commits to the same branch. Maintainers may squash
   or rebase-merge.

## Development setup

Prerequisites:

- Linux x86-64 or arm64 (primary), or Windows x86-64 (core engine, CLI, C ABI
  and Python driver covered by the Windows CI workflow; Node/Go driver
  packaging on Windows is still in progress).
- [Blood](https://github.com/anomalyco/blood) toolchain **0.0.30** (pinned in
  `package.blood`), Clang 16+, and Python 3 for the differential harness.
  On Windows install the experimental `blood-0.0.30-windows-x86_64.zip`
  release archive manually (see `.github/workflows/windows.yml`).
- Optional for driver work: Python 3, Node.js 22+, Go 1.21+.

Install Blood on Linux/macOS:

```sh
curl -fsSLO https://github.com/anomalyco/blood/raw/HEAD/tools/install/install.sh
sh install.sh --version 0.0.30
export PATH="$HOME/.blood/bin:$PATH"
blood --version
```

Quick sanity check:

```sh
blood pkg fetch
blood check
blood lint
blood test
```

## Testing

Run the full local verification before opening a PR (the same checks run in
CI):

```sh
# Core Blood checks
blood pkg fetch
blood check
blood lint
blood test

# CLI + differential SQL conformance against SQLite3
blood build sqlpp.main -o /tmp/sqlpp
for seed in 1 7 42 99 2 3 5 8; do
  python3 tools/differential_test.py --sqlpp /tmp/sqlpp --seed "$seed"
done

# C ABI library, generated header, and C examples
blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
blood build sqlpp --emit cdylib --emit-header /tmp/sqlpp.h -o /tmp/libsqlpp.so
diff -u include/sqlpp.h /tmp/sqlpp.h
cc -std=c11 -Iinclude examples/c/c_api_example.c \
  -L/tmp -lsqlpp -Wl,-rpath,/tmp -o /tmp/c_api_example && /tmp/c_api_example
cc -std=c11 -Iinclude examples/c/c_api_state_example.c \
  -L/tmp -lsqlpp -Wl,-rpath,/tmp -o /tmp/c_api_state_example
/tmp/c_api_state_example /tmp/sqlpp_state_example.db

# Python driver
PYTHONPATH=python SQLPP_LIBRARY=/tmp/libsqlpp.so \
  python3 -m unittest discover -s python/tests -v

# Node driver
SQLPP_LIBRARY=/tmp/libsqlpp.so ./node/build.sh
node --test node/test/sqlpp.test.mjs

# Go driver
(cd go/sqlpp && CGO_LDFLAGS="-L/tmp -Wl,-rpath,/tmp" go test ./...)
```

Testing expectations:

- **SQL behavior changes:** add regression coverage to `sql/sql_tests.blood` and,
  when the feature is comparable to SQLite3, a statement to
  `tools/differential_test.py`.
- **Engine/storage/recovery changes:** add or extend tests in the relevant
  `*_tests.blood` suite. Recovery, locking, checkpoint, fault, or GC changes
  should consider `fault_tests.blood`, `crash_tests.blood`, `shared_tests.blood`,
  and the model checks in `engine/model_tests.blood`; run `benchmarks/soak_test.py` for
  concurrency-sensitive work.
- **C ABI changes:** keep `include/sqlpp.h` in sync with the compiler output,
  update `c_api_state.blood`/C tests, and update all affected drivers
  (`python/`, `node/`, `go/sqlpp/`).
- **On-disk format changes:** bump the catalog/file magic where required, update
  [DESIGN.md](docs/DESIGN.md), and add tests verifying older formats are rejected or
  migrated safely. There is currently no migration guarantee.
- **Performance claims:** include methodology, hardware/filesystem, worker
  counts, and multiple runs or medians. Do not compare unlike workloads; update
  [BENCHMARKS.md](docs/BENCHMARKS.md) if results are recorded there.

## Coding guidelines

- Match the style and structure of the surrounding Blood code. Keep functions
  small and explicit about `needs`/`fails` effects.
- Prefer the existing `Db`/`Engine`/`Storage` layering; avoid exposing new
  public API without a use case and tests.
- Keep C code (`engine/native/shm_lock.c`, N-API addon, C ABI shim) warning-clean and portable
  where practical; document Linux-specific assumptions.
- Never commit generated artifacts or local files: `*.so`, `node/build/`,
  `node_modules/`, `site/dist/`, `.astro/`, `__pycache__/`, `.blood/`, or `.db`
  files. The repository `.gitignore` covers the common cases.
- Update documentation when behavior or limits change:
  [README.md](README.md), [DESIGN.md](docs/DESIGN.md), [BENCHMARKS.md](docs/BENCHMARKS.md),
  and driver READMEs.
- Add user-facing changes to the `[Unreleased]` section of
  [CHANGELOG.md](CHANGELOG.md) following Keep a Changelog conventions.
- Be honest in docs and PRs about caveats, unsupported cases, and benchmark
  noise; that is a core value of this project.

## Commit and DCO sign-off

All commits must be signed off under the
[Developer Certificate of Origin 1.1](https://developercertificate.org/):

```sh
git commit -s -m "feat: add ..."
```

The sign-off certifies that you wrote the change or have the right to submit it
under the project's license. Use your real name and an email address you can be
reached at.

Example commit messages:

```text
feat(sql): support INSERT ... SELECT
fix(engine): flush pending WAL sync before checkpoint rotation
perf: avoid cloning rows during point lookups
docs: document CAT8 index layout
```

## Reporting bugs

Use the GitHub issue templates. A good bug report includes:

- Sqlite++ version/commit and Blood version.
- OS, architecture, and filesystem (tmpfs, ext4, btrfs, etc.).
- Whether the database was opened shared or exclusive, sync mode, and lane
  quota.
- For driver bugs: language/runtime version and driver API used.
- Minimal SQL or code reproducer, expected vs. actual output, and relevant
  error codes/logs.
- Whether the issue is deterministic and any crash/fault-injection details.

For questions about usage, open a discussion or issue with the `question`
label rather than a bug report.

## License

Sqlite++ is licensed under the [Apache License 2.0](LICENSE). By contributing,
you agree that your contributions will be licensed under the same terms and you
will comply with the DCO sign-off requirement above. No separate Contributor
License Agreement is required.
