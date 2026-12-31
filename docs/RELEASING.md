# Releasing Sqlite++

Sqlite++ follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
(`MAJOR.MINOR.PATCH`). While the project is pre-1.0 (`0.x`), minor releases may
include breaking API, SQL, or on-disk format changes; patch releases should
remain compatible whenever practical.

The version in `package.blood` (`Package { version: "..." }`) is the source of
truth for the project version. The on-disk catalog format (`CAT9`) is versioned
separately by its magic number and is documented in [DESIGN.md](DESIGN.md).

## Release artifacts

Pushing a `v*` tag (or running the **Release** workflow manually as a dry run)
builds and uploads:

| Asset | Platform | Contents |
|---|---|---|
| `sqlpp-<version>-linux-x86_64.tar.gz` | Linux x86_64 | `bin/sqlpp`, `lib/libsqlpp.so`, `include/sqlpp.h`, C examples, docs, `PACKAGE.txt` |
| `sqlpp-<version>-windows-x86_64.zip` | Windows x64 | `bin/sqlpp.exe`, `bin/libsqlpp.dll`, `lib/libsqlpp.lib`, `include/sqlpp.h`, C examples, docs, `PACKAGE.txt` |
| `sqlpp-<wheel_version>-py3-none-linux_x86_64.whl` | Linux x86_64 | Python DB-API package with `libsqlpp.so` bundled |
| `sqlpp-<wheel_version>-py3-none-win_amd64.whl` | Windows x64 | Python DB-API package with `libsqlpp.dll` bundled |
| `SHA256SUMS` | all | SHA-256 checksums for every asset above |

`<wheel_version>` is the PEP 440 normalized version: for example tag
`v0.1.0-rc.1` produces `sqlpp-0.1.0rc1-py3-none-linux_x86_64.whl` (wheel
metadata cannot contain `-rc.1`), while the core archives keep
`sqlpp-0.1.0-rc.1-...`.

The workflow is [`.github/workflows/release.yml`](../.github/workflows/release.yml).
Tag pushes create a GitHub Release and attach all assets together with
`SHA256SUMS`; tags containing a hyphen (for example `v0.1.0-rc.1`) are marked
**pre-release**, while `v0.1.0` is a normal release. `workflow_dispatch` runs
the same build and smoke tests but only uploads workflow artifacts, without
publishing a release.

Artifact scope and current limits:

- Core artifacts are release builds (`blood build --release`) of the CLI and
  shared C ABI library; `include/sqlpp.h` is checked against the generated
  header before packaging.
- Python wheels are platform-specific (`py3-none-linux_x86_64` /
  `py3-none-win_amd64`) and are **not** manylinux/PyPI-ready yet. Install them
  directly from the release asset with `python -m pip install <wheel>`.
- Static archives are not packaged yet because Blood's package link flags need
  to be supplied explicitly by the final app link; build from source or link
  the shared/import library.
- Node and Go drivers remain source-first for 0.1.0. Node can build its N-API
  addon against the packaged library (`node/README.md`), and Go cgo can link
  the packaged `libsqlpp.so` / `libsqlpp.lib` (`go/README.md`).
- Artifacts carry SHA-256 checksums only; code signing and binary provenance
  attestations are planned but not part of 0.1.0.
- macOS is out of 0.1.0 scope. Linux arm64 is also not built by the release
  workflow yet.

## Release checklist

1. **Confirm `main` is green.** All jobs in
   [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) and
   [`.github/workflows/windows.yml`](../.github/workflows/windows.yml) must pass
   on the commit being released, including the full Blood suite, differential
   SQL tests, C ABI examples, Python/Node/Go driver suites, Windows x64 checks
   and the site build. For `0.1.0`, run three consecutive full verification
   cycles on the release candidate before tagging the final release.
2. **Update `CHANGELOG.md`.**
   - Move the relevant entries from `[Unreleased]` into a new version heading
     `## [X.Y.Z] - YYYY-MM-DD` (newest first).
   - Group entries under `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`,
     and `Security` as appropriate.
   - Add or update the comparison links at the bottom of the file.
3. **Bump the version** in `package.blood` to `X.Y.Z` (for release candidates
   use `X.Y.Z-rc.N` if the toolchain accepts it, or use the final version in
   `package.blood` and tag the RC commit as `vX.Y.Z-rc.N`).
4. **Verify generated ABI artifacts.** If the C ABI changed, regenerate and
   commit `include/sqlpp.h`:

   ```sh
   blood build sqlpp --release --emit cdylib --emit-header /tmp/sqlpp.h -o /tmp/libsqlpp.so
   diff -u include/sqlpp.h /tmp/sqlpp.h
   ```

5. **Dry-run the release packaging locally** (Linux example):

   ```sh
   mkdir -p build/release dist
   blood build sqlpp --release --emit cdylib --emit-header build/release/sqlpp.h -o build/release/libsqlpp.so
   blood build sqlpp.main --release -o build/release/sqlpp
   python3 tools/package_release.py --version X.Y.Z --platform linux-x86_64 \
     --cli build/release/sqlpp --lib build/release/libsqlpp.so \
     --header include/sqlpp.h --out-dir dist
   python3 tools/build_wheel.py --version X.Y.Z --platform linux-x86_64 \
     --lib build/release/libsqlpp.so --out-dir dist
   ```

6. **Commit the release prep** with a clear message, for example:

   ```sh
   git commit -s -m "chore(release): vX.Y.Z"
   ```

7. **Tag the release** (annotated, and signed if you have a signing key):

   ```sh
   git tag -s vX.Y.Z -m "Sqlite++ vX.Y.Z"
   git push origin vX.Y.Z
   ```

   The tag push runs `.github/workflows/release.yml`, which builds Linux and
   Windows assets, smoke-tests each archive and wheel, generates
   `SHA256SUMS`, and creates the GitHub Release.
8. **Verify the published assets:** download `SHA256SUMS` and run
   `sha256sum -c SHA256SUMS` (or `Get-FileHash` on Windows), then smoke-test the
   CLI, C example, and Python wheel from the downloaded files.
9. **Post-release:** open a fresh `[Unreleased]` section if the changelog does
   not already have one, update documentation/version references if needed, and
   publish any required security advisory for fixed vulnerabilities.

## Hotfix releases

For a security or critical correctness fix on a released version, branch from
the release tag (`fix/x.y.z-...`), apply the minimal fix with tests, update the
patch version and changelog, run the full CI suite, and follow the same tagging
and release steps. Coordinate disclosure with the reporter per
[SECURITY.md](../SECURITY.md).

## Format changes

Any change to the on-disk layout (main file, WAL, lanes, `-shm`, `-meta`,
checksum sidecar, or catalog `CAT*` magic) must:

- be documented in [DESIGN.md](DESIGN.md) with format/version details,
- bump the relevant magic/version identifier,
- include tests for rejection or migration of older files, and
- be called out explicitly in the changelog (including the lack of migration
  support, if applicable).
