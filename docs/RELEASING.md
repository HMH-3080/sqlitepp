# Releasing Sqlite++

Sqlite++ follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
(`MAJOR.MINOR.PATCH`). While the project is pre-1.0 (`0.x`), minor releases may
include breaking API, SQL, or on-disk format changes; patch releases should
remain compatible whenever practical.

The version in `package.blood` (`Package { version: "..." }`) is the source of
truth for the project version. The on-disk catalog format (`CAT8`) is versioned
separately by its magic number and is documented in [DESIGN.md](DESIGN.md).

## Release checklist

1. **Confirm `main` is green.** All jobs in
   [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) must pass on the
   commit being released, including the full Blood suite, differential SQL
   tests, C ABI examples, Python/Node/Go driver suites, and the site build.
2. **Update `CHANGELOG.md`.**
   - Move the relevant entries from `[Unreleased]` into a new version heading
     `## [X.Y.Z] - YYYY-MM-DD` (newest first).
   - Group entries under `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`,
     and `Security` as appropriate.
   - Add or update the comparison links at the bottom of the file.
3. **Bump the version** in `package.blood` to `X.Y.Z` (and update any version
   references in documentation that should match).
4. **Verify generated ABI artifacts.** If the C ABI changed, regenerate and
   commit `include/sqlpp.h`:

   ```sh
   blood build sqlpp --emit cdylib --emit-header include/sqlpp.h -o /tmp/libsqlpp.so
   ```

5. **Commit the release prep** with a clear message, for example:

   ```sh
   git commit -s -m "chore(release): vX.Y.Z"
   ```

6. **Tag the release** (annotated, and signed if you have a signing key):

   ```sh
   git tag -s vX.Y.Z -m "Sqlite++ vX.Y.Z"
   git push origin main --follow-tags
   ```

7. **Create a GitHub Release** for the tag. Paste the matching changelog
   section as the release notes and mark it as a pre-release for `0.x`
   versions. Do not publish binaries or packages until a signed/reproducible
   artifact process exists.

8. **Post-release:** open a fresh `[Unreleased]` section if the changelog does
   not already have one, and publish any required security advisory for fixed
   vulnerabilities.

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
