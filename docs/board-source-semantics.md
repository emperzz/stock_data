# Board endpoint source semantics

Read this when working on `/boards/*` or `/stocks/{code}/boards` responses,
or when a client asks "which fetcher actually served this?". Extracted from
CLAUDE.md 2026-08-27 to keep the always-resident spec lean; the resident
copy keeps only the pointer plus the two facts that are default-wrong
(read `effective_source`, not `data_source`; the circuit breaker does not
cover board endpoints).

## Source isolation (2026-09-11 split)

`ths` and `zzshare` are two independent first-class sources. There is NO
cross-source fallback and NO alias: a `?source=ths` request never calls
zzshare, and vice versa.

Their **code spaces overlap** (zzshare serves 885/886/881 as well as
801/803/710/883 — see below), so `board_code` alone does not identify a
source. What keeps them apart is that every request names its source
explicitly and every cached row is keyed by it.

| source | board_code namespace | ths_cid | history | realtime quote |
|---|---|---|---|---|
| `ths` | 885xxx / 886xxx / 881xxx | 3xxxxx (concept) / ==code (industry) / NULL | yes | yes |
| `zzshare` | 885xxx / 886xxx (pt=15) · 881xxx (pt=14) · 801xxx / 803xxx / 710xxx / 883xxx (pt=17) | always NULL | no (400) | no |
| `eastmoney` | BKxxxx | NULL | yes | no |
| `zhitu` | sw_xxx | NULL | no | no |

`/boards/{code}/quote` takes **no `?source=` parameter at all** — it is
hardcoded to ths, and an unexpected `?source=` is silently ignored (NOT
422). `/boards/{code}/news` and `/surges` DO declare `Literal["ths"]` and
therefore really do 422 on any other value.

`/stocks/{code}/boards` with no `?source=` aggregates all four sources, so
zzshare's 115k membership rows are reachable through the label that names
them. The old `zzshare → ths` alias meant every entry came back as
`source='ths'` and those rows were unreachable.

## Cache

`stock_board` and `stock_board_membership` are keyed `(code, source)` and
`(board_code, source, stock_code)`. A cache hit for one source can never
serve another source's rows, and the board-stock refresh tracker is keyed
`f"{board_code}:{source}"`. `update_cached_boards` is a
`(board_type, source)` snapshot replace (DELETE-then-INSERT), so a board
that left upstream stops lingering and a board seen once under a cid-shaped
key and later under a platecode-shaped key cannot be stored twice.

`data_source='persistence'` means "served from SQLite"; `effective_source`
is the fetcher that served. Since there is no cross-source fallback, it only
ever distinguishes legs WITHIN one source — the THS AJAX (<=50 rows) and F10
(>50 rows) tiers.

## effective_source no longer signals a fallback

Pre-split, `query_source='ths'` + `effective_source='zzshare'` meant the
cross-source fallback fired. That combination is now impossible. The
cache-hit early return used to hardcode `effective_source='ths'`; it now
reports the row's own `source` (2026-09-11).

## THS cid <-> platecode (2026-09-11)

THS gives every concept board two identifiers: a public `platecode`
(885xxx / 886xxx) and an internal `cid` (3xxxxx). They are NOT
interchangeable — the gn AJAX constituent endpoint takes the cid, the F10
page and board K-line take the platecode. Industry boards use one value
(881xxx) for both.

`ths_board_id_map` (SQLite) is the single cid -> platecode lookup. It is
seeded at startup from `stock_data/stock_data_backup/ths_board_id_map.csv`
and refreshed by
`.venv/Scripts/python.exe -m stock_data.tools.refresh_ths_board_id_map --apply`,
which sweeps THS's own `GET /gn/` (gnSection pair) and falls back to one
`/gn/detail/code/{cid}/` request per unresolved board. The runtime board
path additionally resolves an individual miss on demand and writes the
result back, so each board costs at most one detail-page request ever.

**The CSV is a snapshot, never authoritative.** It only contains pairs THS
has shown us at some point; live observations must always overwrite it, or
a THS renumbering would go unnoticed until a fetch 404s. The refresh tool
prints an added / changed / removed diff for exactly that reason.

A `ths_cid` value is always a real cid or NULL — never a platecode. The
110 legacy rows that had `cid == code == 885xxx/886xxx` (the pre-2026-07-20
layout wrote a platecode into the cid column) had their `cid` cleared during
the 2026-09-11 CSV split.

## The seed CSVs

`stock_data/stock_data_backup/` holds one CSV per source:
`stock_board_ths.csv` (588 rows), `stock_board_zzshare.csv` (186),
`stock_board_eastmoney.csv` (992), `ths_board_id_map.csv` (479), and
`stock_board_membership_zzshare.csv` (**115,081 rows — the whole legacy
membership file**).

The membership file is all zzshare data, even though its `board_code`
values span 801xxx/803xxx/710xxx/883xxx *and* 885xxx/886xxx/881xxx.
**A row's code prefix does not identify its source**: zzshare's
`plates_rank` spans three plate types — 15 (概念) → 885/886, 14 (行业) →
881, 17 (题材) → 801/803/710/883 — so it covers the same public codes THS
does. Verified against live zzshare 2026-09-11: its membership for 885333
/ 885431 / 881121 matches the CSV at Jaccard 0.97–0.99 (the gap is the
2026-07-12 snapshot date).

An intermediate revision split this file by prefix and labelled the
885/886/881 half `ths`. That was wrong and is reverted: the "disjoint code
spaces" it rested on held only between the file's own two groups, not
between the two sources' capabilities, and the 同花顺概念 / 同花顺行业
subtypes it cited are labels copied from the board list, which zzshare's
own plate types 14/15 also produce.

There is therefore **no THS membership seed by default**, but a seed path
now exists (added 2026-09-15). `stock_board_membership_ths.csv` is shipped
in the repo (force-tracked by `.gitignore:106`); it is committed
header-only by default and gets populated by
`tools/build_ths_membership_csv.py` (~10-20 min walk of 473 THS boards,
1-3s jitter between boards).

The startup loader (`seed_ths_membership_from_csv`) consumes the file
under two triggers:

- `STOCK_DB_INIT=true` → handled by the `seed_all_from_backup_dir`
  orchestrator as the 6th step (alongside the other 5 CSV seeds).
- `BOARD_BACKFILL_ON_STARTUP=true` → explicit
  `seed_ths_membership_from_csv` call in `server.py:159` before the
  F10 sweep starts. Idempotent under both flags=true (INSERT OR
  REPLACE on `UNIQUE(board_code, source, stock_code)`) — the second
  run is ~ms of redundant INSERT because every row collides.

If both env vars are true the CSV is seeded twice; ~ms cost.

Missing file is a warning (operator hasn't run the build tool yet).
THS-side cold-start still works without the seed (the F10 sweep fills
the table from scratch), just slower than with it.

Without the seed, `?source=ths` reverse lookups start cold and
accumulate from the F10 sweep and runtime lazy fill.

**Consequence for reverse-lookup consumers (2026-09-14).** A cold ths
index is the *normal* state of a freshly seeded DB, so "the persistence
read returned nothing" must never be read as "this stock belongs to no
boards". Two consumers already handled it: `/stocks/{code}/boards` and
`/agent/stocks/batch-profile` both fall back to the live THS reverse
lookup (`ThsFetcher.get_stock_boards` — which *does* exist, unlike
zzshare's, which has no reverse-lookup upstream). `/agent/stocks/board-overlap`
did not, and silently reported `jaccard: 0.0` for stocks it could not
look up at all (measured: `0.0` where the truth was 20 common boards /
0.196). It now uses the same live fallback and labels each set
`persistence` / `ths` / `unavailable`, with `null` (not `0`) pair fields
when an intersection is unknowable. When adding another reverse-lookup
consumer, do one of those two things — or at minimum surface
`cold_sources`, which the persistence layer already returns for exactly
this purpose.

Completeness, measured: membership references 788 distinct board_codes
while the board CSVs hold 186 + 588, leaving **602 membership codes with no
board metadata row**. That is a snapshot gap (board CSVs come from one
day's `plates_rank`, membership from a longer `plates_stocks` window), not
a split bug — querying an orphan still works, only its metadata row is
missing.

## fuyao board comparison reads

The three `/boards/fuyao/*` reads use a dedicated Manager capability per
operation. Catalog reconciliation reads the fuyao tag as supplied and checks
against SQLite rows scoped to `source='ths'`. A match requires the same public
code, name, type, and a valid THS CID. A concept CID comes from the THS
metadata row and must agree with any mapping for that CID. An industry CID
must equal its platecode. fuyao's `region` and `tszs` tags have no
corresponding THS relationship class in this cache.

The controlled constituent read requires a match against the current fuyao
catalog before requesting the `.TI` code. Reverse reads only return matched
relationships and report filtered counts per stock. Empty upstream groups
are preserved. Missing groups are upstream failures. These paths bypass
board snapshot replacement, membership writes, refresh tracking and quote
enrichment. Standard THS and bulk relationship reads keep their established
authority and completeness rules. `fuyao` is the serving provider on these
responses and the existing source keys continue to identify board taxonomies.

On 2026-12-10, current fuyao and THS F10 constituent sets agreed for
`886042` (存储芯片, 205) and `881273` (白酒, 19). fuyao's concept reverse
set agreed with the legacy THS concept endpoint for `600519` (8) and
`300033` (14). An unlisted test symbol `000000.SZ` returned an explicit
empty group. The fuyao industry catalog returned 320 entries and the current
THS industry sidebar returned 90. fuyao included `884280` (宠物食品) and
returned its four constituents. The THS sidebar omitted that board. The
samples leave classification-wide equivalence unverified.

## Board endpoint failure observability

Board endpoints route through `DataFetcherManager._with_source`, which
does **not** integrate with the per-source `CircuitBreaker`. THS
outages on a board path therefore do **not** show up as CB state
changes — they surface as 5xx error rate. If you need CB-protected
failover, use a non-board endpoint (K-line, realtime quote) that
routes through `_with_failover` instead. (Documented 2026-07-10; the
previously-stated claim that "real THS board failures can trip the
circuit breaker" was incorrect — board methods have never been
CB-integrated.)

## Persistence ↔ manager bidirectional coupling (audit §M3)

The resident rule is one-directional ("board routes call `stock_board_cache`,
not `DataFetcherManager`"). The reverse direction also exists, and matters
only if someone swaps SQLite for another backend:

- `manager.py:692, 772` lazy-imports `persistence.trade_calendar` (`get_cached_calendar` / `update_cached_calendar`) and `persistence.pool_daily` (`get_pool`) inside method bodies, to break what would otherwise be a load-time circular import.
- Five fetchers also reach down into persistence for table lookup helpers: `baostock_fetcher.py:219` (cached calendar), `zzshare_fetcher.py:74-75` (`THS_CONCEPT_SUBTYPE` constants + `get_latest_trade_date_on_or_before`), `ths_fetcher.py:63, 849, 907, 1332, 1351` (`THS_CONCEPT_SUBTYPE` + `get_board_metadata` + `resolve_ths_cid`), `zhitu_fetcher.py:218, 970` (`get_latest_cached_trade_date`), `eastmoney/_boards_mixin.py:674` (`resolve_board_types`).

If a future change swaps SQLite for another backend (Postgres / Redis), all six of those import sites need to move with it — they're not abstracted behind a port interface today. Track as future tech debt; not blocking under the local-personal-project premise (SQLite + `backfill.py` rebuild keeps the risk low).

