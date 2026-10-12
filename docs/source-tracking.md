# `source` field tracking — coverage matrix

Read this when adding an endpoint that must report which fetcher served it,
or when auditing why a response's `source` is `""` / `null` / `"persistence"`.
Extracted from CLAUDE.md 2026-08-27; the resident spec keeps the three-value
summary and points here for the per-endpoint matrix.

所有响应都包含 `source: str` 字段, 取值:
- **fetcher 名** (e.g. `tushare`, `akshare`, `eastmoney`): 实时从上游拉取
- **fetcher 名**: API TTLCache 命中时, 保留写入时的 fetcher (Pydantic 字段自然带过去, 无需额外代码)
- **`"persistence"`**: 从 SQLite 持久化层读取 (历史数据 / 板块列表 / 交易日历等)

`source` 为可选字段, `default=""`. 旧 client 可忽略.

## 覆盖矩阵

| Endpoint 类型 | 实时拉取 / 缓存命中 | SQLite persistence |
|---|---|---|
| K线 / 分时 / 实时行情 / 指数 | fetcher 名 (e.g. `tushare`, `akshare`) | n/a |
| 龙虎榜 / 融资融券 / 大宗交易 / 资金流 / 研报 / 公告 等 | fetcher 名 (e.g. `eastmoney`, `cninfo`, `ths`) | n/a (每次 fetch) |
| 板块清单 | 用户传入 `source`; fetcher 名 (fetch 时) | `"persistence"` (缓存命中) |
| 板块成分股 | 用户传入 `source`; fetcher 名 (fetch 时) | `"persistence"` (缓存命中) |
| 涨跌停 / 股票列表 / 交易日历 | fetcher 名 (refresh 时) | `"persistence"` (缓存命中) |
| `/boards/relationships` | n/a (纯 persistence 读取, 从不调 fetcher) | **回显请求的 `source`** (非 `"persistence"`) — 见下方例外说明 |
| `/stocks/{code}/financials` · `/financials/history` | fetcher 名 (e.g. `ZzshareFetcher`, `ZhituFetcher`, `ThsFetcher`)；**全链为空 → `""` + null 字段** (非 `"persistence"`)。北交所由 `ThsFetcher` 兜底 (zzshare 财务表 BJ 零行、zhitu `/hs/fin/*` 对 BJ 404) | n/a |
| `/stocks/{code}/business-composition` | fetcher 名 (e.g. `EastMoneyFetcher`, `ThsFetcher` 备源) | n/a |
| `/stocks/{code}/ticks` | `ZhituFetcher`（单源；**停牌空日也署此名**——manager `([], "")` 成功路径由 `tick_daily` 回退补名） | `"persistence"`（历史日命中）；**两个闸门状态 (`non_trading_day`/`before_archive`) `source: null`** —— 无 serving fetcher，归"缺失"类 |
| `/agent/correlation/matrix` | 不跟踪 serving fetcher — stock label 恒为 `source: null`;board label 记录*请求的* source (`ths`/`eastmoney`, spec §2.3),非实际服务的 fetcher | n/a (compute-only — no top-level `source` field on `CorrelationMatrixResponse` because the response is a composite of multiple fetchers) |

> 注 (2026-10-08)：本表旧行的示例写小写 slug（`tushare`/`eastmoney`），但 `/stocks/*` 家族
> 路由实测直传 `fetcher.name`（CamelCase，`test_routes.py` 钉住）；`cls.py` 走
> `_derive_slug()` 出小写。仓库存在两种形态并存，新端点（财务三端点）跟随 **stocks 家族
> CamelCase** 先例；统一清理另行处理。

> `/stocks` 暴露 `source` 字段 (post-2026-07-29): 每个 list entry 的 source 是 metadata origin (akshare/zzshare/persistence) 或 quote fetcher (当 `?include_quote=true`)。`/calendar` 仍然不暴露 source (response model 无该字段)。

## Composite-response exception

Aggregation endpoints whose response is stitched from several fetchers
(`/agent/correlation/matrix`, `/agent/*/batch-profile`, `/agent/market-context`)
carry **no top-level `source`** — there is no single serving fetcher to name.
Per-item provenance, where it exists, lives on the item.

## Echo exception: `/boards/relationships`

`POST /api/v1/boards/relationships` is the one endpoint where a top-level
`source` field does **not** follow the three-value rule above. It emits the
**queried source's label** (e.g. `"ths"`), not `"persistence"` and not a
fetcher name.

Rationale: the endpoint reads the `stock_board_membership` table filtered by
source, and its purpose is "give me the `ths` slice of the relation". The
label identifies *which slice* was requested. Data always comes from
persistence, so a provenance reading would be wrong for every response.

Consequence for consumers: if you need to know the data came from SQLite,
that is unconditional — there is no fetcher path. If you need the request
echo, it is the same string you sent. Do not treat this field as evidence
that a fetcher named `ths` served the call.

(Added 2026-09-18. Rows carry no per-row `source` field by design — the
top-level echo is the only source signal on this response.)
