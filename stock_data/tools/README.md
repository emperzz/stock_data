# `stock_data.tools` — Maintenance CLI

## `build_membership_index`

Builds the `stock_board_membership` reverse index using each source's supported board types.
For THS, the CLI reads the complete F10 member list for boards with a public platecode.

### Usage

```bash
# Bootstrap all sources (cross-source parallel; serial within each source; ~15-25 min)
python -m stock_data.tools.build_membership_index

# Single source, faster iteration during dev
python -m stock_data.tools.build_membership_index --source=zhitu

# Sweep index boards across sources that support that type
python -m stock_data.tools.build_membership_index --type=index

# Single board type within a source
python -m stock_data.tools.build_membership_index --source=eastmoney --type=concept

# Adjust rate limit (default 1.0-3.0s jitter)
python -m stock_data.tools.build_membership_index --inter-call-sleep-min 0.5 --inter-call-sleep-max 1.0

# Verbose logging
python -m stock_data.tools.build_membership_index -v
```

### Exit codes

- `0`: All boards succeeded across all sources
- `1`: At least one board failed (per-source breakdown printed)

### Notes

- **Returns `list[BuildReport]`** — one report per source walked.
- Each successful write replaces that board's membership snapshot and updates `refreshed_at`.
- Each source runs on its own worker thread. The worker fetches one board at a time.
- The persistence layer provides each worker with a thread-local SQLite connection.
- After first bootstrap, membership data is kept fresh by forward-path lazy fill (`/boards/{code}/stocks` calls upsert). Long-tail boards never queried require `?refresh=true` or this CLI.
