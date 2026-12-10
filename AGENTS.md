# Repository Guidelines

## Project Structure

- `stock_data/server.py` starts the FastAPI app. HTTP routes live in `stock_data/api/routes/`, with Pydantic models in `stock_data/api/schemas.py`.
- `stock_data/data_provider/` handles capability routing, upstream fetchers, indicators, and SQLite persistence. The API Explorer serves assets from `stock_data/explorer/static/`. Tracked CSV seeds live in `stock_data/stock_data_backup/`.
- `tests/` contains pytest suites and captured responses in `tests/fixtures/`. See `api-reference.md` for the public API, `docs/` for design and provider references, `scripts/` for probes, and `tools/` for maintenance scripts.

## Build, Test, and Development Commands

Create a virtual environment with `python -m venv .venv` using Python 3.10 or later. Activate it and run these commands from the repository root.

- `python -m pip install -e ".[dev]"` installs the editable package and development tools.
- `python -m stock_data.server` starts the API. Open `http://localhost:8888/explorer/` to try endpoints.
- `python -m pip wheel --no-deps . -w dist` builds the package wheel.
- `python -m pytest` runs the default suite, which excludes `live_network` tests.
- `ruff check .` lints the repository. `ruff format <path>` formats the files you changed.

## Coding Style and Naming

Use four spaces, `snake_case` for modules and functions, and `PascalCase` for classes. Ruff targets Python 3.10 and formats to 100 columns. Route provider calls through `DataFetcherManager` and preserve `@endpoint_meta` when editing routes so they appear in the Explorer.

## Testing Guidelines

Use pytest and pytest-asyncio. Name files `test_*.py` and test functions `test_*`. Mock upstream responses for regression tests and use `tmp_db` for tests that write to SQLite. Mark real provider calls with `@pytest.mark.live_network` and run them with `python -m pytest -m live_network` when credentials are available.

## Commits and Pull Requests

Follow the scoped commit subjects in Git history, such as `fix(boards): normalize limit counts`. In pull requests, summarize the behavior change, report verification commands and results, and link related issues when available. Update `api-reference.md` for public API changes and include screenshots for visible Explorer changes.

## Local Configuration

Copy `.env.example` to `.env` and keep provider tokens local. Use `STOCK_DB_INIT=false` for routine development because `true` recreates the persistence tables on startup.
