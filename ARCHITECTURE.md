# Architecture

justelesRCP is a static site generated from the French drug database (BDPM, plus EMA SmPCs for EU-authorised drugs), with two small optional services next to it. This file is only a map; the detail lives in [docs/architecture/](docs/architecture/), one file per area. Written with Claude Code.

## The pieces

- **Build** (`src/build.py`, run locally): renders every drug page, the browse and search pages, `/a-propos` and `/status` into `dist/`, brotli-compressed. See [build-and-rendering.md](docs/architecture/build-and-rendering.md), [drug-page.md](docs/architecture/drug-page.md) and [eu-pages.md](docs/architecture/eu-pages.md).
- **Serving** (`docker/Caddyfile`, container `web`): static files with a strict CSP, Markdown twins and `llms.txt` for AI assistants, and the two API proxies. See [serving-and-seo.md](docs/architecture/serving-and-seo.md).
- **Refresh service** (`src/refresh-service.py`, container `refresh`, `/api/*`): re-fetches pages on demand and crawls the catalog in the background so the copies stay current. See [refresh-service.md](docs/architecture/refresh-service.md).
- **Embed service** (`src/embed-service.py`, container `embed`, `/api/sem/*`, optional): the semantic search inside one drug page. See [semantic-search.md](docs/architecture/semantic-search.md).
- **Client scripts** (`src/*.js`, plain scripts, no bundler): drug-name search, guided tour, error banners, stale tab reload, `?debug=1` console. See [frontend.md](docs/architecture/frontend.md) and [search.md](docs/architecture/search.md).
- **Release notes and status** (`docs/changelog/`, the changelog popup, `/status`). See [release-notes-and-status.md](docs/architecture/release-notes-and-status.md).
- **Deployment and hardening** (`deploy.sh`, kept local, and `docker/docker-compose.yml`). See [deployment.md](docs/architecture/deployment.md).

## Working on it

`CLAUDE.md` lists the commands (build, tests, `scripts/dev_server.py` to preview `dist/` locally with the production headers) and the gotchas. Tests: `uv run src/test_embed.py`, `uv run src/test_ema_seed.py`, `uv run src/test_discover.py`, `uv run src/test_tour_anchors.py`, `uv run src/test_theme_accent.py`, and `node scripts/check_js.mjs`; the tour test and the JS check also run in `.githooks/pre-push`.
