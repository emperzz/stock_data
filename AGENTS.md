# Repository Guidelines

## Project Workflow

This repository provides a local FastAPI service that normalizes stock market data from
multiple upstream providers. Use [CLAUDE.md](CLAUDE.md) for design context,
[api-reference.md](api-reference.md) and the response models for public contracts, fetcher
module docstrings for upstream contracts, and the Explorer manifest and pytest fixtures
to verify behavior. Use Superpowers for development workflows. Keep OpenSpec out of this
repository unless the user explicitly enables it for a change.

## Project Structure

- `stock_data/server.py` starts the FastAPI app. HTTP routes live in `stock_data/api/routes/`, with Pydantic models in `stock_data/api/schemas.py`.
- `stock_data/data_provider/` contains `manager.py` for routing, `fetchers/` for upstream adapters, `indicators/` for pure computation, and `persistence/` for SQLite. Tracked CSV seeds live in `stock_data/stock_data_backup/`.
- `stock_data/explorer/` owns the Explorer UI and `/control/*` endpoints. Its static assets live in `stock_data/explorer/static/`.
- `tests/` contains pytest suites and captured responses in `tests/fixtures/`. See `docs/` for design and provider references, `scripts/` for probes, and `tools/` for maintenance scripts.

## Development Commands

Run commands from the repository root. Use Python 3.10 or later and create a local environment
with `python -m venv .venv` if needed. Prefer `./.venv/Scripts/python.exe` on Windows when it
exists. The commands below assume the environment is activated. Using system Python can
silently make providers unavailable if their SDKs are installed only in `.venv`.

- `python -m pip install -e ".[dev]"` installs the editable package and development tools.
- `python -m stock_data.server` starts the API. Open `http://localhost:8888/explorer/` to try endpoints.
- `python -m pip wheel --no-deps . -w dist` builds the package wheel.
- `python -m pytest` runs the default suite and excludes `live_network` tests. Pass a file or node ID for focused checks. Keep pytest serial by default on Windows.
- `python -m pytest -m live_network` selects live provider tests. Use `python -m pytest -o addopts=` to clear the default filter and run the full suite.
- `ruff check .` lints the repository. Run `ruff format <path>` on the files you changed.

## API Routes and Explorer

- Keep route decorators in this top-to-bottom order when used. Start with `@router.get` or the corresponding HTTP method decorator, then apply `@endpoint_meta`, `@map_errors`, and optional `@cache_endpoint`. `@endpoint_meta` must return the function it receives because the registry keys on that function.
- Preserve coroutine handlers through the decorator stack so `map_errors` catches exceptions during the await. Validate user parameters at the route boundary. Use `DataFetchError` for provider failures so failover and HTTP error mapping work as designed.
- The Explorer builds `GET /control/api-manifest` from registered routes and `@endpoint_meta`. Edit route metadata at its declaration. Use `capabilities=[]` for aggregations without a single fetcher capability, and point any `fetcher_method` override at an implemented fetcher method.
- `POST /control/fetcher-test` is a local diagnostic that calls an adapter directly. Exercise the public endpoint to verify production routing and failover. See [Explorer fetcher drill-down](docs/explorer-fetcher-drilldown.md).

## Provider and Persistence Contracts

- Write the provider name as lowercase `fuyao` in documentation and display text.
- Route ordinary provider calls through `DataFetcherManager`. Its failover paths select eligible adapters through `_filter_by_capability`. Keep provider priority and failure handling in the manager. Declare adapter capabilities in `supported_data_types` and map every new `DataCapability` in `CAPABILITY_TO_METHOD`.
- Read board constituents and memberships through `persistence.board` (`stock_board_cache`), including from agent routes. These paths key persisted data by source and use the manager's `_with_source` for source-specific upstream reads. Preserve isolation between board taxonomies that can share a code. Use `board_code`, `board_type`, and `ths_cid` for internal rows. See [Board source semantics](docs/board-source-semantics.md).
- Keep the requested board taxonomy distinct from the serving provider. Mapped THS boards can use fuyao for daily history and basic quote fallback. On board constituents responses, `effective_source` describes the constituent data and `quote_source` describes the attached board quote. See the [public board API](api-reference.md).
- Use `persistence.db.get_connection()` in the calling thread. It owns a thread-local connection and refreshes it when the database path changes. Keep connections out of shared globals and cross-thread objects. Put board metadata and membership in SQLite and keep live quote data in the live fetch or TTL cache path.
- Normalize API symbols with `normalize_stock_code()`. Return canonical symbols such as `600519`, `HK00700`, and `AAPL`. Convert to provider-specific symbols at the upstream call boundary. Use `safe_float()` and `safe_int()` for numeric normalization and preserve the distinction between missing data and a measured zero.
- Keep adapters independent at runtime. If an adapter needs a vendored asset, keep it in its own package and verify inclusion in the build artifacts.

## Response Contracts

- Stock and index K-line routes take required `start_date` and optional `end_date` defaulting to today. Agent routes that accept `days` convert it internally into a calendar-date window. Fetchers produce standardized `STANDARD_COLUMNS` data. Indicator math belongs in `data_provider/indicators/`.
- For indicators, expand the fetch window for lookback, merge any eligible current-day partial bar in the route helper before computation, and trim the response by date. Keep the partial bar date a `pd.Timestamp`. `KLineData` serializes missing `amount` and `change_pct` as `null` and omits an empty `indicators` field. See [K-line partial bar design](docs/kline-today-bar-merge-spec-2026-07-24.md).
- Preserve fetcher or persistence provenance for source-aware responses. For composite and source-routed exceptions, follow the endpoint contract in [Source tracking](docs/source-tracking.md).
- Agent batch endpoints isolate item failures in `errors[]` and preserve unknown values. When a response supports `?format=md`, update the renderer alongside JSON fields and render empty feature blocks with an explicit no-data marker.

## Testing Guidelines

Use pytest and pytest-asyncio. Name files `test_*.py` and test functions `test_*`. Mock upstream
responses for regression tests and use `tmp_db` for tests that write to SQLite. Mark tests
that call real providers with `@pytest.mark.live_network` and run them when the upstream
and any required credentials are available.

Use the relevant existing contract checks for the area you change.

| Area | Test files |
| --- | --- |
| Route metadata and error handling | [Explorer manifest](tests/test_explorer_manifest_endpoint.py), [async error mapping](tests/test_map_errors_async_handlers.py) |
| Provider capability declarations | [Capability method map](tests/test_capability_method_map.py) |
| Boards and SQLite | [Board naming](tests/test_board_naming_contract.py), [source isolation](tests/test_board_source_isolation.py), [fuyao board data](tests/test_fuyao_boards.py), [database concurrency](tests/test_db_concurrency_pragma.py) |
| Agent output and Markdown parity | [Agent endpoints](tests/test_agent_endpoints.py), [batch features](tests/test_agent_batch_features.py) |

## Coding Style

Use four spaces, `snake_case` for modules and functions, and `PascalCase` for classes.
Ruff targets Python 3.10 and formats to 100 columns.

## Commits and Pull Requests

Follow the scoped commit subjects in Git history, such as `fix(boards): normalize limit counts`. In pull requests, summarize the behavior change, report verification commands and results, and link related issues when available. Update `api-reference.md` for public API changes and include screenshots for visible Explorer changes.

## Local Configuration

- Copy [`.env.example`](.env.example) to `.env` for local configuration and keep provider tokens local.
- Keep `STOCK_DB_INIT=false` for routine development. Setting it to `true` drops and recreates all persistence tables on startup. Use `STOCK_CACHE_DB_PATH` to point isolated runs at a separate SQLite file.
- `ENABLE_API_CACHE` controls in-memory caching. Provider `*_ENABLED` and `*_PRIORITY` settings take effect after restart. Lower priority numbers are tried first.
