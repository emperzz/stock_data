# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A Python-based local stock data aggregation server that:
- Integrates 13 upstream stock data APIs (Tushare, Baostock, Akshare, Yfinance, Zhitu, Zzshare, Tencent, EastMoney, THS, Cninfo, Cls, Myquant, Baidu)
- Normalizes data into a unified format across all capability groups (行情/资金面/基础数据/公告/研报/特殊池/etc.)
- Provides a stable REST API for consumption by AI agents like OpenClaw

## Architecture

Four layers, top-down:

1. **API Layer (FastAPI)** — declarative routes; metadata-driven via `@endpoint_meta`.
2. **Indicator compute layer (module functions)** — `MA · MACD · BOLL · KDJ · RSI · WR · BIAS · CCI · ATR · OBV · ROC · DMI · SAR · KC`. Sits on top of the manager; no fetcher involvement. See `data_provider/indicators/` for the full descriptor registry and add-an-indicator conventions.
3. **DataFetcherManager** — capability-routed, priority-based failover + circuit breaker + TTLCache. See `data_provider/manager.py`.
4. **Source Adapters** — `Tushare · Baostock · Akshare · Yfinance · Zhitu · Zzshare · Tencent · EastMoney · Ths · Cninfo · Cls · Myquant · Baidu` (13 fetchers; details in each module's docstring).

## Directory Structure

Top-level (full layout — see `ls -R stock_data/` for the complete file list):

- `stock_data/server.py` — FastAPI app entry point.
- `stock_data/api/` — `routes/` (package: `stocks.py`, `indices.py`, `boards.py`, `data.py`, `news.py`, `calendar.py`, `health.py`, `helpers.py`, `errors.py`), `schemas.py` (Pydantic response models), `cache.py` (TTLCache), `endpoint_meta.py` (`@endpoint_meta` + `REGISTRY`).
- `stock_data/explorer/` — `/explorer/` HTML UI + `/control/*` management router. `mount(app)` is the only entry point; see `__init__.py` for startup sanity checks.
- `stock_data/data_provider/base.py` — `BaseFetcher` ABC, `DataCapability` flag enum, `DataFetchError`.
- `stock_data/data_provider/manager.py` — `DataFetcherManager` (capability routing, circuit breaker, failover).
- `stock_data/data_provider/fetchers/` — one file per data source: `tushare_fetcher.py`, `baostock_fetcher.py`, `akshare/` (package), `yfinance_fetcher.py`, `zhitu_fetcher.py`, `tencent_fetcher.py`, `eastmoney_fetcher.py`, `ths_fetcher.py`, `cninfo_fetcher.py`, `myquant_fetcher.py`, `baidu_fetcher.py`, plus `index_symbols.py` (CSI/HK/US index mappings).
- `stock_data/data_provider/persistence/` — on-disk SQLite layer (replaces legacy `data_provider/cache/`). Sub-modules: `db.py` (**per-thread** connection, see below), `stock_list.py`, `board.py`, `trade_calendar.py`, `pool_daily.py` (unified zt/dt/zbgc table).
- `stock_data/data_provider/indicators/` — pure-compute indicator layer. One file per indicator: `ma.py`, `macd.py`, `boll.py`, `kdj.py`, `rsi.py`, `wr.py`, `bias.py`, `cci.py`, `atr.py`, `obv.py`, `roc.py`, `dmi.py`, `sar.py`, `kc.py`. Registry + orchestrator in `registry.py` / `indicator_service.py`.
- `stock_data/data_provider/utils/normalize.py` — code/market normalization.
- `stock_data/data_provider/core/types.py` — `UnifiedRealtimeQuote`, `CircuitBreaker`, `safe_float`/`safe_int`.

## Core Components

Per-file layout is in [Directory Structure](#directory-structure); read the
module docstring for any file's own API. Only the non-obvious contracts are
repeated here.

### `data_provider/base.py`
- `BaseFetcher`: `_normalize_data()` is `@abstractmethod`; `_fetch_raw_data()` defaults to raising `DataFetchError` (K-line fetchers override it). `SDKFetcherMixin` handles Tushare/Baostock/Myquant SDK init.
- `DataCapability` (Flag enum) is how fetchers declare capabilities; `STANDARD_COLUMNS` is the K-line column contract.

### `data_provider/manager.py`
- All data access methods route through `_filter_by_capability(market, capability)`.
- **Board methods** (`get_all_boards`, `get_board_stocks`, `get_stock_boards`, `get_board_history`) use `_with_source()` (source-routed, no failover) instead of `_with_failover()`, because different sources have incompatible board classification systems.

### `data_provider/persistence/`
- `db.py::get_connection()` is **per-thread** (one connection per thread, rebuilt when `get_db_path()` changes). Never share a connection across threads — a shared connection's statement cache corrupts `sqlite3.Row` column lookups under the FastAPI threadpool (see Anti-Patterns).
- `stock_list.py` auto-refreshes on the first call of the day; `pool_daily.py` is ONE table for ZT/DT/ZBGC discriminated by a `pool_type` column; `trade_calendar.py` provides `is_trade_date()` / `get_latest_trade_date_on_or_before()`.

### `data_provider/core/types.py`
- `safe_float()` / `safe_int()` reject NaN / inf / -inf (not just non-numerics) — use them rather than bare `float()`.

### `api/endpoint_meta.py`
Per-route metadata used by the explorer manifest. Each route in `api/routes/`
is decorated with `@endpoint_meta(summary=..., markets=[...], capabilities=[...])`,
which stores an `EndpointMeta` (frozen dataclass: `summary / markets / capabilities`)
in a module-level `REGISTRY: dict[Callable, EndpointMeta]`.

- **Decorator contract**: `endpoint_meta.deco` MUST return the same `func` it
  receives (not a wrapper). FastAPI captures `route.endpoint` at `@router.get`
  decoration time as the function reference AFTER the inner `@endpoint_meta` has
  run; if this ever wraps/replaces, `REGISTRY.get(route.endpoint)` misses and
  the route silently disappears from the explorer manifest.
- **Cache/sources/probe_url/section_id were removed** in the manifest cleanup;
  the manifest now carries only fields actually consumed by the HTML.

### `explorer/`
Owns the `/explorer/` HTML UI and `/control/*` endpoints. `explorer.mount(app)`
is the single entry point (mounts static HTML, includes the router, and runs
`_validate_manifest_invariants` at startup — warns about routes missing
`@endpoint_meta` and tags missing from `TAG_TO_TITLE`). `build_manifest(app)`
reflects `app.routes` and is rebuilt on every `/control/api-manifest` request
(no caching — ~5 KB, sub-ms). All `/control/*` routes are tagged `control`
→ excluded from the manifest.

### `data_provider/indicators/`
Pure-compute technical-indicator layer. Sits **on top of** `DataFetcherManager`
and never reaches down into fetchers or the network. Each indicator is a
standalone pure function in its own file; `registry.py` and
`indicator_service.py` provide the orchestration layer. See
`data_provider/indicators/__init__.py` for the layer's public surface and
the conventions / anti-patterns that govern adding a new indicator.

## Standardized Data Schema

Full Pydantic response models live in `api/schemas.py` — that is the source of truth.
The non-obvious behaviors worth memorizing here are:

- **`KLineData` conditional serialization** (response of `/stocks/{code}/kline?indicators=...` and `/indices/{code}/kline?indicators=...`): `amount` / `change_pct` are emitted as JSON `null` when missing. The `indicators` field is **omitted from the JSON entirely** when its value is None/empty (via `@model_serializer` on `KLineData._serialize`). Contract: clients can rely on "key exists ⇔ indicator was computed".
- **`KLineData.indicators`** is a per-bar dict populated only when `?indicators=` is set. One entry per output column of the requested indicators (e.g. `{"ma5": 12.34, "macd_dif": 0.23}`). Per-indicator values like `ma5`, `ma10`, `ma20` live inside this dict, not as top-level fields.
- **Index indicators** share the same `KLineData` response shape as stocks — the orchestrator in `routes.py` (`_apply_indicators`, `_parse_indicators_param`) handles lookback expansion and truncation identically.
- **`/agent/stocks/batch-profile.boards.data[]`** — 与 `/stocks/{code}/boards` 共享同一份 11 字段 entry 契约 (5 legacy + 7 THS enrichment)。enrichment helper 在 `stock_data/api/_helpers/stock_boards.py::fetch_stock_boards_quote_enrichment`,60s in-process TTLCache (`_stock_boards_quote_cache`,shared with boards route)。`boards.source` 三态: `"persistence"` (warm-cache merge) / `"ths"` (cold-cache fallback) / `"persistence"` (fetcher 失败, enrichment 字段全 None)。`ok` flag 在 fetcher 失败时不变 `True`(仅 persistence 异常才 append `boards` aspect error)。两处 merge 都走 `_helpers/stock_boards.py::merge_live_board_fields`,它同时负责 (a) 拷贝 7 个 enrichment 字段、(b) **修复占位 legacy 元数据**——`update_cached_board_stocks` 在 `stock_board` 缺该板块时会把 `board_name` 写成 `board_code`、`board_type` 写成 `""`,而正向概念清单(gnSection 只是"今日热门"子集)永远不覆盖它,故 2026-10-10 之前 `886086` 会以 `{"name":"886086","type":""}` 返回;现在用 live row 的 name/type/subtype 补齐(仅在 base 值是占位时;persistence 有真值则保持权威)。
- **`limit_up_count` / `limit_down_count` 的两种 `null` 不可混为一谈**(2026-10-10 用当日涨停池 ∩ 成分股逐板块交叉验证):上游 THS 对"0 家涨停"同一份 payload 里有时写 JSON `null` 有时写字符串 `"0"`(同一行两个字段还会各自随机),真值都是 0 —— `ThsFetcher._count_or_zero` 已把上游 null 统一归 `0`;而"该板块不在上游 payload 内"(如全部 `881xxx` 行业板块,反向接口 `stock_concept_list` 是 concept-only)时 7 个字段全 `null` = **无数据,不是 0**(实测 `881281 电池` 全 null 但实际 6 只涨停)。把后者当 0 会漏数据。
- **Historical K-line** uses `STANDARD_COLUMNS` (`date, open, high, low, close, volume, amount, pct_chg`).
- **News publish stamps (2026-10-08)** — every news-family item carries both `publish_date` (`YYYY-MM-DD`, what `from`/`to` filters compare) and `publish_time` (the most precise stamp upstream offers: normally `YYYY-MM-DD HH:MM:SS`, degrading to `... HH:MM` / `YYYY-MM-DD` when the source is coarser). `publish_date` is always `publish_time[:10]` when non-empty, so they cannot disagree; missing parts are **never fabricated** (no synthetic `:00` seconds) — a degenerate `publish_time` is an honest statement about upstream. Exception: `/news/flash` has only `publish_time` (7×24 feed is always second-resolution). Inside `news_extractor.py` the two are derived from one `published=` argument on `NewsContent._build` for the same reason. Per-endpoint matrix: `api-reference.md` § "publish_date vs publish_time".
- **`StockInfo.exchange`** is `"SH"` / `"SZ"` / `"BJ"` when known, else `null` (Zhitu / Myquant populate it; Baostock / Akshare do not).
- **`/stocks/{code}/ticks` 三态契约 (2026-10-12)** — `data_status` ∈ `ok | non_trading_day | before_archive`，三者的 `ticks: []` 含义互不可换：`ok+空` = 停牌整日（真事实）；`non_trading_day` = 未开盘（真事实）；`before_archive`（早于上游归档起点 `2026-08-13`，附 `data_available_from`）= **无法得知，绝非零成交**，且该两态 `source`/`finalized` 恒 `null`。`ok` 时 `finalized` 区分历史日 (`true`，由 `persistence/tick_daily` 懒落盘、同日不再回源) 与当天 leg (`false`，上游盘中约 60min 一批)。上游 payload 实测为时间**升序**（文档倒序声称不可信）；`volume` 股、`side` 快照级外内盘归责；存在 15:00 后盘行。完整设计：`docs/superpowers/specs/2026-10-12-zhitu-tick-trades-design.md`。
- **`BoardStocksResponse.effective_source`**: always populated to the fetcher slug that actually served the upstream call. Since the 2026-09-11 split there is **no cross-source fallback**, so it always equals `query_source` — it only distinguishes legs *within* one source (the THS AJAX ≤50 / F10 >50 tiers). Compare against `data_source` for cache hits, not against `query_source`.
- **`/stocks/{code}/{kline,quote}` 400 contract (post-2026-07-23)** — `_reject_invalid_stock_code` (`api/routes/helpers.py`) raises 400 with `{"error":"invalid_request", ...}` and a message that branches on `is_index_code(code)`:
  - `True` (code in `CSI_INDEX_MAP`, e.g. `000001`, `000300`): `"Index {code} is not supported via this endpoint. Use /indices/{code}/{kline,quote} instead."` — caller likely wanted the index endpoint; the redirect hint points there.
  - `False` (typo / delisted / unsupported market tag): `"Stock code {code} was not found in the stock list."` — genuine not-found; no redirect.
  Both branches live in the same helper; tests in `tests/test_routes.py::TestKline` (`test_kline_invalid_stock`, `test_kline_index_coded_input_redirects_message`, `test_kline_unknown_code_gets_not_found_message`) pin the exact wording.

## Source Tracking

响应的 `source: str` 字段 (optional, `default=""`) 取值三类: **fetcher 名**
(实时拉取 / TTLCache 命中时保留写入时的 fetcher)、**`"persistence"`**
(SQLite 持久化层读取)、**缺失** (composite 聚合端点如
`/agent/correlation/matrix` · `/agent/*/batch-profile` · `/agent/market-context` · `/agent/market-recap`
—— 由多 fetcher 拼装,无单一 serving fetcher 可署名)。

Per-endpoint 覆盖矩阵: `docs/source-tracking.md`。

## Stage 1/2 Fetcher Drill-down (Explorer)

`/explorer/` lists, per endpoint, every fetcher that can serve it plus a
`Test` button posting to `POST /control/fetcher-test` (invokes the fetcher
method directly, bypassing manager failover). Manifest `fetchers[]` field,
request/response shape, error classification, and the ZhituFetcher
per-fetcher method override: `docs/explorer-fetcher-drilldown.md`.

### `fetcher_method` overrides

`@endpoint_meta(fetcher_method=...)` pins the method when the capability's
default isn't right:

| Endpoint | Capability | Override method |
|----------|------------|-----------------|
| `/boards/{board_code}/stocks` | `STOCK_BOARD` | `get_board_stocks` — and internally `get_board_stocks_full` when `top_n>50` (that leg is a tier of this endpoint, not a separate one, so it cannot have its own `fetcher_method` entry: `EndpointMeta.fetcher_method` is a single scalar) |
| `/stocks/{stock_code}/boards` | `STOCK_BOARD` | `get_stock_boards` |
| `/boards/{board_code}/history` | `STOCK_BOARD` | `get_board_history` |
| `/boards/{board_code}/quote` | `STOCK_BOARD` | `get_board_realtime` |
| `/dragon-tiger` | `DRAGON_TIGER` | `get_daily_dragon_tiger` |
| `/stocks/{stock_code}/fund-flow/daily` | `FUND_FLOW` | `get_fund_flow_120d` |

**Board endpoints are source-routed**: `?source=` selects the fetcher;
different sources use incompatible board classification systems, so the
Manager uses `_with_source()` (not `_with_failover()`) — no failover.

### Anti-patterns

- **Don't** add a `DataCapability` without putting it in
  `CAPABILITY_TO_METHOD`. Startup sanity checks and
  `tests/test_capability_method_map.py` will flag violations.
- **Don't** assume Stage 2 result is "production-equivalent" — it bypasses
  the manager's circuit breaker and the capability filter.
- **Don't** rely on `/control/fetcher-test` from external networks — it's
  127.0.0.1-only via the control router.

## Fetcher & Capability Routing

Each fetcher's module docstring is the **canonical spec** (URL endpoints, request/response fields, units, rate limits). Per-provider official upstream references are mirrored under `docs/baostock/`, `docs/zhitu/`, `docs/myquant/`.

Every fetcher declares its capabilities via `supported_data_types: DataCapability` (the `Flag` enum is defined in `data_provider/base.py`).

**Hard rule**: EVERY data access method in `DataFetcherManager` MUST route through
`_filter_by_capability(market, capability)`. Never hardcode a specific fetcher class
(e.g. `AkshareFetcher()`) — that bypasses priority-based failover and is forbidden.

**Anti-pattern**: Do NOT use `supports_historical` or `supports_realtime` — these are deprecated. Use `supported_data_types` with `DataCapability` flags.

### Fetcher overview

| Fetcher | P | Markets | Capabilities | Auth | Notes |
|---|---|---|---|---|---|
| `TushareFetcher` | 0 | csi | `STOCK_KLINE` `STOCK_REALTIME_QUOTE` `INDEX_KLINE` | `TUSHARE_TOKEN` | |
| `BaostockFetcher` | 1 | csi | `STOCK_KLINE` `INDEX_KLINE` `DIVIDEND` | none | |
| `ZzshareFetcher` | 2 | csi | `STOCK_KLINE` `STOCK_REALTIME_QUOTE` `STOCK_LIST` `TRADE_CALENDAR` `STOCK_BOARD` `STOCK_ZT_REASON` `DRAGON_TIGER` `HOT_TOPICS` `STOCK_FINANCIAL` `STOCK_FINANCIAL_SERIES` (财务主源, SDK >=0.4.12, BJ 零覆盖) | `ZZSHARE_TOKEN` (optional) | Board endpoints: a first-class source (`?source=zzshare`), whose board_code space OVERLAPS THS's (885/886 via plate_type 15, 881 via 14, 801/803/710/883 via 17) so `board_code` alone never identifies the source; it owns the 115k-row membership seed. Its board-list `amount` is converted 元→亿元 at this fetcher's boundary and declared via `amount_unit="yi"`. `STOCK_INFO` removed 2026-07-14 — zzshare `/v3/open/stock/info` returns null for every A-share. `STOCK_ZT_POOL` removed 2026-09-03 — Zzshare no longer serves `/zt-pools`; the upstream `review_uplimit_reason` is exposed via dedicated capability `STOCK_ZT_REASON` + `/api/v1/zt-reasons` (default primary). `get_realtime_quotes(csi) via rt_k(ts_code='60*.SH,68*.SH,0*.SZ,3*.SZ,9*.BJ', fields='all')` (single call; rate-limited 20/min). |
| `AkshareFetcher` | 3 | csi, hk | `STOCK_KLINE` `STOCK_REALTIME_QUOTE` `STOCK_LIST` `TRADE_CALENDAR` `INDEX_REALTIME_QUOTE` `INDEX_KLINE` `STOCK_ZT_POOL` | none | `get_realtime_quotes(csi) via ak.stock_zh_a_spot_em()` (single call). |
| `YfinanceFetcher` | 4 | us, csi, hk | `STOCK_KLINE` `STOCK_REALTIME_QUOTE` `INDEX_KLINE` `INDEX_REALTIME_QUOTE` | none | |
| `ZhituFetcher` | 5 | csi | `STOCK_REALTIME_QUOTE` `STOCK_ZT_POOL` `STOCK_INFO` `STOCK_KLINE` (minute fallback) `STOCK_LIST` `STOCK_BOARD` `DIVIDEND` `FUND_FLOW` `HOLDER_NUM` `INDEX_REALTIME_QUOTE` `INDEX_KLINE` `STOCK_FINANCIAL` `STOCK_FINANCIAL_SERIES` (财务备源: `/hs/fin/income` 累计→单季差分推导; fin/* 对 BJ 404) `STOCK_TICK` (逐笔成交单源, 沪深 `/hs/real/zbjy/` + 京 `/bj/stock/real/zbjy/`; 上游归档自 2026-08-13) | `ZHITU_TOKEN` | Index K-line via `/hz/` prefix. 快照的估值块 (2026-10-08) 复用 `get_realtime_quote` 已在调的 `/hs/real/ssjy/` (`pb`←`sjl`, 市值/股本/换手率/`trade_date`); 该端点的 `pe` 是**动态市盈率**故不使用, `pe_ttm`/`ps` 改由自家单季序列精确推导 (600519 = 19.2775, 与 zzshare 主源逐位一致), `pe_lyr`/`pcf` 为 null |
| `TencentFetcher` | 5 | csi, hk | `STOCK_REALTIME_QUOTE` (PE/PB/市值/涨跌停价 增强) | none | |
| `EastMoneyFetcher` | 6 | csi | `DRAGON_TIGER` `MARGIN_TRADING` `BLOCK_TRADE` `HOLDER_NUM` `DIVIDEND` `FUND_FLOW` `RESEARCH_REPORT` `NEWS_FLASH` `NEWS_SEARCH` `STOCK_BOARD` `STOCK_NEWS` `ANNOUNCEMENT` `STOCK_MAIN_BUSINESS` (主营构成唯一上游: emweb F10 PageAjax, 含 BJ) | none | |
| `ThsFetcher` | 7 | csi | `HOT_TOPICS` `NORTH_FLOW` `NEWS_FLASH` `NEWS_SEARCH` `STOCK_BOARD` `STOCK_NEWS` `ANNOUNCEMENT` `STOCK_FINANCIAL` `STOCK_FINANCIAL_SERIES` `STOCK_MAIN_BUSINESS` | none | Board K-line d/w/m/1m/5m/15m/30m/60m; `get_board_stocks` supports sort_by + top_n. 财务/主营构成 (2026-10-08): `_main.json` + `_benefit.json` + GBK 概览页 + `fuyao/…/main_business_structure`. **北交所快照来源和单季历史备源** (zzshare 财务表 BJ 零行、zhitu `/hs/fin/*` 对 BJ 404); 主营构成则是 EastMoney 的**故障备源** (东财自身覆盖 BJ), 不是 BJ 覆盖来源. 上游 `simple` 表即原生单季, 无需差分; 估值块从概览页取, `总市值` 由 `静态PE × 上年报归母` 反推而非取页面四舍五入后的整数亿元; 该页**不带时间戳且实测对北交所会滞后一个交易日** (920002 隐含价 51.90 = 昨收, 实时 49.14), 故 `trade_date` 恒 `null` 而不冒充今天; 北交所页面渲染的是 `流通B股 → 未公布`, 无 `流通A股` 单元格, 故 `float_share_wan_shares`/`float_market_cap_yi` 对 92xxxx 恒 null; `pcf`/`turnover_ratio_pct` 上游缺 → null. 其 `market_id` 由 `_ths_market_id` 按**完整代码**推导 (17/33/151/18/34) — 旧的按首字符映射会把 `9xxxxx` 发成 17 并**静默返回其他公司的数据** |
| `BaiduFetcher` | 7 | csi | `NEWS_SEARCH` | `BAIDU_API_KEY` | Backup for EastMoney news |
| `FuyaoFetcher` | 7 | csi | `STOCK_NEWS` `NEWS_FLASH` `ANNOUNCEMENT` `THS_BOARD_DAILY` `THS_BOARD_SNAPSHOT` `FUYAO_BOARD_CATALOG` `FUYAO_BOARD_CONSTITUENTS` `FUYAO_STOCK_MEMBERSHIPS` `STOCK_FINANCIAL_SERIES` `STOCK_ZT_POOL` `STOCK_ZT_REASON` | `FUYAO_TOKEN` | 股池按上海时区请求交易日，整池通过分页校验后返回。 |
| `CninfoFetcher` | 8 | csi | `ANNOUNCEMENT` | none | |
| `ClsFetcher` | 8 | csi | `MORNING_BRIEFING` `MARKET_RECAP` | none | 财联社早报 + 焦点复盘 via Next.js `__NEXT_DATA__` JSON; 20-28 day window (no upstream pagination) |
| `MyquantFetcher` | 9 | csi | `STOCK_KLINE` `STOCK_REALTIME_QUOTE` `STOCK_LIST` `TRADE_CALENDAR` `INDEX_KLINE` `STOCK_INFO` | `MYQUANT_TOKEN` | Last-resort backup |

**Default priority is overridable** via `*_PRIORITY` env vars (see [Configuration](#configuration)). The lower the priority number, the earlier the fetcher is tried in the failover chain.

### API → Capability routing

`DataFetcherManager._filter_by_capability(market, capability)` filters fetchers by market AND capability flag. Board methods use `_with_source()` (source-routed, no failover) instead of `_with_failover()`.

| API Method | Capability | Notes |
|---|---|---|
| `get_kline_data` (d/w/m) | `STOCK_KLINE` | ZzshareFetcher P2 primary |
| `get_kline_data` (5/15/30/60m) | `STOCK_KLINE` | ZzshareFetcher P2 primary |
| `get_kline_data` (1m) | `STOCK_KLINE` | AkshareFetcher P3, no adjust |
| `get_kline_data` (index d/w/m) | `INDEX_KLINE` | Baostock→Tushare→Akshare→Yfinance→Zhitu→Myquant |
| `get_kline_data` (index 5/15/30/60m) | `INDEX_KLINE` | Akshare→Yfinance→Zhitu |
| `get_realtime_quote` | `STOCK_REALTIME_QUOTE` | ZzshareFetcher P2 primary |
| `get_index_realtime_quote` | `INDEX_REALTIME_QUOTE` | CSI: Akshare→Yfinance→Zhitu; HK/US: Yfinance |
| `get_stock_name` | n/a | `persistence.stock_list` (DB + `STOCK_LIST` fallback) |
| `get_trade_calendar` | `TRADE_CALENDAR` | ZzshareFetcher P2 primary |
| `get_zt_pool` | `STOCK_ZT_POOL` | 默认 Akshare P3 → Zhitu P5 → fuyao P7。SQLite 策略由 `persistence/pool_daily.py` 管理。 |
| `get_zt_reasons` | `STOCK_ZT_REASON` | 默认 zzshare P2 → fuyao P7。fuyao 从完整涨停池读取原因。 |
| `get_dragon_tiger` (per-stock + daily) | `DRAGON_TIGER` | ZzshareFetcher P2 primary; **empty result is a soft failure, fall through to EastMoney** (`empty_is_failure=True`, see [Dragon-Tiger empty-fall-through](#dragon-tiger-empty-fall-through)) |
| `get_margin_trading` | `MARGIN_TRADING` | |
| `get_block_trade` | `BLOCK_TRADE` | |
| `get_holder_num_change` | `HOLDER_NUM` | |
| `get_dividend` | `DIVIDEND` | |
| `get_tick_trades` | `STOCK_TICK` | ZhituFetcher sole provider; **empty is a fact** (`empty_is_failure` OFF — 停牌空日走 `([], "")` 成功路径). 历史日由 `persistence/tick_daily` 懒落盘（日期策略集中在该模块，pool_daily 范式）；当天 leg 永不落盘且 `finalized=false` |
| `get_financial_snapshot` | `STOCK_FINANCIAL` | Zzshare P2 → Zhitu P5 (差分推导) → **ThsFetcher P7 (北交所快照来源)**; 空链返回 `(None,"")`，见 `manager._with_failover` 的 `empty_ok` |
| `get_financial_history` | `STOCK_FINANCIAL_SERIES` | 沪深北统一按能力与配置优先级回退，默认 Zzshare P2 → Zhitu P5 → fuyao P7 → ThsFetcher P7。契约 `basis=single_quarter`。fuyao 按同财年相邻累计报告期差分，并排除披露时点无法确认的差分。字段覆盖见 `api-reference.md` |
| `get_main_business_composition` | `STOCK_MAIN_BUSINESS` | EastMoney P6 → **ThsFetcher P7 备源** (zzshare/zhitu 无此表); fetcher 不抛参数异常, `report_date` 可用性以标志返回、400 由路由判 |
| `get_fund_flow_*` | `FUND_FLOW` | |
| `get_hot_topics` | `HOT_TOPICS` | ZzshareFetcher P2 primary |
| `get_north_flow` | `NORTH_FLOW` | |
| `get_reports` / `get_report_pdf` | `RESEARCH_REPORT` | |
| `get_announcements` | `ANNOUNCEMENT` | |
| `fetch_flash_news` | `NEWS_FLASH` | EastMoney P6 → ThsFetcher P7 |
| `search_news` | `NEWS_SEARCH` | EastMoney P6 → ThsFetcher / BaiduFetcher P7 |
| `get_stock_news` | `STOCK_NEWS` | EastMoney P6 sole provider |
| `get_stock_info` | `STOCK_INFO` | Zhitu P5 → Myquant P9 (Zzshare removed 2026-07-14 — upstream endpoint returns null) |
| `get_news_content` | n/a | Pure utility in `utils/news_extractor.py` |
| `get_indicator_catalog` | n/a | Pure compute |
| `get_history` w/ `?indicators=` | n/a | `indicator_service.compute()` on top of `STOCK_KLINE` |
| `get_morning_briefing(date)` | `MORNING_BRIEFING` | ClsFetcher primary; ?date=YYYY-MM-DD; 20-28 day window; 404 on no article |
| `get_market_recap(date)` | `MARKET_RECAP` | ClsFetcher primary; ?date=YYYY-MM-DD; 20-28 day window; 404 on no article |

**Board endpoints** (source-routed, `_with_source()`, no failover):

| API Method | Valid sources | Notes |
|---|---|---|
| `get_all_boards` | `ths` `zzshare` `eastmoney` `zhitu` | One call per source; no merge, no alias. |
| `get_board_stocks` | `ths` `zzshare` `eastmoney` `zhitu` | Strictly source-routed, no cross-source fallback. `source=ths`: `include_quote=False` → the F10 page (platecode-addressed); `include_quote=True` → AJAX (cid-addressed) at `top_n<=50`, F10 + quote-cache union at `top_n>50`. |
| `get_stock_boards` | `ths` `zzshare` `eastmoney` `zhitu` | zzshare reads the persistence layer only (it has no reverse-lookup upstream), so a cold zzshare source surfaces in `cold_sources`. |
| `get_board_history` | `ths` (d/w/m/1m/5m/15m/30m/60m) `eastmoney` (d/w/m/5m/15m/30m/60m) | `?source=zzshare` → **400** (no zzshare board-K-line upstream; it used to be aliased to ths); `board_type` auto-detected from cache for `ths` (pass platecode); 800-day cap |
| `get_board_realtime` | `ths` | Board realtime quote via q.10jqka |

### Index routing notes

Each fetcher that declares an INDEX_* capability must implement the corresponding public method (`get_index_realtime_quote`, `get_index_historical`). The Manager calls these methods directly — no `hasattr` checks, no fallback to stock methods. MyquantFetcher and TushareFetcher override `get_kline_data` to dispatch to their index API when `index_market_tag()` matches.

## Dragon-Tiger empty-fall-through

`/api/v1/dragon-tiger` + `/stocks/{code}/dragon-tiger` pass
`empty_is_failure=True` to `_with_failover`: a *structurally empty* Zzshare
(P2) result is a soft failure that falls through to EastMoney (P6), and
both-empty raises `DataFetchError` rather than returning a misleading 200.
This flag is enabled ONLY for these two methods.

Rationale, the `_is_empty_dict()` emptiness rules, and the exact empty
shapes: `docs/dragon-tiger-fallthrough.md`. Pinned by
`tests/test_dragon_tiger_zzshare_short_circuit.py`.

## Symbol Conventions

**Canonical format** (server-side): bare 6-digit for A-share (`600519`), `HK` + 5 digits for HK (`HK00700`), 1-5 letters for US (`AAPL`). `normalize_stock_code()` handles all input variants.

| Market | API path format | Outbound SDK examples |
|--------|----------------|----------------------|
| A-share | `600519` | Tushare `600519.SS`, Baostock `sh.600519`, Yfinance `600519.SS` |
| HK | `HK00700` | Yfinance `0700.HK` |
| US | `AAPL` | Yfinance `AAPL` |
| CSI indices | `000300` | Zhitu `000300.SH` |
| US indices | `SPX` | Yfinance `^GSPC` |

## Key Design Patterns

Cross-cutting behaviors implemented in `data_provider/manager.py` / `data_provider/core/types.py` (one-liners, see source for details):

- **Circuit breaker** — per-source state machine: `CLOSED → OPEN (after N failures) → HALF_OPEN (probe) → CLOSED (recover)`. Threshold and cooldown configurable.
- **Rate limiting / anti-banning** — **partial, not uniform.** `utils/http.py::json_get` (Zhitu / Baidu / Cninfo / part of THS) rotates a 4-UA pool; EastMoney uses `curl_cffi` fingerprinting + 1-2s delay on the board clist path; SDK-driven fetchers (Tushare / Baostock / Myquant / Akshare) inherit the SDK's limiter and expose no UA control; **THS uses raw `requests.get` with one static UA and no jitter — the weakest link under high-frequency single-IP use.** A unified jitter + UA pool is the target, not the state (see [[optimization-plan-2026-07-16]] P2-4 / P3-a). `tenacity` backoff wraps each fetcher's `_http_get` / `json_get`.
- **Market-aware routing** — request market is inferred from the stock code; A-share → Baostock → Akshare failover; US → Yfinance; HK → Akshare / Tencent / Yfinance. See [Fetcher & Capability Routing](#fetcher--capability-routing) for the capability side.
- **Code normalization** — `normalize_stock_code()` accepts `SH600519` / `sz000001` / `HK00700` and returns the canonical 6-digit or `HK`-prefixed form (see `data_provider/utils/normalize.py`).

### Persistence-Only Routing (board endpoints)

**Rule**: Board-related route handlers (`/boards/...`, `/stocks/.../boards`) call into `stock_data.data_provider.persistence.board` (`stock_board_cache.get_*`), **not** `DataFetcherManager` directly. Exceptions: `/control/fetcher-test` is a debug endpoint that intentionally bypasses this rule.

The fetcher API surface (`manager.*`) has exactly two consumers:
1. `persistence/board.py` lazy fill (cold-path single upstream call → upsert)
2. `tools/build_membership_index.py` (full-source bootstrap, per-source worker threads)

The reverse direction (persistence ← manager lazy-imports, five fetchers
reaching into persistence for lookup helpers) also exists and matters only
when swapping the SQLite backend — sites listed in `docs/board-source-semantics.md`.

Anti-pattern: `manager.get_board_stocks(...)` in `api/routes/boards.py`. Add a new method to `stock_board_cache` instead.

**Pure-persistence endpoint** (added 2026-09-18): `POST /boards/relationships`
is the one board route with **no fetcher path at all** — it reads
`stock_board_membership` via `stock_board_cache.read_memberships_by_codes`
(one SQL: `source = ? AND (board_code IN … OR stock_code IN …)`, both axes
optional, both empty = full snapshot for that source). It declares
`capabilities=[]` so the explorer manifest treats it as an aggregation (the
`/agent/*` convention) rather than enumerating fetcher drill-down entries,
and it writes **no** TTLCache — the persistence layer is the cache and only
changes on backfill. Add a persistence helper rather than reaching for
`manager.*` if you extend it.

### Board response source fields

`/boards/{code}/stocks` carries three source fields: `query_source` (the
user's `?source=`), `data_source` (`'persistence'` on cache hit, else the
requested slug), and **`effective_source`** (the fetcher that actually
served). Since the 2026-09-11 split the cache is keyed `(board_code,
source)`, so **`data_source='persistence'` is no longer ambiguous about
which source's rows you got** — and there is no cross-source fallback left,
so `effective_source` always equals `query_source`. It now only
distinguishes legs *within* one source (the THS AJAX ≤50 / F10 >50 tiers).
The cache-hit early return used to hardcode `effective_source='ths'`; it
reports the row's own source.

Board endpoints route through `_with_source`, which is **not**
CircuitBreaker-integrated — THS board outages surface as 5xx rate, never as
CB state changes.

**Exception — `/boards/relationships` echoes `source`.** Everywhere else a
top-level `source` is a provenance field (fetcher name or `"persistence"`,
see [Source Tracking](#source-tracking)). This endpoint emits the *queried
source's label* (`"ths"` / `"zzshare"` / `"eastmoney"` / `"zhitu"`)
because the data always comes from SQLite and the label identifies which
slice was requested. Do not read it as "a fetcher named `ths` served this".
Full rationale: `docs/source-tracking.md` → "Echo exception".

Full semantics (per-source cache keys, the snapshot replace, the province
split of the seed CSVs, persistence↔manager coupling sites):
`docs/board-source-semantics.md`.

### Indicator Computation
Pure DataFrame transformer at the orchestration boundary:
1. `routes.py` computes `effective_start = _expand_indicator_lookback(indicators, start_date, freq)`
   — for `?indicators=`, this moves the FETCH start earlier (by
   `ceil(lookback / bars_per_day)` calendar days, freq-aware) so the
   indicators have warm-up history; the user's `start_date` is preserved
   for the response cut. `manager.get_kline_data(code, start_date=effective_start, end_date=...)`
   is called with explicit dates (no `days`).
2. The returned DataFrame is handed to `indicator_service.compute(df, spec)`.
3. The service iterates `INDICATOR_REGISTRY` once per requested indicator,
   calls the corresponding `calc*` function, and merges the per-bar
   result dicts onto the DataFrame as an `indicators` column.
4. `_finalize_kline(df, indicators, start_date=start_date)` then slices
   the DataFrame back to the user's `[start_date, end_date]` window by
   **date**, not row count (the extra lookback bars were only for warm-up).

> **`days` was removed from `/stocks/{code}/kline` + `/indices/{code}/kline`**
> (2026-09-14). It was a calendar-day window for d/w/m but collapsed to the
> last N BARS for minute frequencies — `?period=5m&days=5` returned 5 bars
> (25 minutes) instead of 5 days of 5-minute data. The public surface is now
> explicit `start_date` (required) + `end_date` (defaults to today). Agent
> endpoints (`/agent/*/batch-profile`, `/agent/correlation/matrix`) KEEP their
> `days` param — it means calendar days there, and the route converts it to a
> `(start_date, end_date)` window internally via `_days_to_window`.

## K-line today's partial bar

K 线 routes (`/stocks/{code}/kline` + `/indices/{code}/kline`) 默认在以下条件全部满足时合并今日 partial bar：

1. `frequency == "d"`（minute 频段不触发——单点 tick 不能混入聚合 bar；`w`/`m` 同样不触发——单日 tick 冒充一根周/月 bar 会污染整条序列）
2. 非 `adjust="hfq"`（后复权锚定最早 bar，实时原价与历史序列口径不同；`qfq` / 不复权安全）
3. 股票路径下 `market_tag(code) == "csi"`（HK/US 交易日历不同，用 A 股日历判定会误判）
4. `end_date`（显式或默认）包含今天
5. 今天在 A 股交易日历中（`is_trade_date(today)` 为 True）
6. K 线末根日期 `< today`（`>=` 即不合并，顺带吞掉未来日期这一 fetcher/时区异常）
7. quote 的 OHLC 有效（`price > 0`、`open/high/low` 均非 None、`low <= close <= high`）——缺失时**不合并**而非填 0

合并 source：`manager.get_realtime_quote(code)` (stock) 或 `manager.get_index_realtime_quote(code)` (index)，best-effort，失败时回退到原 K 线。

**执行顺序**：merge 在 `compute()` **之前**，因此今日实时数据**参与** `?indicators=` 计算（今日那根的 `ma5` 是含今日的值）。已收盘行的指标值逐位不变——SMA/EMA/SAR/OBV 等均为前向递推，尾部追加不影响前面。输出行数为 `[start_date, end_date]` 窗口内的已收盘根数 + 1 根今日（`_maybe_merge_today_bar` 追加的今日 bar 日期为 `pd.Timestamp(today)`，天然 `>= start_date`，故 `_finalize_kline` 的日期过滤会保留它——`days` 移除后不再需要 `merged` 标志控制行数，今日行的"合成 vs 原生"区分改由日期本身承担：fetcher 盘后 backfill 的今日 bar 与合成 bar 都落在窗口内，行为一致）。

**`_build_kline_data` 的 `isinstance(ind, dict)` 守卫是永久不变量**，不是临时补丁：`indicators` 列是 object dtype，任何未经 `compute()` 的行（`pd.concat` 拼接、per-bar 结果偏短）都会带 `NaN`——而 `nan` 是**真值**，会绕过 `or {}` 直接 400 掉整个响应。

详见 `docs/kline-today-bar-merge-spec-2026-07-24.md`。

**时区假设**：server 跑在 CST（Asia/Shanghai）；非 CST 环境下 `date.today()` 与 A 股交易日可能错位（晚 8h 才跨日）。

## Agent Batch API (`/api/v1/agent/*`)

All endpoints under `/api/v1/agent/*` live in `stock_data/api/routes/agent.py`. They are server-side aggregations designed to replace the LLM agent's typical N+1 fetch + manual set-arithmetic pattern.

### Routes

| Route | Purpose | Internal call |
|---|---|---|
| `POST /agent/boards/stock-overlap` | Pairwise stock-set intersection + Jaccard across 2-10 boards. | per-code `stock_board_cache.get_board_stocks(source='ths', include_quote=False)` |
| `POST /agent/stocks/board-overlap` | Pairwise board-set intersection + Jaccard across 2-10 stocks. | per-code `stock_board_cache.get_stock_memberships(sources=['ths'])`; **cold ths index → live THS reverse lookup** via `_helpers.stock_boards.fetch_stock_boards_quote_enrichment` (shared 60s cache). `sets[].source` is three-state `persistence` / `ths` / `unavailable`; on `unavailable` the code lands in `errors[]` and pairs touching it carry `jaccard: null` + `intersection_count: null` (**never 0.0** — see the board-overlap contract below) |
| `POST /agent/boards/filter-stocks` | Server-side numeric filter (turnover / change_pct / amount / mcap / max_gain_pct) on a board's constituents. | `stock_board_cache.get_board_stocks(source=<user>, include_quote=True, top_n=payload.limit or 50)` |
| `POST /agent/correlation/matrix` | Pairwise Pearson + Spearman matrix across stocks and boards; supports d/w/m/1-60m frequencies. | `manager.get_kline_data` + `manager.get_board_history` per asset, then inner-join + `pct_change(fill_method=None)` |
| `GET /agent/market-stats` | 全市场涨幅统计（个股 + 板块；均值/中位/最高/最低/上涨下跌家数 + 桶形数据）。`boards` 块额外含 `top_gainers` / `top_losers`（各 ≤3 条 `BoardMoverEntry`，**平铺**——2026-09-09 修订，去掉了嵌套 `MinimalQuote` 与 subtype/source/platecode；quote 字段平铺在 code/name/type 之后，amount 亿元 / volume 万手 / net_inflow 亿元），按 change_pct DESC/ASC 排序，tie-break = code ASC，None change_pct 排除（post-2026-09-09）。 | `manager.get_realtime_quotes('csi')` + `stock_board_cache.get_board_list(board_type=None, source='ths', include_quote=True, manager=manager)`; 60s TTLCache via `get_quote_cache`; per-block 错误隔离。冷路径 `asyncio.gather` 扇出 3 个块(sync helper 走 `asyncio.to_thread`);两条编排路径(sync wrapper 供 market-recap / async 路由)统一收口到 `_assemble_market_stats_response`。 |
| `GET /agent/indices/batch-profile` | Per-index fan-out: 极简 quote + 单 frequency 计算特征 (`trend`/`pivots`/`volume`)。1-5 codes, 默认 3 核心 CSI 指数。 | per-code `manager.get_index_realtime_quote` + `manager.get_kline_data(asset="index", adjust=None)`, then `features.build_features()` |
| `POST /agent/stocks/batch-profile` | Per-stock fan-out: quote + 计算特征 + info + boards。1-5 codes, 单 frequency。boards 块带 7 个 THS enrichment 字段 (change_pct/up_count/down_count/limit_up_count/limit_down_count/explain/relevance),与 `/stocks/{code}/boards` 共享 60s `_stock_boards_quote_cache`。 | per-code `manager.get_realtime_quote` + `manager.get_kline_data(adjust="qfq")` + `manager.get_stock_info` + `stock_board_cache`, then `features.build_features()` |
| `POST /agent/boards/batch-profile` | Per-board fan-out: 极简 realtime quote + 单 frequency 计算特征 (`trend`/`pivots`/`volume`)。1-5 THS platecodes, 单 frequency, 单源 THS。 | per-code `manager.get_board_realtime` + `manager.get_board_history` (THS 单源, fetcher 自动推断 board_type), then `features.build_features()` |
| `GET /agent/lead-stocks` | 涨停龙头股服务端排名（连板数×**limit band 涨幅**→最后涨停时间→封单金额）。`change_pct ∈ [9, 11]` 视为 10cm、`[19, 22]` 视为 20cm，中间 `(11, 19)` 与两端外部排除；`score = lb × limit_pct`（10 或 20），让 20cm 自然 2× 高于 10cm 同一连板数。默认 top_n=3，范围 [1, 20]；可选 `board_code` 交集。**不**返回 computed technical indicators (`features` 字段在 2026-09-06 spec 修订中移除，response 仅含 quote / info / boards)。 | `manager.get_zt_pool("zt", date)` + 可选 `stock_board_cache.get_board_stocks(source="ths")` + `manager.get_zt_reasons(date)`（降级）+ `build_stock_profile(..., include_features=False)` per top_n code |
| `GET /agent/market-context` | 每日消息面快照（slim contract post-2026-09-02）：早报 + 复盘 + 快讯。涨跌停池 zt/dt 已迁出到 `agent/market-stats.limit_pools`;龙虎榜按需走 `/api/v1/dragon-tiger`。 | 多 fetcher 组合;`market_session` 由本地 CST + `is_trade_date()` 推得;per-block 错误隔离;缓存键 3-segment `(flash_limit, trade_date)`(slim 后 session 不再入键) |
| `GET /agent/market-recap` | 一站式复盘端点:`market-context` (messages) + `market-stats` (stocks/boards/pools) + 3 指数 quote (上证 / 深成指 / 创业板) 的服务端聚合。复盘 skill `skills/market-recap.md` 工作流的唯一推荐取数入口;**无 `trade_date` query 参数**(服务端固定解析为 ≤ today 的最新交易日)。 | per-block 错误隔离 (5 blocks);`asyncio.gather` 扇出 + sync helpers 走 `asyncio.to_thread`;3 指数内部顺序(manager 单例 + circuit breaker 不可重入);60s TTLCache via `get_quote_cache`;`?format=md` 渲染 14 列指数表 + context/stats verbatim |

- **Extended `MinimalQuote` (post-2026-08-28).** The `quote` block on
  `/agent/{stocks,indices,boards}/batch-profile` is no longer a 2-field
  anchor (`price` + `change_pct`). It's now a ~23-field `MinimalQuote`
  covering OHLV + 量价 (turnover/amplitude/volume_ratio) + 估值
  (PE/PB/mcap_yi/float_mcap_yi, stock-only) + 涨跌停价 (stock-only) +
  板块统计 (up_count/down_count/net_inflow/rank, board-only). Unit
  conventions match the rest of the server's public API surface:
  `volume` raw + `volume_unit` (`"share"` for stock/index, `"wan_shou"`
  for board, matching `KLineData.volume_unit`); `amount` unified to
  元 (board upstream 亿元 ×1e8 — same conversion `/boards/{code}/quote`
  applies at `routes/boards.py:857`). See
  `docs/superpowers/specs/2026-08-28-agent-batch-profile-quote-fields-design.md`
  for the full field inventory and unit policy.

### Design contract (don't violate these without a spec change)

- **Per-item error isolation.** A single upstream failure is reported in `errors[]`; the rest of the response is still emitted. Do not abort the whole response on first failure.
- **"Unknown" must never be emitted as a number (board-overlap).** The ths reverse index ships **empty** (no THS membership seed — see `docs/board-source-semantics.md`), so the persistence read is cold on a fresh DB for *every* stock. `POST /agent/stocks/board-overlap` therefore falls back to the live THS reverse lookup and labels each set with `source`: `persistence` (warm index) / `ths` (live fallback answered — an empty `boards` here IS a fact) / `unavailable` (both failed → membership UNKNOWN). On `unavailable` the code goes into `errors[]` with `error="ths_reverse_lookup_unavailable"`, and every pair touching it MUST carry `jaccard: null` + `intersection_count: null`. **Do not collapse `unavailable` into `0.0`/`0`** — that converts "we could not look this up" into the false fact "these stocks share no boards". Measured 2026-09-14: the endpoint reported `0.0` where the truth was 20 common boards (jaccard 0.196). `?format=md` renders the nulls as `未知` and the empty-but-known case as `（无所属板块）`. Pinned by `tests/test_agent_endpoints.py::TestStocksBoardOverlap` (`test_cold_index_and_failed_live_lookup_reports_unknown_not_zero`) + `TestFormatMdDataCompleteness::test_stocks_board_overlap_unknown_set_renders_marker`.
- **No LLM judgment.** These endpoints emit *only* numeric / set-arithmetic facts. "Which stock is the leader" / "Which board is the better pick" stays in `market-principles`, not here.
- **`@endpoint_meta(capabilities=[])`** — these endpoints don't map to a single `DataCapability` flag; leave the list empty.
- **Cache key is `(payload-hash, label)`.** The label is the user-facing route name (`agent_boards_stock_overlap` / `agent_stocks_board_overlap` / `agent_filter_stocks`). Keys reuse `get_quote_cache` as a generic 60s TTLCache slot; this is the documented layering exception to "don't reuse quote cache for non-quote data" — if a future change introduces a dedicated `agent_cache`, the `make_*_cache_key` signatures stay stable.
- **`filter-stocks` cache key MUST include `limit`.** `limit` is forwarded to the upstream `get_board_stocks(..., top_n=limit)`, so two requests with identical board/source/filters but different `limit` MUST use different cache entries. `make_filter_stocks_cache_key(board_code, source, filters, limit)` hashes `{filters, limit}` together. Do not remove `limit` from the signature; do not cache the *post-truncation* `matched_stocks` (upstream is already size-bounded, so a "cache full + truncate at response" optimization is not worth the cache-stale risk).
- **Default `top_n` when `limit` is omitted is 50** — matches the historical `stock_board_cache.get_board_stocks` default and keeps the response within THS's hard cap (5 pages × 10 rows).
- **422 on cid_unresolved.** `post_filter_stocks` calls the persistence helper which can return `reason='cid_unresolved'` when the THS platecode→cid index is cold; the route MUST translate that into a 422 (not a 200 with empty `matched_stocks`). Pinned by `tests/test_agent_endpoints.py::test_cid_unresolved_returns_422`. `get_board_stocks` produces it on the THS AJAX tier (`top_n<=50`) for `/boards/{code}/stocks`; agent reuses the same path. On the F10 tier (`top_n>50`) the board is platecode-addressed, so no cid resolution is involved and the reason cannot fire.
- **No agent-level composite cache (`correlation/matrix`).** Unlike the other agent routes, this endpoint deliberately relies on inner fetcher-level TTLs (`CACHE_TTL_STOCK_KLINE`, `manager.get_board_history` caching, persistence board cache). The composite-cache contract in CLAUDE.md exists to hide N+1 fetch latency; for N=2..10 within the inner TTL window, the inner caches already solve the problem without an additional layer. Tracked as a deliberate deviation; revert by adding `cached_lookup` / `cached_store` around the handler if cold-path latency becomes a complaint.
- **`?format=md` MUST NOT drop a field the JSON carries.** The contract is stated in `api-reference.md` ("No data is dropped — every JSON field appears in the MD output") and is pinned from two sides: `tests/test_agent_endpoints.py::TestFormatMdDataCompleteness` (overlap + market-context) and `tests/test_agent_batch_features.py::TestFormatMdFeatureCompleteness` (the batch-profile feature blocks). When adding a field to a response model, add it to the MD renderer in the SAME change. Two real regressions came from skipping this: `pivots.params` (which pins the ZigZag settings the swings were computed under — swings are uncalibratable without it) and `z_anomalies.open/high/low` (close alone can't separate a 放量长上影 from a 光头阳线, and `direction` is itself derived from `open`).
- **An empty feature block MUST render an explicit no-data marker, never a bare table skeleton.** `features.build_features()` returns `{"trend": {}, "pivots": {}, "volume": {}}` for a 0-bar DataFrame **without raising**, so `errors` stays `null` and the marker is the only signal the agent gets. `_render_dict_block` emits `（无数据）`; the hand-written swings table emits `（无确认摆动点）`. A heading followed by `| 字段 | 值 |` + separator + zero rows reads as "computed, but blank" — the opposite of the truth.
- **No composite cache on any batch-profile endpoint.** `stocks` / `indices` / `boards` batch-profile all rely on fetcher-level TTLs (`get_quote_cache` + `get_history_cache`) for N+1 fan-out (spec §5). The earlier `cached_lookup` / `cached_store` composite layer on stocks / indices was removed 2026-08-28 alongside the boards/batch-profile PR — it added a 60s-stale risk on intraday data without measurably reducing latency (the underlying fetcher caches already serve repeated requests with the same `(frequency, days)` shape). If a future requirement needs the composite layer back, add it behind a per-endpoint feature flag and validate with a real N+1 latency benchmark first.

### Anti-patterns

- **Don't** add a new `DataCapability` flag "just to give agent endpoints a non-empty `@endpoint_meta(capabilities=...)` list" — the empty list is the documented signal that the endpoint is an aggregation, not a fetcher-routed one.
- **Don't** skip writing the response to the cache on success even when `is_cache_enabled()` is True. The cache is the only thing that makes the route usable from agents under fan-out (N+1 board fetches otherwise dominate latency).
- **Don't** call `manager.get_board_stocks(...)` directly from agent code. Always go through `stock_board_cache` (the persistence layer), which owns the tier selection and the `effective_source` plumbing. This is the same rule `/boards/{code}/stocks` follows.
- **Don't** truncate `matched_stocks` before caching in `post_filter_stocks`; truncate in the response path only. Cached entry must reflect the upstream-bounded, un-truncated result, so a later `?limit=200` request (still within upstream cap) doesn't have to re-fetch.
- **Don't** collapse the three `make_*_cache_key` builders into a single generic helper — the keys live in a shared namespace and a typo or hash-input change here would silently invalidate *all* agent caches.
- **Don't** re-introduce parallel `frequency`-keyed dicts in `api/routes/agent.py`. The per-frequency knobs (manager frequency code, days range, default days, MA60 warm-up) live in ONE `FreqProfile` frozen dataclass registry (`_FEATURE_FREQS`). Four parallel dicts is how a missing MA60 warm-up entry silently degraded to `.get(freq, days)` — every MA60 value `None`, no error anywhere. With the dataclass, an omitted field is a construction-time `TypeError`.
- **Don't** write a hand-rolled markdown table in a renderer without guarding the empty case. Only guarding `_render_dict_block` is not enough — the swings table is hand-written and was missed exactly that way. Tests that scan only `| 字段 |` headers will not catch it; scan every `|---|` separator row and require a data row after it.
- **Don't** hardcode `adjust="qfq"` in `/agent/stocks/batch-profile` for minute frequencies — Zzshare P2 / Zhitu P5's `supports_kline` rejects `qfq` for minutes, kicking the primary chain out and leaving only fragile fallbacks. Per spec §3.4 the decision is per-frequency, not per-endpoint.

## Common Commands

> **Use `.venv/Scripts/python.exe` when it exists; fall back to system
> `python` otherwise.** `akshare` / `yfinance` / `gm` live only in `.venv/`.
> Running system `python` when `.venv/` exists makes
> `AkshareFetcher.is_available()` return `False`, silently breaking every
> akshare-routed endpoint (STOCK_BOARD, STOCK_LIST, INDEX_*, ZT_POOL,
> STOCK_REALTIME_QUOTE, …). Without `.venv/` the project still boots; those
> fetchers stay unavailable until you create it and `pip install -e ".[dev]"`.

```bash
# Install dependencies (into the venv)
.venv/Scripts/python.exe -m pip install -e ".[dev]"
#  — or, with the venv activated:  pip install -e ".[dev]"

# Run the server
.venv/Scripts/python.exe -m stock_data.server

# Run tests — DEFAULT skips live_network (fast dev loop, ~1 min)
.venv/Scripts/python.exe -m pytest

# Run a single test (markers also skipped unless deselected)
.venv/Scripts/python.exe -m pytest tests/test_explorer_manifest_endpoint.py -v

# Run FULL suite (incl. live_network/requires_token — CI use; 10+ min)
.venv/Scripts/python.exe -m pytest -m ""

# Run only live_network tests
.venv/Scripts/python.exe -m pytest -m live_network

# Run in parallel via pytest-xdist (OPT-IN; not recommended on Windows).
# On this dev box xdist was 21× SLOWER than serial (57 s → 1196 s) because
# each worker boots a fresh Python process and re-imports the entire
# stock_data.server.app tree (akshare, yfinance, gm, baostock, ...). May
# help on Linux CI where process startup is cheaper; benchmark before
# relying on it. Requires explicit `-n auto` — never default.
# .venv/Scripts/python.exe -m pytest -n auto

# Lint
ruff check .

# Format
ruff format .
```

> **Default `pytest` skips `live_network` and `requires_token` tests** (set
> via `addopts = ["-m", "not live_network"]` in `pyproject.toml`). These
> tests hit real upstream APIs and can take 10+ minutes — they're meant
> for CI / pre-release runs, not the dev loop. To run them locally, use
> `pytest -m ""` (clear the default deselect). Tests marked `live_network`
> also auto-downgrade network-class failures to `x` (xfail) via the hook
> in `tests/conftest.py`; see `tests/_network_guard.py` for the legend.

## API Documentation

Interactive docs at `http://localhost:8888/explorer/` once the server runs.

**Source of truth is server-side, not the HTML.** The page renders
`GET /control/api-manifest`, generated by reflecting `app.routes` +
`@endpoint_meta`. To change an endpoint's explorer metadata, edit the
`@endpoint_meta(...)` call in `api/routes/` — never the HTML.

## Configuration

`.env.example` is the canonical reference (~140 lines, all env vars + comments).
The non-obvious knobs worth memorizing here:

- `STOCK_DB_INIT=true` — **DROPs and recreates** all persistence tables on boot. Use only in dev/test. Any other value is treated as `false` (idempotent `CREATE IF NOT EXISTS`).
- `STOCK_CACHE_DB_PATH` — SQLite persistence file. Default: `<repo>/stock_data/stock_cache.db`.
- `ENABLE_API_CACHE` — toggle the in-memory `TTLCache` layer (default: `true`).
- `*_PRIORITY` env vars — override any fetcher's default priority at startup. The lower the number, the earlier the fetcher is tried.
- `*_ENABLED` env vars — per-fetcher on/off switch, default `true`
  (`ZHITU_ENABLED=false` / `0` / `no` / `off`). Read once at
  `create_default_manager()`; requires a restart, like `*_PRIORITY`. A
  disabled fetcher is not instantiated and not registered, so it leaves
  both capability routing (`_filter_by_capability`) and source routing
  (`_slug_index` → `_with_source`) at once; `?source=<disabled>` reports
  400 `source 'x' is disabled by X_ENABLED=false`, and the explorer
  manifest + `/healthz` keep the row with `available: false` + that reason.
  **`unavailable_reason()` is final on `BaseFetcher`** — subclasses
  implement `_subclass_unavailable_reason()` so the switch cannot be
  bypassed by an override.
  **`THS_ENABLED=false`** breaks the ths-side board endpoints (the whole
  ths board path: list, stocks, history, backfill) — but **zzshare-style
  requests keep working**, because the two sources no longer depend on each
  other; **`ZZSHARE_ENABLED=false`** only removes zzshare's own board
  endpoints and its membership lazy-fill. `/control/fetcher-test` still probes
  disabled fetchers by design.
  **Known test noise (not a bug):** with `AKSHARE_ENABLED=false`, a full
  `pytest` run fails exactly 2 unrelated tests —
  `test_quote_param_reject.py::test_stocks_quote_accepts_no_params` and
  `test_utf8_charset_response.py::test_kline_serves_utf8_charset` — both
  400ing with "Stock code 600519 was not found in the stock list". They
  pass in isolation and pass in a full run when akshare is enabled. The
  root cause is a test-order interaction with the session-scoped DB, not
  the switch; production is unaffected because `get_stock_list("csi")`
  does populate via Zzshare under this same config (verified). Related
  operational note: disabling akshare leaves `STOCK_LIST` depending on
  Zzshare + Zhitu alone, so they become a single point of failure for
  every `/stocks/{code}/*` endpoint.
- `TRADE_CALENDAR_START_YEAR` — start year for `get_trade_calendar` (zzshare + myquant); legacy `MYQUANT_CALENDAR_START_YEAR` still honored. Default: `1990` (matches akshare upstream's empirical min).
- `TRADE_CALENDAR_END_YEAR` — end year for `get_trade_calendar` (zzshare + myquant); defaults to current year.
- `CACHE_TTL_STOCK_INTRADAY` — minute-line cache TTL in seconds (default: `30`).
- `CACHE_TTL_STOCK_INFO` — 公司画像 (`StockInfoResponse`) cache TTL in seconds (default: `3600`).
- `CACHE_TTL_STOCK_FINANCIAL` — 财务快照/历史/主营构成 cache TTL in seconds (default: `86400`; 财报表按季披露, 24h 足够捕捉新披露).

## Anti-Patterns to Avoid

- **Don't** put all code in one file — split fetchers into separate modules
- **Don't** use verbose Hungarian notation like `_stock_name_cache_lock` — use `_lock` on the cache dict itself
- **Don't** mix inline imports and top-level imports inconsistently
- **Don't** add features not needed for core data fetching (defer fundamental data, sentiment, etc.)
- **Don't** create deeply nested manager hierarchies — one `DataFetcherManager` is sufficient
- **Don't** hardcode a specific fetcher class (e.g. `AkshareFetcher()`) in `DataFetcherManager` methods. The Hard rule under *Capability-Based Routing* above is the canonical statement; this list just mirrors it for grep-ability.
- **Don't** cache realtime quote data in SQLite — the `stock_board` and `stock_board_membership` tables store metadata only (code, name, type, timestamps). Quote/price data is always fetched live from the API.
- **Don't** re-introduce a process-wide (module-level) SQLite connection, and don't hoist `get_connection()`'s return value into a module global or an object attribute that outlives one thread. `get_connection()` is per-thread by design (P3, 2026-09-14): `sqlite3` carries a **statement cache per connection** and `sqlite3.Row` holds a live reference to its statement's column-name → index map, so two threads calling `execute()` on one connection race on that map. That race raised `IndexError: tuple index out of range` on plain `row["board_code"]` lookups in production (`/stocks/{code}/boards` → `persistence/board.py::_read_membership_entries`), and could also resolve a column to the wrong value. WAL + `busy_timeout` do **not** help — the corruption is in Python-level row bookkeeping, not SQLite locking. Pinned by `tests/test_db_concurrency_pragma.py`.
- **Don't** put indicator math inside a `BaseFetcher` or anywhere in the fetcher layer. The fetcher's job is to deliver a clean standardized K-line DataFrame; the indicator service's job is to enrich it.
- **Don't** write `options.get(key) or default` for numeric/float option keys — when `key=0` is a valid value, the `or` treats it as missing. Use `options.get(key, default)` so `0` flows through.
- **Don't** re-introduce inline MA/EMA/WMA calculations in the fetcher path. If you need a moving average on K-line data, ask the indicator service via `?indicators=ma` (or compute it downstream of the API).
- **Don't** reorder decorators on a route. The required order is `@router.get → @endpoint_meta → @map_errors → @cache_endpoint → def|async def` (`@endpoint_meta` OUTER relative to `@map_errors`/`@cache_endpoint`, INNER relative to `@router.get`; see `api/routes/news.py:135`). This works only because `endpoint_meta.deco` returns the original `func`, so `route.endpoint` IS the `REGISTRY` key. Break either and the route silently vanishes from the explorer manifest — no error. (`explorer/manifest.py::_lookup_registry` walks `__wrapped__` defensively, but that path is unused today.)
- **Don't** wrap an `async def` route handler in a *sync* decorator, and don't "simplify" `map_errors` back to a single sync wrapper. `map_errors` branches on `inspect.iscoroutinefunction` and returns an `async def` wrapper for coroutine handlers precisely so the `await` happens **inside** its try/except. A sync wrapper still passes the happy path — FastAPI decides whether to await by unwrapping `__wrapped__`, so the coroutine does run — but it runs at FastAPI's `await` site, outside the try/except, so `DataFetchError→503` / `ValueError→400` / generic `→500 {"error":"internal_error"}` all silently degrade to a plain-text 500. That hole sat undetected on `/agent/market-recap` + `/agent/correlation/matrix` from 2026-09-03 and hit `/agent/market-stats` the moment it went async (2026-09-10). Pinned by `tests/test_map_errors_async_handlers.py` — its structural test fails for any route whose decorator stack flips sync↔coroutine.
- **Don't** add a `DataCapability` flag without declaring intent — every flag must be in `CAPABILITY_TO_METHOD` (maps to a fetcher method). `tests/test_capability_method_map.py` enforces this (test-only — startup sanity walk removed in b85ed88; `_validate_manifest_invariants` still warns about fetcher_method overrides, missing `@endpoint_meta`, and missing tag titles).
- **Don't** override `@endpoint_meta(fetcher_method=...)` with a method name that doesn't exist on any fetcher class — startup sanity check warns but the manifest will silently produce a misleading Stage 2 entry.
- **Don't** leak the outbound `ts_code` / `_to_xxx_ts_code` suffix into an inbound API response. The server's canonical stock_code format is **bare 6-digit** (e.g. `000034`, `600519`), enforced by `normalize_stock_code()`. Per-upstream protocol formats (Tushare `000034.SZ`, Baostock `sh.600519`, Yfinance `600519.SS`, Zhitu `600519.SH`) are an **outbound-only** concern — they live in helpers like `_to_zzshare_ts_code` / `to_tushare_format` / `to_baostock_code` that are called RIGHT BEFORE the SDK call. On the response side, always return the bare 6-digit (e.g. `ts_code.split(".")[0]`). Forgetting the inbound/outbound boundary is exactly how `ZzshareFetcher.get_board_stocks` / `get_daily_dragon_tiger` / `get_hot_topics` ended up returning `000034.SZ` instead of `000034` (fixed 2026-06-25). Same rule applies to HK (`HK00700`) and US (`AAPL`) codes — they keep their canonical form, never get re-suffixed.
- **Don't** let a fetcher reach into a peer fetcher's package internals — even clean imports like `from akshare.datasets import get_ths_js` or `from akshare.utils import demjson` invert the dependency direction between fetchers (they're peers, not a utility layer). If fetcher X needs to vendor an upstream asset (e.g. THS's `ths.js` JS blob), copy it into `stock_data/data_provider/fetchers/<x>_assets/` (a sub-package under X's directory, must have `__init__.py`) and bundle via `[tool.hatch.build.targets.wheel.force-include]` in `pyproject.toml`. Build-time helpers (e.g. `tools/vendor_ths_js.py`) are the only place allowed to touch a peer fetcher's vendored assets to refresh them; server runtime MUST stay peer-decoupled. See [[extend-not-spawn-fetcher]] + [[vendor-not-peer-import]].
- **Don't** raise `ValueError` (or any input-validation error) inside a
  fetcher data method. `_with_failover` catches EVERY exception from a
  fetcher leg and folds the chain's failures into `DataFetchError` → 503
  (`manager.py` `except Exception: ... continue`), so a fetcher-side
  ValueError for bad user input silently degrades a 400 into a 503.
  Parameter validation (date formats, enum values, availability checks)
  belongs in the route handler body, where `map_errors`'s
  ValueError→400 / HTTPException-passthrough actually applies
  (precedent: `routes/stocks.py::_fin_query_date`, spec 2026-10-08 §6).
  The one legit fetcher exception language is `DataFetchError`.
- **Don't** invoke any OpenSpec skill in this project (`openspec-explore` / `opsx:explore`, `openspec-propose` / `opsx:propose`, `openspec-apply-change` / `opsx:apply`, `openspec-archive-change` / `opsx:archive`, `openspec-sync-specs` / `opsx:sync`). The project uses Superpowers + CLAUDE.md + `/control/api-manifest` as its spec substrate; OpenSpec is reserved for new projects. See **Skill Discipline** below for scope, rationale, and enforcement.
- **Don't** treat `data_source` on `/boards/{code}/stocks` as the user's fetcher choice — it is `'persistence'` on any cache hit. That is now an unambiguous statement about *content* (the cache is keyed per source), but it still says nothing about which fetcher served. Use `effective_source` for that; since the 2026-09-11 split it always equals `query_source`, so it is only informative about the THS tier.
- **Don't** use a bare `code` / `type` / `cid` key for a **board row dict** on the board path. Rows use `board_code` / `board_type` / `ths_cid` (spec §5.1); the same `code` key meant `cid` in ThsFetcher and `platecode` in `update_cached_boards`, which is how the two code spaces got conflated. `code` / `type` remain correct **only** as the public response field names (`BoardInfo`, `StockBoardInfo`, and dicts built at the response boundary) — `tests/test_board_naming_contract.py` pins the row side.
- **Don't** put a THS platecode into `ths_cid`, or any non-cid value at all. `_is_ths_cid` guards every write; the legacy 110 rows with `cid == code == 885xxx/886xxx` were nulled in the 2026-09-11 CSV split.
- **Don't** re-introduce a `zzshare ↔ ths` alias on any board endpoint. `?source=zzshare` is a first-class source serving zzshare's own rows; aliasing it served one source's data under another source's label and made the 55k zzshare membership rows unreachable.
- **Don't** trust `stocks.length == top_n` as evidence that the board has exactly N members — it could mean truncation (THS upstream 50-stock login wall). Always read `quote_truncated` and `quote_total_in_board` together. (2026-07-13)
- **Don't** reintroduce `manager.get_stock_list(market, refresh=False)` in `persistence/stock_list.py::get_stock_name`'s cold-cache auto-warm branch. That method does NOT exist on `DataFetcherManager` (the public name is `get_all_stocks`); the `AttributeError` is silently swallowed by `except Exception: pass`, so the DB stays empty and every cold-cache request 400s. Use the persistence-level `get_stock_list(market, manager=manager)` (same file, line 105), which already wires fetch + `update_cached_stocks`. Likewise **don't** collapse `_reject_invalid_stock_code`'s two message branches into one template — the "Index X is not supported..." wording is correct ONLY when `is_index_code(code)` is true; for genuinely-unknown codes the helper emits "Stock code X was not found..." (see Standardized Data Schema → "/stocks/{code}/* 400 contract"). (2026-07-23)
- **Don't** 在 fetcher 层 hardcode "今日 partial bar" 合并逻辑；统一在 K-line route 层 helper 走。Fetcher 层的"今日 bar"逻辑会跨 fetcher 行为不一致，并绕过 manager 的短路与熔断保护。统一在 `api/routes/helpers.py::_maybe_merge_today_bar` 触发（见 [K-line today's partial bar](#k-line-todays-partial-bar)）。
- **Don't** 把 `_maybe_merge_today_bar` 挪回 `compute()` 之后。顺序错了会有两个后果：今日实时数据不参与指标计算（与契约冲突），且拼接行产生的 `NaN` 会 400 掉整个响应。同理 **Don't** 用 `row.get("indicators") or {}` —— `nan` 是真值，必须 `isinstance(ind, dict)`。
- **Don't** 在 `days` 移除后又把它加回 `/kline`。`days` 的多义性是本次重构要消灭的根因（d/w/m 是日历窗口、minute 是 bar 数）。公开契约固定为 `start_date`（必填）+ `end_date`（默认 today）。Agent 端点若需要"最近 N 天"的便利入口，保留其 `days` 但内部经 `_days_to_window` 转成显式日期再调 manager，不得让 `days` 泄漏回 `/kline` 层。
- **Don't** 把 `_maybe_merge_today_bar` 今日 bar 的 `date` 写成 `str`。fetcher 返回的 `date` 列是 `datetime64[ns]`，`pd.concat` 一个 `str` 今日行会把整列降级为 `object`，使 `_finalize_kline` 的 `df["date"] >= pd.Timestamp(...)` 抛 `TypeError`。今日行必须写 `pd.Timestamp(today_str)`（见 helpers.py `_maybe_merge_today_bar` 第 8 步）。

## Skill Discipline

This project's spec substrate is `CLAUDE.md` + module docstrings + `/control/api-manifest` + pytest fixtures. OpenSpec is **not** in scope here — it is reserved for new projects that start from scratch and need a spec that grows alongside the code.

**Superpowers skills (in scope):** brainstorming, test-driven-development, verification-before-completion, code-review, systematic-debugging, dispatching-parallel-agents, executing-plans, writing-skills, and any other session-internal discipline skill that does not write spec artifacts into the repo.

**OpenSpec skills (blocked — both naming variants):**
- `openspec-explore` / `opsx:explore`
- `openspec-propose` / `opsx:propose`
- `openspec-apply-change` / `opsx:apply`
- `openspec-archive-change` / `opsx:archive`
- `openspec-sync-specs` / `opsx:sync`

**Enforcement (belt + suspenders):**
- **Intent layer (this section)** — every session reads CLAUDE.md and sees the rule, so the model does not try to invoke these skills even when the system reminder lists them as available.
- **Structural layer** — `.claude/settings.json` has a `PreToolUse` hook on the `Skill` tool matcher that exits non-zero when the skill name matches `^openspec-` or `^opsx:`, so the call physically cannot reach the Skill tool. Project-local: new projects are unaffected.

**When the situation feels "perfect for OpenSpec":** stop and reconsider. This project is mature; retro-fitting OpenSpec is high cost and half-applied OpenSpec is worse than no OpenSpec. If a future change genuinely breaks the assumption that CLAUDE.md + manifest + docstring are sufficient (e.g. capability drift across multiple fetchers, or AI-agent-facing contracts that need machine-readable spec), raise it with the user before enabling OpenSpec for that specific change — do not enable it unilaterally.
