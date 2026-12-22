# Repository Guidelines

## Project Structure & Module Organization

- `core/`, `blog/`, `micropub/`, `analytics/`, and `files/` are Django apps. Shared project settings live in `config/`.
- Templates live under each app in `*/templates/`, with theme overrides in the active theme's `templates/`.
- Static assets are in `static/`. Themes are revisions in object storage (`core/theme_store.py`); only the built-in one is in `themes/`.
- Tests are colocated in each app’s `tests.py` (e.g., `core/tests.py`).
- Operational files: `manage.py`, `docker-compose.yml`, `Dockerfile`, `sample.env`.

## Build, Test, and Development Commands

- `uv run manage.py runserver` — start the local dev server (Django only; it doesn't serve `/mcp`).
- `uv run uvicorn config.asgi:application --reload` — serve the site the way production does, including the MCP server at `/mcp` (`mcp_server/server.py`, built on the MCP Python SDK).
- `uv run manage.py migrate` — apply database migrations.
- `uv run manage.py test` — run the Django test suite.
- `TEST_DB_ENGINE=django.db.backends.postgresql uv run manage.py test` — run it on PostgreSQL, using the `DB_*` settings (CI runs both).
- `uv run manage.py collectstatic` — gather static assets and the built-in theme's for serving.
- `docker-compose up -d` — start local Postgres/MinIO services for storage.

## Coding Style & Naming Conventions

- Follow standard Django/PEP 8 style with 4-space indentation.
- Classes use `PascalCase` (models, forms); functions/fields use `snake_case`.
- Keep model fields explicit about `null`/`blank` and `on_delete` behavior.
- Templates and static files should mirror app paths when overriding (`themes/<slug>/templates/blog/post.html`).

## Testing Guidelines

- Tests use Django’s `TestCase` in `*/tests.py`.
- Name test classes by feature (e.g., `PostModelTests`) and test methods with `test_` prefixes.
- Run all tests with `uv run manage.py test`; no repo-level coverage target is enforced.

## Commit & Pull Request Guidelines

- Recent history shows lightweight messages; prefer concise, imperative summaries (e.g., “Add site author field”).
- PRs should include: a short description, linked tickets/issues, and testing notes.
- Include screenshots for admin/UI changes and note any migration requirements.

## Configuration Notes

- Copy `sample.env` to your environment; it includes local DB and S3/MinIO settings.
- Every theme requires a `theme.json`. `manage.py theme_import` imports themes from before revisions.
