# Contributing to papertight

Thank you for your interest in contributing to papertight.

## Development Setup

Start PostgreSQL, embeddings, and live-reloading backend services with the dev Compose overlay:

```sh
cp .env.example .env
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

Run the Vite frontend dev server against the API on port 8000 (Node.js 22+):

```sh
cd web
npm ci
npm run dev
```

## Running Tests

### Frontend

```sh
cd web
npm run lint
npm run build
npm test
```

### Backend

Run the Python test suite against a dedicated disposable test database (`classeur_test`). The development overlay installs pytest in the images:

```sh
docker compose -f docker-compose.yml -f docker-compose.dev.yml exec -T worker python -m pytest -q tests
```

## Pull Request Guidelines

- Keep PRs focused and well-scoped. Separate security/bug fixes from large refactors or formatting changes.
- Add or update tests covering your change.
- Follow the repository writing style in [AGENTS.md](AGENTS.md).
- Ensure CI (`web`, `backend`, `docker`) passes cleanly before requesting review.

## License

By contributing to papertight, you agree that your contributions will be licensed under the [GNU AGPL-3.0](LICENSE).
