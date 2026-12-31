# Pull Request

## Summary

<!-- What does this PR change and why? Link related issues. -->

Closes #

## Change type

- [ ] Bug fix
- [ ] Feature
- [ ] Performance
- [ ] SQL conformance
- [ ] Driver / C ABI
- [ ] Documentation
- [ ] CI / tooling

## Verification

<!-- Paste the commands you ran and their results. -->

- [ ] `blood pkg fetch`
- [ ] `blood check`
- [ ] `blood lint`
- [ ] `blood test`
- [ ] Differential SQL tests (`tools/differential_test.py`, seeds 1/7/42/99/2/3/5/8)
- [ ] C ABI build + generated header diff + C examples
- [ ] Python driver tests
- [ ] Node addon build + tests
- [ ] Go driver tests
- [ ] Site build (`cd site && npm run build`) — if affected

Notes / benchmark methodology (if applicable):

## Checklist

- [ ] Focused change with tests added/updated where needed.
- [ ] Documentation updated (README/DESIGN/BENCHMARKS/ROADMAP/driver docs) if behavior or limits changed.
- [ ] Entry added to `CHANGELOG.md` under `[Unreleased]` for user-facing changes.
- [ ] On-disk format changes bump magic/version, update `docs/DESIGN.md`, and include rejection/migration tests.
- [ ] No build artifacts, secrets, or unrelated changes committed.
- [ ] Commits are signed off under the DCO (`git commit -s`).
- [ ] I have read `CONTRIBUTING.md` and follow the `CODE_OF_CONDUCT.md`.
- [ ] This PR does not disclose a security vulnerability publicly (see `SECURITY.md`).
