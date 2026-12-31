# Sqlite++ site (Astro)

Static landing page + release page for the project, inspired by the dark,
typographic style of [blood-lang.org](https://blood-lang.org/). Built with Astro
and deployed to GitHub Pages at <https://hmh-3080.github.io/sqlitepp/>, with the
current release page at <https://hmh-3080.github.io/sqlitepp/releases/>.

## Local development

```sh
cd site
npm ci
npm run dev      # http://localhost:4321/sqlitepp/
npm run build    # static output in site/dist
npm run preview
```

The site uses `base: '/sqlitepp/'` so links and assets resolve on the project
Pages URL. Source files live in `src/`, static assets (mark, favicon, official
logo) in `public/`, benchmark numbers/metadata in `src/data/benchmarks.ts`,
strict-type comparison rows in `src/data/types.ts`, release assets/highlights in
`src/data/releases.ts`, and the black/red ink-print stylesheet in
`src/styles/global.css` (+ `release.css` for the release page). Keep benchmark
panel dates, sample kind and caveats in sync with `docs/BENCHMARKS.md` (the
multi-writer write panel is the featured/default panel: `compare_sqlite3.py`
16×2000 disjoint/ranges/hot on local NVMe single sample 4.2–5.0× with the closer
tmpfs history documented; the mixed-tmpfs 1.15× result is intentionally shown
as an honest weak spot), type claims in sync with `docs/SQL_CONFORMANCE.md` and
`sql/sql_tests.blood`, and release asset names/limits in sync with
`docs/RELEASING.md` and the GitHub release tag.

Pages:
- `src/pages/index.astro` → `/sqlitepp/` landing + benchmark explorer.
- `src/pages/releases.astro` → `/sqlitepp/releases/` release downloads,
  installation tabs, verification ledger and honest scope.

## Deployment

Pushing changes under `site/` (or running the workflow manually) triggers
`.github/workflows/deploy-pages.yml`, which builds with `npm ci` and deploys
`site/dist` through GitHub Pages actions.
