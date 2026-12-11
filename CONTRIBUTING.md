# Contributing

Use the README local setup and start with the deterministic mock provider. Add provider contract fixtures without credentials. Keep routing decisions and accounting in the gateway so dashboard, SDK and CLI behavior stay consistent.

```sh
uv sync --locked
uv run ruff check backend examples benchmarks
uv run ruff format --check backend examples benchmarks
uv run mypy
uv run pytest --cov=modelmesh --cov-report=term-missing
cd frontend
npm ci
npm run lint
npm run typecheck
npm run build
npx playwright install chromium
npm run test:e2e
```

Set `MM_TEST_DATABASE_URL` to a disposable PostgreSQL database for migration integration and `MM_TEST_REDIS_URL` to a dedicated Redis database for shared-state tests. The PostgreSQL test creates and removes ModelMesh tables. Point it at a disposable database.

Include the commands and observed results in contributed changes. Update lockfiles alongside dependency inputs.
