# API Reference

Full per-endpoint reference for the Stock Data Server. All paths are
versioned under `/api/v1/...` except `/healthz` (root-mounted). See the
main [README](README.md) for architecture, data-source routing, and
configuration. An interactive version is served at `/explorer/`.

## API Endpoints

All endpoints are versioned under `/api/v1/...` **except** `/healthz`,
which is mounted at the root (k8s/lb convention). The `/explorer/` UI
and `/control/*` management API are described under [API Explorer](README.md#api-explorer).

### Stock code aliases

The per-stock dragon-tiger, margin, block-trade, holder-num, dividend,
fund-flow, fund-flow/daily, reports, announcements, news, and boards routes
accept A-share codes such as `000001`, `SZ000001`, and `000001.SZ`.
The same forms are accepted in `stock_codes` for `POST /boards/relationships`
and in `codes` for `POST /agent/stocks/board-overlap` and
`POST /agent/stocks/batch-profile`. These routes use the six-digit code for
data lookups, cache keys, and stock codes in JSON and Markdown responses.

### Health Check

```bash
GET /healthz
```

Response (lightweight, default):
```json
{
  "status": "ok",
  "sources": null
}
```

Append `?details=true` to receive per-fetcher circuit-breaker state (a
list of `SourceHealth` objects). When all sources are unavailable the
status field is `"unhealthy"`; when at least one is open/half-open
it's `"degraded"`. The probe enumerates **all** `BaseFetcher` subclasses
(not just registered ones), so missing-config fetchers (Tushare/Zhitu
without their tokens) are surfaced with `available: false` and an
`unavailable_reason` — but only registered fetchers count toward
`ok/degraded/unhealthy`.

---

### Technical Indicators

The server ships with 14 pure-compute technical indicators. They are
attached to the K-line response via `?indicators=...` on
`/stocks/{code}/kline` and never hit the network — they transform the
K-line `DataFrame` in-process.

#### List available indicators

```bash
GET /api/v1/indicators
```

**Response:**
```json
{
  "indicators": [
    {
      "key": "ma",
      "input_shape": "closes",
      "default_options": {"periods": [5, 10, 20, 30, 60], "type": "sma"},
      "output_columns": ["ma5", "ma10", "ma20", "ma30", "ma60"],
      "default_lookback": 60
    },
    {
      "key": "macd",
      "input_shape": "closes",
      "default_options": {"short": 12, "long": 26, "signal": 9},
      "output_columns": ["macd_dif", "macd_dea", "macd_hist"],
      "default_lookback": 87
    },
    {
      "key": "kdj",
      "input_shape": "ohlcv",
      "default_options": {"period": 9, "kPeriod": 3, "dPeriod": 3},
      "output_columns": ["kdj_k", "kdj_d", "kdj_j"],
      "default_lookback": 18
    }
    /* ...11 more... */
  ]
}
```

Use the catalog for capability discovery — AI agents can introspect
what's available without reading source.

#### Attach indicators to K-line

```bash
# Stocks
GET /api/v1/stocks/600519/kline?start_date=2025-05-20&indicators=ma,macd,kdj,boll,rsi
# Indices (same query param, same behavior)
GET /api/v1/indices/000300/kline?start_date=2025-05-20&indicators=ma,macd,boll
```

**Supported indicators** (with their default `output_columns`):

| Key | Type | Inputs | Output columns | Lookback |
|-----|------|--------|----------------|----------|
| `ma` | SMA/EMA/WMA | closes | `ma5, ma10, ma20, ma30, ma60` | 60 |
| `macd` | 12/26/9 EMA diff | closes | `macd_dif, macd_dea, macd_hist` | 87 |
| `boll` | Bollinger Bands | closes | `boll_mid, boll_upper, boll_lower, boll_bandwidth` | 20 |
| `kdj` | Stochastic | ohlcv | `kdj_k, kdj_d, kdj_j` | 18 |
| `rsi` | Wilder's RSI | closes | `rsi_6, rsi_12, rsi_24` | 48 |
| `wr` | Williams %R | ohlcv | `wr_6, wr_10` | 10 |
| `bias` | 乖离率 | closes | `bias_6, bias_12, bias_24` | 24 |
| `cci` | Commodity Channel | ohlcv | `cci` | 14 |
| `atr` | Average True Range | ohlcv | `atr, tr` | 28 |
| `obv` | On-Balance Volume | ohlcv | `obv, obv_ma` | 1 |
| `roc` | Rate of Change | closes | `roc, roc_signal` | 12 |
| `dmi` | Directional Movement | ohlcv | `dmi_pdi, dmi_mdi, dmi_adx, dmi_adxr` | 56 |
| `sar` | Parabolic SAR | ohlcv | `sar, sar_trend, sar_ep, sar_af` | 5 |
| `kc` | Keltner Channel | ohlcv | `kc_mid, kc_upper, kc_lower, kc_width` | 60 |

**Per-bar `indicators` field** is `null` for any bar where the
indicator is not yet defined (insufficient lookback, NaN in input, or
range collapses to zero). For example, `macd_dif` first appears on
the 26th bar; `macd_dea` (signal line) only after 26+9 bars; `kdj_*`
only after 9 bars.

#### Auto lookback expansion

With `?indicators=`, the server extends the fetch window before `start_date`
using the indicator's lookback in bars, then slices the result to the requested
`[start_date, end_date]`. For A-share daily and minute bars it uses the cached
trading calendar when coverage is sufficient. The fetch window includes extra
sessions to allow for missing bars. Other requests use a calendar estimate with
room for market closures. An indicator can return `null` when available history
in the fetched window is insufficient, for example after a prolonged suspension.

> **The window is calendar-based** (no padding): the response contains the
> bars that fall inside `[start_date, end_date]` — for daily that is
> roughly 0.7× the calendar-day width, since weekends/holidays carry no
> bars. Ask for ~1.4× the calendar width of the bar count you want shown.

> **`days` was removed** (2026-09-14): its semantics differed by period —
> for daily/weekly/monthly it was a calendar window, for minute periods it
> collapsed to the last N bars, which was almost never what callers wanted.
> `start_date` is now required and says exactly what it means.

---

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `period` | string | `daily` | K-line period: `daily`, `weekly`, `monthly`, `1m`, `5m`, `15m`, `30m`, `60m` |
| `start_date` | string | **required** | Start date (YYYY-MM-DD) — lower bound of the response window. |
| `end_date` | string | null | End date (YYYY-MM-DD), defaults to today. |
| `adjust` | string | `` | Adjustment type: empty=不复权, `qfq`=前复权, `hfq`=后复权 |
| `indicators` | string | null | Comma-separated list of technical indicators to attach (see [Technical Indicators](#technical-indicators)) |

**Response (without `indicators`):**
```json
{
  "code": "600519",
  "name": "贵州茅台",
  "period": "daily",
  "data": [
    {
      "date": "2026-05-06",
      "open": 1680.0,
      "high": 1700.0,
      "low": 1670.0,
      "close": 1698.0,
      "volume": 1234567,
      "amount": 2087654321.0,
      "change_pct": 1.52
    }
  ]
}
```

> **Note:** the `indicators` field is **omitted from the response entirely**
> when `?indicators=` is not passed — instead of being present-but-null.
> To get per-bar indicator values, opt in with `?indicators=ma` (or any
> indicator set). `amount` and `change_pct` keep their original
> "null when missing" behavior.

**Response (with `?indicators=ma,macd,kdj,boll`):**
```json
{
  "code": "600519",
  "name": "贵州茅台",
  "period": "daily",
  "data": [
    {
      "date": "2026-05-26",
      "open": 1698.0,
      "high": 1712.0,
      "low": 1695.0,
      "close": 1708.0,
      "volume": 1234567,
      "amount": 2100000000.0,
      "change_pct": 0.59,
      "ma5": 1701.0,
      "ma10": 1695.0,
      "ma20": 1678.0,
      "indicators": {
        "ma5": 1701.0, "ma10": 1695.0, "ma20": 1678.0, "ma30": 1665.0, "ma60": 1640.0,
        "macd_dif": 5.32, "macd_dea": 4.18, "macd_hist": 2.28,
        "kdj_k": 72.5, "kdj_d": 65.1, "kdj_j": 87.3,
        "boll_mid": 1695.0, "boll_upper": 1720.5, "boll_lower": 1669.5, "boll_bandwidth": 3.01
      }
    }
  ]
}
```

The server automatically fetches extra lookback bars when the
indicators need it (e.g. MACD needs ~87 bars to warm up) and then
slices the response back to the `[start_date, end_date]` window
you asked for.

---

### Get Historical K-line Data

The `GET /api/v1/stocks/{code}/kline` endpoint is fully documented
under [Technical Indicators](#technical-indicators) above (parameters,
auto-lookback expansion, with- and without-`?indicators=` response
shapes). Omit `?indicators=` to receive the slim per-bar payload shown
in the **Response (without `indicators`)** block; pass
`?indicators=ma,macd,kdj,boll` to attach per-bar values via the
`indicators` dict. The same endpoint serves minute data via
`?period=1m|5m|15m|30m|60m` (the period param replaces the legacy
`/intraday` route, which was removed when the K-line API was unified).

After the existing candidates fail, fuyao can serve A-share daily, weekly
and monthly bars, including Beijing-listed stocks. It sends unadjusted
prices by default and supports `qfq` and `hfq`. The effective request
window, including indicator lookback, must fit within ten years. Weekly
and monthly bars are dated at the end of their period and are included
only when that date falls in the requested window. Volume is in shares
and amount is in yuan. Missing per-bar change percentages are `null`.
A successful fallback reports `source: "FuyaoFetcher"`.
[fuyao stock prices](https://fuyao.aicubes.cn/docs/api-reference/prices/)

---

### Get Realtime Quote

```bash
GET /api/v1/stocks/{code}/quote
```

**Response:**
```json
{
  "code": "600519",
  "name": "贵州茅台",
  "source": "AkshareFetcher",
  "current_price": 1698.0,
  "change_amount": 25.5,
  "change_pct": 1.52,
  "open": 1680.0,
  "high": 1700.0,
  "low": 1670.0,
  "prev_close": 1672.5,
  "volume": 1234567,
  "amount": 2087654321.0
}
```

The last A-share quote candidate is fuyao. Its snapshot supplies the
latest price, change amount and percentage, open, high, low, previous
close, volume in shares and amount in yuan.
Unavailable valuation, market cap, limit-price and turnover-rate fields
are `null`. A successful fallback reports `source: "FuyaoFetcher"`.
The snapshot readiness timestamp is upstream metadata.
[fuyao stock snapshots](https://fuyao.aicubes.cn/docs/api-reference/prices/#行情快照)

**400 contract** (post-2026-07-23): the route raises 400 via
`_reject_invalid_stock_code` (`api/routes/helpers.py`) when
`stock_list.get_stock_name(code)` returns empty. The message branches on
`is_index_code(code)`:

- `True` (code in `CSI_INDEX_MAP`, e.g. `000001`, `000300`):
  `"Index {code} is not supported via this endpoint. Use /indices/{code}/quote instead."` —
  caller likely wanted `/indices/...`; follow the redirect hint.
- `False` (typo / delisted / unknown market tag):
  `"Stock code {code} was not found in the stock list."` —
  genuine not-found; no redirect.

The same contract applies to `/stocks/{code}/kline`. Pinned by
`tests/test_routes.py::TestKline::{test_kline_invalid_stock,test_kline_index_coded_input_redirects_message,test_kline_unknown_code_gets_not_found_message}` (the helper is shared between the two routes).

**Cold-cache note:** the first call after a fresh `stock_list` table (or
`STOCK_DB_INIT=true` reset) may add 1-3 s for a one-shot upstream
`manager.get_all_stocks` warm; subsequent hits use SQLite directly.

---

### Company Profile (公司画像)

```bash
GET /api/v1/stocks/{code}/info
```

A-share only. Fetches rich company profile (industry, listing date,
registered capital, executives, business scope, etc.) via
`STOCK_INFO` capability — Zhitu (P5) → Myquant (P9) failover.
Cached in-process for `CACHE_TTL_STOCK_INFO` (default 3600s).

**Response (excerpt):**
```json
{
  "code": "600519",
  "name": "贵州茅台",
  "exchange": "SH",
  "industry": "白酒",
  "listing_date": "2001-08-27",
  "total_share": 1256000000,
  "float_share": 1256000000,
  "reg_capital": 1256000000,
  "source": "ZhituFetcher"
}
```

`exchange` is `"SH"` / `"SZ"` / `"BJ"` when known (Zhitu / Myquant
populate it) and `null` otherwise (Baostock / Akshare do not).

---

### Get Stock Intraday Data

Minute-level (intraday) data is served via the unified K-line endpoint
with `period=1m|5m|15m|30m|60m`. There is no separate `/intraday` route.

```bash
GET /api/v1/stocks/600519/kline?period=5m&start_date=2026-09-12
GET /api/v1/indices/000300/kline?period=15m&start_date=2026-09-12
```

The `period` values `1m/5m/15m/30m/60m` select minute granularity; the
rest of the response shape matches the daily K-line response
(per-bar `time` replaces `date`). For minute periods, `start_date`/`end_date`
are a **calendar-day window** — `start_date=2026-09-09&end_date=2026-09-13`
returns all 5-minute bars across those 5 trading days (~240 bars), NOT 5
bars. `adjust` is accepted but only Akshare 1m rejects it; Zzshare also
rejects minute+adjust upstream. A-share stocks and CSI indices support
minute periods; US/HK stocks and US indices do not.

---

### Per-Stock News Feed

```bash
GET /api/v1/stocks/{code}/news?limit=20
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `limit` | int | 20 | Item count (1-100) |

The default `STOCK_NEWS` order is EastMoney → fuyao → THS. fuyao is
available when `FUYAO_TOKEN` is set and `FUYAO_ENABLED` is enabled (the
default). Empty results and failed requests continue to the next provider.
`source` identifies the fetcher that supplied `data`. When every available
provider returns an empty list, the response has `data: []` and an empty
`source`.

fuyao queries A shares on the Shanghai, Shenzhen, and Beijing exchanges.
It follows the upstream cursor and deduplicates by article ID before
applying `limit`. It uses the publisher as `media_name` and converts the
publication timestamp to Shanghai local time. A failed continuation page
or a repeated cursor triggers failover. [fuyao stock news API](https://fuyao.aicubes.cn/docs/api-reference/news-stock-timeline/)

Each item includes a string `summary`. fuyao passes through the upstream
summary. Items from the current EastMoney and THS feeds, and any item whose
upstream omits the summary or returns null, use an empty string.

Responses are cached in-process by stock code and `limit` for 300 seconds
by default (`CACHE_TTL_NEWS_SEARCH`). This endpoint takes a stock code
directly. `/news/search` takes a keyword or stock name.

> The THS failover leg's upstream only reports a date, so its
> `publish_time` equals `publish_date` rather than inventing a time.
> See [publish_date vs publish_time](#publish_date-vs-publish_time).

```json
{
  "code": "600519",
  "data": [
    {
      "title": "贵州茅台一季度业绩超预期",
      "url": "https://finance.eastmoney.com/news/...",
      "publish_date": "2026-05-20",
      "publish_time": "2026-05-20 09:31:00",
      "source_domain": "finance.eastmoney.com",
      "media_name": "CMS",
      "summary": ""
    }
  ],
  "total": 20,
  "limit": 20,
  "source": "EastMoneyFetcher"
}
```

> Corrected 2026-10-08: this example previously showed only
> `publish_time` (then a stale field name — the schema declares
> `publish_date`) and omitted `media_name`.

---

### Trade Calendar

```bash
GET /api/v1/calendar
GET /api/v1/calendar?refresh=true
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `refresh` | bool | `false` | Force fetch latest from upstream |

**Response:**
```json
{
  "trade_dates": ["2026-05-07", "2026-05-08"],
  "latest_date": "2026-05-08",
  "total": 2
}
```

The default refresh order is Zzshare → Akshare → Myquant → fuyao. The
endpoint reads from SQLite when the cache reaches today's Shanghai date.
It tries to refresh when the cache is empty or ends before today, or when
`refresh=true`. A failed upstream refresh falls back to any saved dates.

The [fuyao calendar](https://fuyao.aicubes.cn/docs/api-reference/calendar/)
requests January 1, 1990 through December 31 of the current Shanghai year
by default. Set `TRADE_CALENDAR_START_YEAR` or `TRADE_CALENDAR_END_YEAR` to
change the requested years. The response contains only trading dates
reported by the upstream, including future dates it supplies in the
requested range. A failed segment, a detected coverage gap, or a result
that would remove known sessions keeps the current SQLite calendar in
place. A legacy cache containing dates before the first mainland exchange
opened can have its historical dates through 2012 corrected by fuyao
when the historical range is covered.

---

### Index APIs

Index data is served via dedicated `/indices/` endpoints (separate from stocks).

#### Index Realtime Quote

```bash
GET /api/v1/indices/{index_code}/quote
```

**Response:**
```json
{
  "code": "000300",
  "name": "沪深300",
  "source": "akshare",
  "current_price": 4833.52,
  "change_amount": -26.07,
  "change_pct": -0.536,
  "open": 4836.33,
  "high": 4868.60,
  "low": 4806.15,
  "prev_close": 4859.59,
  "volume": 239077587,
  "amount": 733452822624.0
}
```

For standard A-share indices, fuyao is also the last quote candidate and
reports `source: "FuyaoFetcher"`. Index and stock routes resolve their own
symbols. For example, the index route queries `000001.SH` for 上证指数, and
the stock route queries `000001.SZ` for 平安银行.

#### Index Historical K-line

```bash
GET /api/v1/indices/{index_code}/kline?period=daily&start_date=2026-08-01&end_date=2026-09-13
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `period` | string | `daily` | K-line period: `daily`, `weekly`, `monthly` |
| `start_date` | string | **required** | Start date (YYYY-MM-DD) — lower bound of the response window (same semantics as `/stocks/{code}/kline`). |
| `end_date` | string | null | End date (YYYY-MM-DD), defaults to today |
| `indicators` | string | null | Comma-separated list of technical indicators to attach (see [Technical Indicators](#technical-indicators)). Same semantics as `/stocks/{code}/kline`. |

fuyao contributes unadjusted daily bars for standard A-share indices only.
The effective window, including indicator lookback, must fit between
Shanghai's current date and the same local date five years earlier.
The existing chains serve other index periods and the Hong Kong and US
markets. fuyao requires `FUYAO_TOKEN`, and `FUYAO_ENABLED=false` disables it.
[fuyao index prices and snapshots](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/)

#### Index Intradaday (Minute-Level)

Minute-level data for CSI indices is served via the unified K-line
endpoint with `period=5m|15m|30m|60m` (1m is not supported for indices).

```bash
GET /api/v1/indices/000300/kline?period=5m&start_date=2026-09-12&end_date=2026-09-13
```

---

### List All Available Indices

```bash
GET /api/v1/indices
```

**Response:**
```json
[
  {"code": "000300", "name": "沪深300", "market": "csi"},
  {"code": "000001", "name": "上证指数", "market": "csi"},
  {"code": "399001", "name": "深证成指", "market": "csi"},
  {"code": "HSI", "name": "恒生指数", "market": "hk"},
  {"code": "HSCE", "name": "恒生中国企业指数", "market": "hk"},
  {"code": "SPX", "name": "S&P 500", "market": "us"},
  {"code": "DJI", "name": "Dow Jones Industrial Average", "market": "us"},
  {"code": "IXIC", "name": "Nasdaq Composite", "market": "us"}
]
```

**Market values:** `csi` (A股指数), `hk` (港股指数), `us` (美股指数)

---

### Shanghai and Shenzhen Listed ETFs

The ETF catalog supplies the listing exchange and validates ETF codes for the quote
and K-line endpoints. Both accept six digits (`510500`, `159957`) or an exchange
alias such as `510500.SH`, `SH510500`, or `159957.SZ`. An explicit exchange must
match the directory. Responses use the six-digit code.

#### ETF catalog

```http
GET /api/v1/etfs
```

The response contains the selected provider's directory sorted by code and exchange.
When a code is absent from that directory, quote and K-line requests also check an
available backup directory. This example shows two entries.

```json
{
  "source": "zhitu",
  "etfs": [
    {"code": "159957", "name": "创业板ETF华夏", "exchange": "SZ"},
    {"code": "510500", "name": "中证500ETF南方", "exchange": "SH"}
  ]
}
```

#### ETF quote

```http
GET /api/v1/etfs/510500.SH/quote
```

Returns the latest available trading snapshot using the [quote fields](#get-realtime-quote),
with the ETF name from the catalog and the snapshot provider in `source`. Volume is
in ETF shares (`volume_unit: "share"`) and `amount` is in CNY. Percentages are
in percentage points, so `-1.0152` represents `-1.0152%`. Missing fields
are `null`. This includes stock valuation fields and a Zhitu turnover rate of
zero when the same snapshot reports positive trading volume or amount.

Zhitu and fuyao serve the catalog and quote independently, in configured priority
order. Snapshot timestamps are checked against Shanghai trading hours. An older
snapshot triggers fallback, and the latest valid snapshot is still returned when
no provider has a fresher one. A valid ETF with no available quote returns `404 not_found`
when the providers confirm the absence of a quote. An upstream failure with no
usable fallback returns `503 data_unavailable`.

#### ETF daily K-line

```http
GET /api/v1/etfs/159957.SZ/kline?start_date=2026-12-10&end_date=2026-12-11
```

Use inclusive Shanghai dates in `YYYY-MM-DD` format. `start_date` is
required and `end_date` defaults to the current date in Shanghai. The supported
values are `period=daily` and `adjust=qfq` (both defaults). The response uses the
[historical K-line fields](#get-historical-k-line-data) with `adjust: "qfq"`,
`period: "daily"`, and `frequency: "d"` on each bar.

fuyao supplies forward-adjusted OHLC and up to about five years of history.
The API returns available bars within the requested dates in ascending order.
The bars use the provider's historical series, including today's bar when it is
available there. `amount` and `change_pct` are `null` when the corresponding
historical fields are unavailable. A confirmed empty window returns `200` with
`data: []` and `source: "fuyao"`. The manager routes this request only to
providers with a confirmed forward-adjusted ETF daily series.

Malformed codes, codes absent from the catalog, wrong exchanges, and invalid
date ranges return `400`. Omitting `start_date` or requesting an unsupported
`period` or `adjust` returns `422`. Unavailable catalog or historical data
providers return `503 data_unavailable`. The ETF caches preserve source
attribution and are isolated from the stock and index caches.

[Zhitu fund market API](https://www.zhituapi.cn/fundmarketapi.html),
[fuyao ticker directory](https://fuyao.aicubes.cn/docs/api-reference/ticker-list/),
[fuyao fund market API](https://fuyao.aicubes.cn/docs/api-reference/fund-market/)

---

### List All Stocks (with local cache)

```bash
GET /api/v1/stocks?market=csi
GET /api/v1/stocks?market=csi&offset=0&limit=100
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `market` | string | Required | Market: `csi` (A股), `hk` (港股), `us` (美股) |
| `include_quote` | bool | `false` | Include a full-market realtime quote snapshot, available for `csi` |
| `sort_by` | string | — | Quote field for sorting. Requires `include_quote=true` |
| `sort_order` | string | `desc` | `asc` or `desc` |
| `offset` | int | 0 | Pagination offset |
| `limit` | int | 100 | Page size (1–10,000) |

> **Note:** A-shares are exposed as `csi`. The legacy `cn` tag is an
> internal fetcher convention and is NOT a valid value here.

**Response:**
```json
[
  {"code": "000001", "name": "平安银行", "market": "csi", "exchange": "SZ"},
  {"code": "000002", "name": "万科A", "market": "csi", "exchange": "SZ"},
  {"code": "600519", "name": "贵州茅台", "market": "csi", "exchange": "SH"}
]
```

For A-shares, `code` is a six-digit string with leading zeroes preserved.
`exchange` is `"SH"` / `"SZ"` / `"BJ"` when known, else `null`.

The metadata list refreshes per market on the first call of the day and
when its SQLite cache is empty. For A-shares, the default order is Zzshare →
Akshare → Zhitu → Myquant → fuyao. A failed refresh serves the saved list
for the requested market, when available. Item `source` identifies the serving
fetcher by class name or is `"persistence"` for a SQLite read. The route
rejects the `refresh` query parameter.

The [fuyao ticker list](https://fuyao.aicubes.cn/docs/api-reference/ticker-list/)
provides A-share metadata for Shanghai, Shenzhen, and Beijing. It replaces the
cached A-share list after all pages have been validated and all three
exchanges are represented. The upstream reports the end of pagination with
a short page and supplies no total for comparison. The adapter excludes
records with a future listing date or a past end or last trading date
when supplied. Beijing codes are returned as supplied, including the
`920xxx` series.

For `include_quote=true`, fuyao follows the existing A-share snapshot
providers. It validates the reported total, identities, order and
Shanghai session readiness across every upstream page before the shared
session cache can reuse the result. Page readiness times can differ.
Stock rows without a latest price are omitted, and names come from
cached stock metadata when available. Sorting and client pagination
apply to the assembled priced quotes. The row source is `"FuyaoFetcher"`
when its snapshot serves the request.

**Cached data location:** `stock_data/stock_cache.db` (SQLite). Override via `STOCK_CACHE_DB_PATH` environment variable. See [Persistence](README.md#persistence-on-disk-sqlite-store) in the README.

---

### Board Data (Concept / Industry / Index / Special)

Board endpoints are **source-routed** — the `source` query parameter is
**required** and selects the fetcher backend. Different sources use
incompatible board classification systems (EastMoney: concept/industry;
Zhitu: type × subtype), so failover between sources is intentionally
not supported.

**Available source labels (post 2026-09-11 split):**
- `ths` — ThsFetcher (concept + industry; d/w/m/1m/5m/15m/30m/60m K-line)
- `zzshare` — ZzshareFetcher (concept + industry; its own 801xxx/803xxx/710xxx/883xxx board_code space; no K-line)
- `eastmoney` — EastMoneyFetcher (concept + industry only; no index/special classification upstream; d/w/m/5m/15m/30m/60m K-line, no 1m)
- `zhitu` — ZhituFetcher (concept / industry / index / special; no K-line)

**`zzshare` is a first-class source** (since 2026-09-11) — there are no aliases left:
- `/boards` and `/boards/{code}/stocks` — valid, serves zzshare's own rows.
- `/stocks/{code}/boards` — valid. ZzshareFetcher has no reverse-lookup
  upstream, so `?source=zzshare` reads the persistence layer only; a cold
  index surfaces in `cold_sources`. Omitting `?source=` aggregates all four
  sources, zzshare included.
- `/boards/{code}/history` — **400 `invalid_source`.** ZzshareFetcher has no
  K-line implementation (upstream `plate_kline` only supports 883957
  同花顺全A). It used to be silently aliased to `ths`.

```bash
# Board list (concept / industry / index / special)
GET /api/v1/boards?type=concept&source=ths
GET /api/v1/boards?type=industry&source=eastmoney&include_quote=true
GET /api/v1/boards?type=industry&source=zhitu&subtype=申万行业
GET /api/v1/boards?type=concept&source=ths&subtype=同花顺概念

# Board stocks
GET /api/v1/boards/BK1048/stocks?source=eastmoney
GET /api/v1/boards/BK1048/stocks?source=ths&include_quote=true

# Stock → boards mapping (multi-source; default = all valid sources)
GET /api/v1/stocks/000001/boards?source=ths
GET /api/v1/stocks/000001/boards?source=zhitu&type=concept&subtype=热门概念
GET /api/v1/stocks/000001/boards?source=ths,eastmoney,zhitu   # multi-source aggregation

# Board K-line (THS: 8 frequencies, board_type required; EastMoney: 7 frequencies, no 1m)
GET /api/v1/boards/BK1048/history?source=eastmoney&frequency=d
GET /api/v1/boards/881270/history?source=ths&frequency=1m&board_type=industry
```

**Parameters for `GET /boards`:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `type` | string | null (all) | Board type: `concept`, `industry`, `index`, `special`. Omit to query every type the source exposes (fan-out internally). Per-source coverage: `ths` supports `concept`+`industry` only (code prefix `885xxx`/`881xxx`); `eastmoney` supports `concept`+`industry` only (no index/special upstream); `zhitu` supports all 4 types. `?type=index`/`?type=special` returns 400 on `source=ths` or `source=eastmoney`. |
| `source` | string | Required | Data source: `ths`, `eastmoney`, or `zhitu` |
| `subtype` | string | null | Source-specific subtype (e.g. `申万行业` for zhitu). Validated per (source, type) pair. |
| `include_quote` | bool | `false` | Include realtime price/change/market data (EastMoney only; ThsFetcher + Zhitu ignore) |
| `sort_by` | string | null | Sort by: `change_pct`, `volume`, `amount`, `price` (requires `include_quote=true`) |
| `sort_order` | string | `desc` | Sort order: `asc` or `desc` |
| `limit` | int | null | Max items (1-500) |
| `refresh` | bool | `false` | Force fetch latest from upstream |

**Board type coverage by source:**

| Type | `ths` | `eastmoney` | `zhitu` |
|---|---|---|---|
| `concept` | ✅ `同花顺概念` / `同花顺题材` | ✅ `concept` | ✅ `热门概念` / `概念板块` / `地域板块` |
| `industry` | ✅ `同花顺行业` | ✅ `industry` | ✅ `申万行业` / `申万二级` / `证监会行业` |
| `index` | ❌ | ❌ | ✅ `分类` / `指数成分` / `大盘指数` |
| `special` | ❌ | ❌ | ✅ `风险警示` / `次新股` / `沪港通` / `深港通` |

**Response (with `include_quote=false`, default):**
```json
{
  "source": "ths",
  "data": [
    {"code": "301558", "name": "互联网服务", "type": "concept", "subtype": "同花顺概念"},
    {"code": "881270", "name": "白酒", "type": "industry", "subtype": "同花顺行业"}
  ]
}
```

`source` here is the **actual origin** (fetcher name on cache miss;
`"persistence"` on cache hit). It does not always equal the user-supplied
`source` query param — one call per source, no merge and no alias. A
`?source=ths` response contains only ths rows; `?source=zzshare` only
zzshare rows.

> **`amount` unit (post-2026-09-11, D7/B):** every board-list source
> reports `amount` in **亿元** and declares it via `amount_unit: "yi"`.
> zzshare's `plates_rank` emits 元, so ZzshareFetcher converts at its own
> boundary (`/1e8`) rather than at a merge step — the old merge-time
> normalization was deleted with the merge. `amount_unit` is `null` when
> `include_quote=false` (no `amount` at all). Note this differs from the
> quote endpoints' `amount` (`/boards/{code}/quote`, batch-profile), which
> remains 元, and from `total_mv`, which has no THS counterpart and keeps
> its native 元 value.

**Response (with `include_quote=true`):**
```json
{
  "source": "EastMoneyFetcher",
  "data": [
    {
      "code": "BK1048",
      "name": "互联网服务",
      "type": "concept",
      "price": 1850.5,
      "change_pct": 2.35,
      "change_amount": 42.3,
      "volume": 52000000,
      "amount": 95800000000.0,
      "turnover_pct": 3.58,
      "total_mv": 2345000000000.0,
      "up_count": 45,
      "down_count": 12,
      "leading_stock": "科大讯飞",
      "leading_stock_pct": 8.5
    }
  ]
}
```

**Parameters for `GET /boards/{board_code}/stocks`:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `source` | string | Required | Data source: `ths`, `zzshare`, `eastmoney`, or `zhitu`. |
| `top_n` | int | `50` | Max rows (1-800). With `include_quote=true` it also selects the tier: <=50 uses the THS AJAX endpoint, >50 the F10 full-membership page (where `change_speed` / `free_float_shares` / `float_market_cap` are always `null`). |
| `sort_by` | string | null | Sort key, `include_quote=true` only. |
| `sort_order` | string | `desc` | `asc` / `desc`. |
| `include_quote` | bool | `false` | Include realtime quote fields (THS populates by default; EastMoney requires `true`; Zzshare/Zhitu emit no quote fields — affected fields are `null`, not omitted) |
| `refresh` | bool | `false` | Force fetch latest from upstream |

For THS F10 (`include_quote=true&top_n>50`), the server fills available quotes
for the full membership, sorts it, then applies `top_n`. Members with a missing
sort value appear last. `quote_total_in_board` reports the full F10 count and
`quote_truncated` indicates whether the limit excluded members. Only complete
membership fetches replace the persisted membership used by reverse lookups.
If an older quote request left a partial THS snapshot, refresh that board with
`?source=ths&include_quote=false&refresh=true`. A successful full fetch restores
the membership for both forward and reverse lookups.
If EastMoney constituent pagination is incomplete, the service preserves the
existing snapshot. A membership-only request can still use that cached list.

Three fields describe the source of the memberships.

- `query_source` — the user-supplied `?source=` value (canonicalized)
- `data_source` — the fetcher label on cache miss or `"persistence"` on cache hit
- `effective_source` — the fetcher that actually served. Since there is no
  cross-source fallback it always equals `query_source`; it only
  distinguishes legs within one source (THS AJAX <=50 / F10 >50). On a
  persistence hit it reports the row's own source (it used to hardcode `"ths"`).

With `source=ths&include_quote=true`, the separate `quote_source` identifies the
provider of the board-level quote. It uses the same complete-THS-first order as
`/boards/{code}/quote`. The nested `board.volume` is integer 万手 and
`board.amount` is 亿元. Member quotes and membership retain their own sources.

**Parameters for `GET /stocks/{stock_code}/boards`:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `source` | string | null (all) | Comma-separated sources (`ths,zzshare,eastmoney,zhitu`). Omit for all valid sources. |
| `type` | string | null | Filter by board type |
| `subtype` | string | null | Filter by source-specific subtype |

Multi-source aggregation: the response `source` field is `"merged"`
when more than one source is requested; the `cold_sources` array lists
sources with no cached data (the caller can decide whether to retry
against those sources — removed 2026-07-10; reverse lookup relies on
startup backfill or returns `cold_sources` on miss).

**Response (per `data[]` entry) — `data[]` carries 5 legacy + 7 live-enrichment fields:**

| Field | Type | Unit | Description |
|---|---|---|---|
| `code` | string | — | Board code (source-specific, e.g. `885595` for THS, `sw_yx` for zhitu) |
| `name` | string | — | Full board name (e.g. `"A股-申万行业-银行"`) |
| `type` | string | — | `concept` / `industry` / `index` / `special` |
| `subtype` | string | — | Source-specific subtype (ths=`同花顺概念` / zhitu=`申万行业`) |
| `source` | string | — | `ths` / `eastmoney` / `zhitu` — which fetcher supplied the entry |
| `change_pct` | float \| null | % | **THS only** — 板块涨跌幅 |
| `up_count` | int \| null | — | **THS only** — 上涨家数 |
| `down_count` | int \| null | — | **THS only** — 下跌家数 |
| `limit_up_count` | int \| null | — | **THS only** — 涨停家数; 上游 null 归 0（见下）。仅当该板块不在上游 payload 内时为 null |
| `limit_down_count` | int \| null | — | **THS only** — 跌停家数; 上游 null 归 0（见下）。仅当该板块不在上游 payload 内时为 null |
| `explain` | string \| null | — | **THS only** — 概念解析文本 (e.g. `"2022年8月23日公司互动回复：..."`) |
| `relevance` | int \| null | — | **THS only** — 关联度标签 (`2` = "走势最相关" UI tag, `0` = 普通) |

The 7 enrichment fields are populated only when `ths` is in the
requested source list (auto-refreshed every 60s; non-THS sources
leave them as `null`). Field names `change_pct` / `up_count` /
`down_count` are shared with `/boards/{code}/quote` so a single
parser handles both surfaces.

**`limit_up_count` / `limit_down_count` — two different `null`s, don't conflate them:**

- Upstream THS spells "this board has **0** limit-up stocks today" two ways in
  the same payload — JSON `null` and the string `"0"` — sometimes even mixing
  them within one row (`limit_up_count` null while `limit_down_count` is `"0"`,
  and the reverse on the next row). Verified 2026-10-10 against ground truth
  (day's 涨停池 ∩ board constituents): every null row's true count was 0, same
  as every `"0"` row. The server therefore **normalizes upstream null → `0`**;
  a `0` here is a fact, not a placeholder.
- The remaining `null` case is different: the board is **absent from the
  upstream payload entirely** (e.g. all `881xxx` industry boards — the reverse
  endpoint `stock_concept_list` is concept-only). Then all 7 enrichment fields
  are `null`, meaning *no data*, **not** zero. Treating that as `0` loses real
  limit-ups (measured: `881281 电池` reported all-null while 6 of its members
  were limit-up).

**Parameters for `GET /boards/{board_code}/history`:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `source` | string | Required | Data source: `ths` (d/w/m/1m/5m/15m/30m/60m) or `eastmoney` (d/w/m/5m/15m/30m/60m; no 1m). `zzshare` is **rejected with 400** (no board-K-line upstream; it used to be aliased to `ths`). |
| `frequency` | string | `d` | K-line frequency. Validated against the selected source: THS supports all 8 listed frequencies; EastMoney supports the same set except `1m`. |
| `start_date` | string | null | Start date (YYYY-MM-DD). Range width is capped at 800 days; exceeds → 400 `date_range_too_wide`. |
| `end_date` | string | null | End date (YYYY-MM-DD). Defaults to today. |
| `days` | int | 30 (800 for 1m) | Default window width, 1–800. THS uses the earlier of `start_date` and `end_date - days`. |
| `board_type` | string | null | Optional THS classification, `concept` or `industry`. The THS path can resolve it from the board cache. |

For `source=ths&frequency=d`, the manager tries `FuyaoFetcher` for a confirmed
public THS platecode when the **entire resolved window** falls within the rolling
five years ending today in Asia/Shanghai. Public code `886042` is sent as
`886042.TI`. Its web CID is `307940`. An ineligible window, missing mapping,
unavailable provider, invalid or empty series, or a missing known trading session
routes the original request to `ThsFetcher`. Weekly, monthly and minute bars use
the existing THS path. The response `source` is the serving fetcher. Daily volume
is in shares and amount in yuan. [fuyao index prices](https://fuyao.aicubes.cn/docs/api-reference/a-share-index/)

**Source-specific subtype values:**

`ths`:
| Type | Valid subtypes |
|------|---------------|
| `concept` | `同花顺概念`, `同花顺题材` (zzshare plate=17 题材 folded into concept with subtype preserved) |
| `industry` | `同花顺行业` |

`eastmoney`:
| Type | Valid subtypes |
|------|---------------|
| `concept` | `concept` (mirror of type) |
| `industry` | `industry` (mirror of type) |
| `index` | **not supported** — returns 400 |
| `special` | **not supported** — returns 400 |

`zhitu`:
| Type | Valid subtypes |
|------|---------------|
| `industry` | `申万行业`, `申万二级`, `证监会行业` |
| `concept` | `热门概念`, `概念板块`, `地域板块` |
| `index` | `分类`, `指数成分`, `大盘指数` |
| `special` | `风险警示`, `次新股`, `沪港通`, `深港通` |

**Caching behavior for board endpoints:**
- Results are cached in `stock_data/stock_cache.db` (SQLite), keyed by
  `(board_type, source)` with optional `subtype`.
- `include_quote=true` fetches fresh data from upstream AND updates cache.
- `refresh=true` forces upstream fetch and updates cache.
- First call of each day triggers a refresh from upstream (cold path
  → upstream call → upsert; warm path → cache hit returns
  `source="persistence"`).

---

### fuyao board catalog and relationships (板块只读查询)

These routes require `FUYAO_TOKEN` and use the same `FUYAO_ENABLED` switch as
fuyao stock news and board prices. Responses identify the provider as
`source: "fuyao"`.

| Method and path | Parameters and result |
| --- | --- |
| `GET /api/v1/boards/fuyao/catalog` | `tag` defaults to `cn_concept`. Returns `boards[]` with `code`, `name`, `tag`, and the matching local `ths_cid` or `null`. Use this to reconcile catalog coverage. |
| `GET /api/v1/boards/fuyao/{board_code}/stocks` | Pass a six-digit public platecode and `board_type=concept\|industry`. The route checks the corresponding fuyao catalog and local THS identity before requesting constituents. Returns `board_code`, `board_type`, `status`, and `stocks[]` with canonical `code`, `name`, and `exchange` (`SH`, `SZ`, or `BJ`). |
| `GET /api/v1/boards/fuyao/stock-memberships` | Pass comma-separated `stock_codes` and an optional `tag`. The route deduplicates canonical symbols in first-seen order and sends batches of at most 100 upstream. Returns `groups[]` with `stock_code`, `status`, `omitted_count`, and matched `boards[]` in the catalog row format. |

Accepted tags are `cn_concept`, `industry`, `region`, and `tszs`. The
catalog displays all four. Reverse lookups query all four when `tag` is
omitted. Relationship results require agreement with the local THS board
type, platecode, name, and CID mapping. Regional and specialty rows and
unmapped industry rows appear in the catalog with `ths_cid: null`. A cold
THS database can therefore leave valid fuyao boards without a local match.

Constituent `status` is `returned` for a nonempty upstream list, `empty`
for an explicit empty list, and `unmapped` when the identity check does not
allow a constituent request. Reverse group `status` is `partial` whenever
any distinct upstream board was filtered, including when all were filtered.
`empty` means fuyao returned an explicit empty group, and `returned` means
every board in a nonempty group passed the local match. These statuses
describe the fuyao read and do not assert complete THS coverage.

An upstream error, invalid payload, missing reverse group or missing token
returns HTTP 503. Configuration-disabled fuyao and invalid stock symbols
return HTTP 400. Invalid route parameter types return HTTP 422.

The three reads leave catalog snapshots, membership rows and refresh markers
untouched. The standard THS endpoints and `POST /boards/relationships`
continue to report their usual sources and coverage. fuyao relationship
payloads contain identity and membership data. Quotes, sorting, ranking and
THS concept enrichment continue through the existing endpoints.

### Board Relationships (板块-股票关系 bulk 查询)

Bulk lookup of the stock↔board membership relation, read **directly from
the SQLite persistence layer** (`stock_board_membership`). No fetcher is
involved: the endpoint never calls upstream and never falls back. Use it
to replace N+1 calls to `/boards/{code}/stocks` or
`/stocks/{code}/boards`.

Both directions are accepted in one call and their results are **unioned**
(OR), not intersected.

```bash
POST /api/v1/boards/relationships
Content-Type: application/json

# Forward: which stocks are in these boards?
-d '{"source": "ths", "board_codes": ["885595", "881270"]}'

# Reverse: which boards do these stocks belong to?
-d '{"source": "ths", "stock_codes": ["600519", "000001"]}'

# Union: rows matching either axis
-d '{"source": "ths", "board_codes": ["885595"], "stock_codes": ["600519"]}'

# Full snapshot for one source (both axes omitted)
-d '{"source": "ths"}'
```

**Request body:**

| Field | Type | Required | Description |
|---|---|---|---|
| `source` | string | **yes** | Exactly one source: `ths`, `zzshare`, `eastmoney`, `zhitu`. Validated by a `Literal` — an unknown value is a **422** (FastAPI's own shape, not the server's `{"error","message"}` envelope). |
| `board_codes` | string[] | no | Board codes to look up. Empty/omitted = no filter on this axis. `max_length=100`. |
| `stock_codes` | string[] | no | Stock codes to look up. Accepts [stock code aliases](#stock-code-aliases). Empty/omitted = no filter on this axis. `max_length=100`. |

When **both** lists are empty the endpoint returns the *entire* membership
table for that source. There is no row cap and no pagination — a full
`ths` snapshot is on the order of tens of thousands of rows.

**Response (200):**

```json
{
  "source": "ths",
  "count": 3,
  "rows": [
    {
      "board_code": "881270",
      "board_name": "白酒",
      "board_type": "industry",
      "stock_code": "600519",
      "stock_name": "贵州茅台",
      "refreshed_at": "2026-09-18 03:48:49"
    }
  ]
}
```

| Field | Type | Description |
|---|---|---|
| `source` | string | Echo of the request's `source`. See the note below — this is **not** a provenance field. |
| `count` | int | Always equals `len(rows)`. Never truncated. |
| `rows[].board_code` | string | Board code in the queried source's code space. |
| `rows[].board_name` | string | Board name as stored on the membership row. |
| `rows[].board_type` | string | `concept` / `industry` / `index` / `special`. |
| `rows[].stock_code` | string | Bare 6-digit A-share code. |
| `rows[].stock_name` | string | Stock name. |
| `rows[].refreshed_at` | string | Membership row's last-refresh timestamp, verbatim from SQLite `CURRENT_TIMESTAMP` (**UTC**, no timezone applied). |

Rows are sorted `(board_code ASC, stock_code ASC)` — a stable order, so
client-side pagination is deterministic.

**`source` is an echo here, not provenance.** The usual contract for a
`source` field on this server is "which fetcher served this" or
`"persistence"` (see `docs/source-tracking.md`). This endpoint emits the
*queried source's label* instead, because the whole point of the call is
"give me the `ths` slice of the membership table" — the label identifies
which slice, and the data always comes from persistence. This is a
documented deviation; do not read it as an upstream fetcher name.

**Errors:**

- `422` — `source` missing or not one of the four labels; `board_codes` /
  `stock_codes` longer than 100. FastAPI's validation shape, not the
  server's error envelope.
- `500 internal_error` — SQLite failure (via `@map_errors`).

An all-miss query is **not** an error: it returns `{"count": 0, "rows": []}`
with HTTP 200. This differs from the single-value endpoints
(`/boards/{code}/stocks` 404) — for a bulk call, "none of these codes
matched" is a normal answer.

**No caching.** The persistence layer *is* the cache, and it only changes
on backfill, so a response TTL would add staleness without saving work.
A board-membership refresh is visible on the very next request.

---

### Board Realtime Quote (板块实时行情)

```bash
GET /api/v1/boards/{board_code}/quote
```

The route uses the public THS platecode and resolves the board type from SQLite.
A cache miss returns `422 board_type_unresolved`. It tries the full THS quote
first. On upstream failure a mapped board can use a fuyao basic snapshot
with OHLC, previous close, point and percentage change, volume (integer 万手)
and amount (元). Net inflow, advance/decline counts and rank are nullable.
The response uses one provider's snapshot and identifies it in `source`.
The fuyao timestamp must be dated today in Shanghai or match the most recent
trading day confirmed by the local calendar for today.
fuyao requires `FUYAO_TOKEN` and is skipped when `FUYAO_ENABLED=false`.

```json
{
  "code": "885595",
  "board_name": "互联网服务",
  "source": "ThsFetcher",
  "price": 1850.5, "change_pct": 2.35, "change_amount": 42.3,
  "open": 1810.0, "high": 1860.0, "low": 1805.0, "prev_close": 1808.2,
  "volume": 5200, "amount": 95800000000.0,
  "net_inflow": 15.0, "up_count": 45, "down_count": 12, "rank": "3/389"
}
```

---

### Board News (板块新闻)

```bash
GET /api/v1/boards/{board_code}/news?limit=20
```

Routed via `BOARD_NEWS` capability. **THS only** (v1) — news.10jqka
timeline API (`marketId=48`); `?source=` defaults to `ths`, any other
value → 422. Cursor-paginated (no 14-item cap), items carry a `summary`.

**Parameters:** `limit` (int, default 20, 1-50), `source` (`ths`, default).

```json
{
  "code": "885914",
  "source": "ths",
  "total": 20,
  "data": [
    {
      "title": "煤炭板块异动拉升",
      "url": "https://news.10jqka.com.cn/...",
      "publish_date": "2026-07-20",
      "publish_time": "2026-07-20 09:41:12",
      "summary": "...",
      "source_domain": "news.10jqka.com.cn"
    }
  ]
}
```

---

### Board Surge Cycles (板块炒作周期)

```bash
GET /api/v1/boards/{board_code}/surges?limit=5
```

Routed via `BOARD_SURGES` capability. **THS only** (v1) — F10 `#period`
section (peak speculation cycles). `?source=` defaults to `ths`, any
other value → 422.

**Parameters:** `limit` (int, default 5, 1-12), `source` (`ths`, default).

```json
{
  "code": "885914",
  "source": "ths",
  "total": 5,
  "data": [
    {
      "date": "2026-07-18",
      "board_change_pct": 6.2,
      "sh_change_pct": 0.8,
      "limit_up_count": 4,
      "limit_up_stocks": ["601001", "600188"],
      "up_count": null,
      "down_count": null
    }
  ]
}
```

---

### 涨跌停股池 (ZT / DT / ZBGC Pool)

```bash
GET /api/v1/zt-pools?type=zt&date=2026-05-20
```

Routed via `STOCK_ZT_POOL`. Default upstream order: Akshare → Zhitu → fuyao.
The service reads SQLite by pool type and date, and saves complete non-empty
upstream pools. Before 16:00 on the current trading day, the response carries
a volatility warning and SQLite write-back requires `refresh=true`. Requests
for the current trading day can also use the in-process TTL cache.

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `type` | string | required | `zt` (涨停) / `dt` (跌停) / `zbgc` (炸板) |
| `date` | string | null | `YYYY-MM-DD`. If omitted, use today when it is a trading day, otherwise the latest known trading date up to today. An explicit date is forwarded as given. |
| `refresh` | bool | `false` | On a TTL cache miss, bypass the initial SQLite read. If the upstream chain fails, the service can still return the existing SQLite snapshot for the same type and date. |

```json
{
  "date": "2026-05-20",
  "type": "zt",
  "total": 68,
  "stocks": [
    {
      "code": "601001", "name": "晋控煤业", "price": 12.5, "change_pct": 10.02,
      "amount": 850000000.0, "circ_mv": 21000000000.0, "total_mv": 21000000000.0,
      "turnover_pct": 4.1, "lb_count": 2, "first_seal_time": "09:41",
      "last_seal_time": "10:15", "seal_amount": 120000000.0,
      "seal_count": 3, "zt_count": "2/2"
    }
  ],
  "source": "persistence"
}
```

With the fuyao fallback, each pool includes stock code, name, last price and
percentage change. Other fields depend on pool type.

| Type | Additional fields from fuyao |
|------|-----------------------------|
| `zt` | `lb_count` from `continue_day_cnt`, `zt_count` from `continue_day_text`, `seal_amount` from current `seal_money` in yuan, `seal_count` from `open_times`, and `first_seal_time` from `limit_up_time`. |
| `dt` | `first_seal_time` and `last_seal_time` from the first and last limit-down times, and `turnover_pct` from `turnover_ratio_pct`. |
| `zbgc` | `first_seal_time`, `last_seal_time`, `seal_count` from `open_times`, `turnover_pct` from `turnover_ratio_pct`, and `amount` from `turnover` in yuan. |

Unavailable values are `null`, including market caps for all three fuyao pools
and the last seal time for fuyao `zt`. Times from fuyao are Shanghai local
times with minute precision, normalized to `HH:MM:00`. The pool schema has
no share-volume field. The `seal_amount` field reports the current order
amount. The upstream peak order amount (`max_seal_money`) has no response field.

fuyao uses the requested date at Shanghai midnight and reads every page before
returning a pool. The response date stays tied to the query date. An upstream
timestamp reports when the data was ready. Inconsistent pagination or an
upstream error fails the fetch and leaves the existing SQLite snapshot intact.
A confirmed empty pool returns **200** with `total: 0` and its provider name.
If neither upstream nor SQLite can supply data after an upstream error,
the service returns **503 `data_unavailable`**. Upstream reads report the
serving fetcher's registered name, such as `FuyaoFetcher`. SQLite reads
report `persistence`. See the [fuyao limit-pool API documentation](https://fuyao.aicubes.cn/docs/api-reference/limit-up-data/).

---

### 涨停原因 (ZT Reasons)

```bash
GET /api/v1/zt-reasons?date=2026-05-20
```

Routed via `STOCK_ZT_REASON`. Default upstream order: zzshare
(`review_uplimit_reason`) → fuyao (limit-up pool). Current trading day
responses can use the in-process TTL cache. A confirmed empty limit-up pool
returns **404 `not_found`**. If the upstream chain cannot supply data,
the service returns **503 `data_unavailable`**.

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `date` | string | `trade_calendar.get_latest_trade_date_on_or_before(today)` | `YYYY-MM-DD`; omitted → today when today is a trade day, else the latest cached trade date ≤ today (same resolution `/zt-pools` uses). An explicit non-trade date is passed through untouched. Malformed dates return 422 |

**Field set (per stock):**
- `code`, `name`, `price`, `change_pct`, `circ_mv`, `turnover_rate`
- `lb_count` (连板数), `last_seal_time` (HH:MM:SS), `seal_amount` (元)
- `zt_count` (e.g. "首板"/"3连板"), `reason` (upstream 涨停原因文本)

zzshare supplies `last_seal_time` from its `up_limit_time`. The fuyao
fallback maps `limit_up_reason` to `reason`, provides the limit-up streak
and current seal amount, and returns `null` for `circ_mv`, `turnover_rate`
and `last_seal_time`. Blank upstream reason text is returned as `null`.
Both routes honor `FUYAO_ENABLED`, `FUYAO_TOKEN`, and `FUYAO_PRIORITY`.

```json
{
  "date": "2026-05-20",
  "type": "reason",
  "total": 68,
  "stocks": [
    {
      "code": "002115", "name": "三维通信", "price": 10.95,
      "change_pct": 9.95, "circ_mv": 7387130000.0, "turnover_rate": 1.43,
      "lb_count": 1, "last_seal_time": "09:31:00",
      "seal_amount": 246887000.0, "zt_count": "首板",
      "reason": "业绩增长+行业利好"
    }
  ],
  "source": "ZzshareFetcher"
}
```

---

### Quote Enhancement (PE/PB/Market Cap)

The `/quote` endpoint now returns enhanced valuation fields:

```json
{
  "code": "600519",
  "name": "贵州茅台",
  "current_price": 1698.0,
  "pe_ttm": 28.5,
  "pe_static": null,
  "pb": 8.2,
  "mcap_yi": 2350.0,
  "float_mcap_yi": 2340.0,
  "turnover_pct": 0.85,
  "amplitude_pct": 2.75,
  "limit_up": null,
  "limit_down": null,
  "volume_ratio": 1.2
}
```

> `limit_up` / `limit_down` 由 ZzshareFetcher (`rt_k` `high_limit` / `low_limit`) 和 TencentFetcher (qt.gtimg.cn 字段 47/48) 提供；Akshare / Zhitu / Yfinance / Tushare / Myquant 上游不暴露这两个字段，返回 `null`。详见 schema `StockQuote` (post 2026-07-30, commit b878841)。

---

### Tick Trades (逐笔成交)

```bash
GET /api/v1/stocks/{code}/ticks[?date=YYYY-MM-DD]
```

`date` 接受 `YYYY-MM-DD` 或 `YYYYMMDD`，响应统一使用 `YYYY-MM-DD`。
省略时取北京时间当天或之前的最近交易日。历史交易日首次获取后保存为本地快照。

**Response (`data_status: "ok"`):**
```json
{
  "stock_code": "600519",
  "name": "贵州茅台",
  "date": "2026-10-09",
  "data_status": "ok",
  "data_available_from": null,
  "finalized": true,
  "volume_unit": "share",
  "ticks": [
    {"time": "09:15:03", "price": 9.7, "volume": 18100, "side": "neutral"},
    {"time": "15:00:00", "price": 9.67, "volume": 668800, "side": "sell"}
  ],
  "source": "ZhituFetcher"
}
```

字段契约：

- `ticks` 按 `time` 全日**升序**；3 秒快照聚合行（非委托级逐笔），`side` ∈
  `buy|sell|neutral`（外/内盘归责），`volume` 单位**股**。存在 15:00 之后的行
  （盘后固定价格交易时段），原样保留。
- `finalized`：`true`=历史日（上游已定稿，本地不再变化）；`false`=当天 leg
  （盘中约每 60 分钟更新一批，收盘后定稿）；`null`=下方两个闸门状态。
- `source`：`"ZhituFetcher"`（实时拉取，含停牌空日）/ `"persistence"`
  （历史日本地命中）/ `null`（闸门态）。
- **三态语义不可混**：

| `data_status` | 含义 | `ticks` | `data_available_from` |
|---|---|---|---|
| `ok` + 空 ticks | 停牌整日无成交（真事实） | `[]` | null |
| `non_trading_day` | 该日未开盘（真事实） | `[]` | null |
| `before_archive` | 早于上游归档起点 **2026-08-13**——无数据 ≠ 零成交 | `[]` | `"2026-08-13"` |

- 400：`date` 格式错误或晚于北京时间当天，或股票代码无效。
- 503：刷新后日历仍无法确认查询日期，或逐笔成交上游不可用。
- 体积提示：全日约 3000-5000 笔（~350 KB），请按日取数，勿一次扇出多日。

---

### Margin Trading (融资融券)

```bash
GET /api/v1/stocks/{code}/margin?page_size=30
```

**Response:**
```json
{
  "code": "600519",
  "name": "贵州茅台",
  "records": [
    {
      "date": "2026-05-20",
      "rzye": 12000000000.0,
      "rzmre": 500000000.0,
      "rzche": 300000000.0,
      "rqye": 200000000.0,
      "rqmcl": 50000,
      "rqchl": 30000,
      "rzrqye": 12200000000.0
    }
  ],
  "source": "eastmoney"
}
```

---

### Block Trade (大宗交易)

```bash
GET /api/v1/stocks/{code}/block-trade?page_size=20
```

```json
{
  "code": "600519",
  "records": [
    {
      "date": "2026-05-20",
      "price": 100.0,
      "close": 98.0,
      "premium_pct": 2.04,
      "vol": 50000,
      "amount": 5000000,
      "buyer": "机构专用",
      "seller": "中信证券"
    }
  ],
  "source": "eastmoney"
}
```

---

### Shareholder Count (股东户数变化)

```bash
GET /api/v1/stocks/{code}/holder-num?page_size=10
```

```json
{
  "code": "600519",
  "records": [
    {
      "date": "2026-03-31",
      "holder_num": 150000,
      "change_num": -5000,
      "change_ratio": -3.2,
      "avg_shares": 8000.0
    }
  ],
  "source": "eastmoney"
}
```

---

### Financial Snapshot (财务快照)

```bash
GET /api/v1/stocks/{code}/financials
```

```json
{
  "code": "600519",
  "name": "贵州茅台",
  "report_date": "2026-06-30",
  "pub_date": "2026-08-15",
  "eps": 13.8186,
  "roe_pct": 6.62,
  "gross_margin_pct": 89.48,
  "net_margin_pct": 48.59,
  "total_revenue_yi": 375.75,
  "net_profit_attr_yi": 172.74,
  "deduct_net_profit_attr_yi": 172.24,
  "revenue_yoy_pct": -5.14,
  "net_profit_yoy_pct": -6.94,
  "revenue_qoq_pct": -31.75,
  "net_profit_qoq_pct": -36.49,
  "trade_date": "2026-09-30",
  "pe_ttm": 19.32, "pe_lyr": 19.11, "pb": 6.26, "ps": 9.08, "pcf": 37.53,
  "market_cap_yi": 15733.78, "float_market_cap_yi": 15733.78,
  "total_share_wan_shares": 125008.16, "float_share_wan_shares": 125008.16,
  "turnover_ratio_pct": 0.31,
  "source": "ZzshareFetcher"
}
```

契约要点：盈利块为**单季口径**（`report_date`/`pub_date` 标注基准与披露日）；
估值块为最新交易日快照。单位：`_yi`=亿元、`_pct`=百分数、`_wan_shares`=万股、EPS=元、
PE/PB 等=倍数。字段 `null` = 该源不提供或上游未披露，**不会出现 0 冒充缺失**。
仅支持 A 股（非 csi 代码 / 未收录 / 指数代码 → 400）。

按 `source` 的字段覆盖差异（`source` = 实际服务的 fetcher 名）：
- `ZzshareFetcher`（主源）：全字段齐备。
- `ZhituFetcher`：`roe_pct`、`pe_lyr`、`pcf` 为 `null`。
- `ThsFetcher`：`pub_date`、`pcf`、`turnover_ratio_pct`、`trade_date` 为 `null`；
  `pe_ttm`/`ps` 由「市值 ÷ 最近 4 个单季合计」精确推导（该源不发布 TTM 值）。
  `trade_date` 为 null 是**刻意的**：THS 概览页不带任何时间戳，且实测对北交所会滞后
  一个交易日（920002 页面隐含价 = 昨收 51.94，实时已 49.14，市值因此虚高 5.7%）——
  标成"今天"会把这份滞后伪装成新鲜数据。北交所另有
  `float_share_wan_shares`/`float_market_cap_yi` 为 `null`（该页对 92xxxx 渲染的是
  `流通B股 → 未公布`，没有 `流通A股` 单元格）。
- 全部来源均无覆盖（如冷门新股的极端情况）→ 200 + 全 `null` + `source=""`。

北交所（BJ）：`ZzshareFetcher` 财务表 BJ **零行**、`ZhituFetcher` `/hs/fin/*` 对
BJ **404**，故 BJ 实际由 `ThsFetcher` 兜底（**2026-10-08 起 BJ 不再返回空契约**）。
注意 THS 侧旧 BJ 代码（8xxxxx/4xxxxx）数据已冻结，现行码为 92xxxx。

---

### Financial History 单季历史 (财务历史)

```bash
GET /api/v1/stocks/{code}/financials/history?start_date=2024-01-01&end_date=2026-10-08
```

- `start_date` / `end_date`：可选，按**报告期**过滤，`YYYY-MM-DD` 或 `YYYYMMDD`；
  都省略时返回最近 12 个报告期。非法格式 → 400。

```json
{
  "code": "600519", "name": "贵州茅台",
  "basis": "single_quarter",
  "total": 2,
  "records": [
    {
      "report_date": "2026-03-31", "pub_date": "2026-04-25",
      "total_revenue_yi": 547.03, "net_profit_yi": 281.54, "net_profit_attr_yi": 272.43,
      "operating_profit_yi": 375.37, "deduct_net_profit_attr_yi": 272.4,
      "eps": 21.7545, "roe_pct": 10.57,
      "gross_margin_pct": 89.91, "net_margin_pct": 52.22,
      "revenue_yoy_pct": 6.54, "net_profit_yoy_pct": 1.37,
      "revenue_qoq_pct": 33.49, "net_profit_qoq_pct": 52.91
    },
    {
      "report_date": "2026-06-30", "pub_date": "2026-08-15",
      "total_revenue_yi": 375.75, "net_profit_yi": 178.79, "net_profit_attr_yi": 172.74,
      "operating_profit_yi": 238.74, "deduct_net_profit_attr_yi": 172.24,
      "eps": 13.8186, "roe_pct": 6.62,
      "gross_margin_pct": 89.48, "net_margin_pct": 48.59,
      "revenue_yoy_pct": -5.14, "net_profit_yoy_pct": -6.94,
      "revenue_qoq_pct": -31.75, "net_profit_qoq_pct": -36.49
    }
  ],
  "source": "ZzshareFetcher"
}
```

契约要点：`basis` 恒 `"single_quarter"`（单季值，非报告期累计）；records 按
`report_date` **升序**；`pub_date` 为可确认的财报披露日；`source=""` + `records: []`
= 无覆盖。单位/null 语义同「财务快照」（含按 `source` 的字段覆盖差异——`ThsFetcher`
的 `pub_date` 为 `null`，`ZhituFetcher` 的 `roe_pct` 为 `null`）。仅 A 股。

沪深北统一按数据源能力和配置的优先级回退。默认顺序为 `ZzshareFetcher`（P2）→
`ZhituFetcher`（P5）→ `FuyaoFetcher`（P7）→ `ThsFetcher`（P7），同优先级按注册顺序尝试。
fuyao 的顺序由 `FUYAO_PRIORITY` 配置，缺 token 或禁用时跳过。旧北交所代码如果通过本地
股票列表校验而未被 fuyao 收录，按无覆盖继续回退。

- fuyao 的季度利润表包含一季报、中报、三季报和年报。报告期来自 `period_end_ms`，
  披露日期来自在上海时区换算的 `report_date_ms`。报告期筛选包含首尾日期，可仅传一端。
- 营收、净利润、归母净利润及营业利润取合并报表的单季金额。Q1 保留本期金额，Q2–Q4
  只在同财年相邻报告期的累计值及其披露时点可确认时差分。同比、环比使用可在当期
  披露时获得的单季金额。毛利率、净利率从单季金额计算。基本 EPS 仅返回可确认的 Q1 值，
  Q2–Q4 EPS、ROE 和扣非归母净利润为 `null`。
- 上游可能用后来财报中的比较数覆盖原报表。披露日落在该报告期的常规披露窗口内才会保留，
  其余记为 `null`。上游缺少报表版本标记，常规窗口内的修订可能无法辨别。缺少前期、
  数据有冲突或任一相邻期间的披露日不可用时，相关单季差分为 `null`。每份响应由单一数据源
  提供；请求区间内没有可用单季金额时会尝试后续数据源。

---

### Main Business Composition 主营构成

```bash
GET /api/v1/stocks/{code}/business-composition?category=product&report_date=2026-06-30
```

- `category`：可选 `product|region|industry`；省略=全部。非法值 → 400。
- `report_date`：可选，`YYYY-MM-DD` / `YYYYMMDD`；缺省=上游窗口内最新报告期；
  不在上游窗口内 → 400（message 附可用期首尾）。

```json
{
  "code": "600519", "name": "贵州茅台",
  "report_date": "2026-06-30",
  "total": 3,
  "records": [
    {
      "category": "product", "item": "茅台酒", "rank": 1,
      "revenue_yi": 777.24, "revenue_share_pct": 85.69,
      "cost_yi": 60.01, "cost_share_pct": 63.34,
      "profit_yi": 717.24, "profit_share_pct": 88.3,
      "gross_margin_pct": 92.28
    },
    {
      "category": "product", "item": "其他系列酒", "rank": 2,
      "revenue_yi": 129.34, "revenue_share_pct": 14.26,
      "cost_yi": 34.16, "cost_share_pct": 36.06,
      "profit_yi": 95.18, "profit_share_pct": 11.72,
      "gross_margin_pct": 73.59
    },
    {
      "category": "product", "item": "其他(补充)", "rank": 3,
      "revenue_yi": 0.45, "revenue_share_pct": 0.05,
      "cost_yi": 0.57, "cost_share_pct": 0.6,
      "profit_yi": -0.12, "profit_share_pct": -0.02,
      "gross_margin_pct": -27.88
    }
  ],
  "source": "EastMoneyFetcher"
}
```

契约要点：`industry`（行业）拆分行**并非每只股票每期都存在**（如中期报告常缺），
`category=industry` 返回空 `records` 是合法事实而非错误；覆盖沪深**北**三所。
单位/null 语义同上。仅 A 股。

⚠️ **占比分母随 `source` 不同**：`ThsFetcher` 的 `*_share_pct` 以**当期营业总收入**
为分母；`EastMoneyFetcher` 以**该源自身分项合计**为分母。两者在分项集合 ≠ 营业总收入
时不等（600519 茅台酒 2026-06-30：同花顺 84.2285% = 777.24亿 ÷ 922.78亿；东财
85.6909% = 777.24亿 ÷ 907.03亿——东财的产品行不含非产品收入）。两者都满足"各行合计
= 100%"，只是 100% 对应的总体不同。跨源比较占比前请先确认 `source`；绝对额（`*_yi`）
口径一致，可直接比。`ThsFetcher` 不发布 `rank`，故其行为 `null`。

---

### Dividend History (分红送转)

```bash
GET /api/v1/stocks/{code}/dividend?page_size=20
```

`page_size` 取值 1–100，默认 20。`date` 为除权除息日，`bonus_rmb` 为每股税前
现金红利（元），`bonus_ratio` 和 `transfer_ratio` 分别为每 10 股的送股和转增股数。
默认顺序为 Baostock → 智图 → 东方财富 → fuyao。fuyao 需要 `FUYAO_TOKEN`，
`FUYAO_ENABLED=false` 时跳过，命中时 `source` 为 `FuyaoFetcher`。

fuyao 的复权因子接口覆盖沪、深、北交所已收录的 A 股。后备限于上海日期已过、现金红利为正、
送转比例明确为零的事件。`plan` 为 `实施`，现金金额直接使用税前元/股，按除权除息日从新到旧
应用 `page_size`。除权除息日当天及未来的记录暂不计入。
[fuyao 复权因子接口](https://fuyao.aicubes.cn/docs/api-reference/corporate-actions/)

实测表明 `per_share_bonus` 汇总送股与转增，同次派现、送股和转增可合在一行。
上游没有独立的事件类型、股权登记日或实施进度字段。复权因子也包含配股，实测有现金和送转均为零的行，
这类行不参与分红分页。如果请求的最近记录中有正送转比例，或分红日期出现多行且至少一行有分派，
fuyao 按上游失败处理，避免返回缺少送转字段的记录或跳过该日后用旧记录补齐。
所有候选均返回空数据时，接口返回空 `records` 及空 `source`。如果没有可用候选，或候选出现失败且没有数据可返回，接口返回 HTTP 503。

```json
{
  "code": "600519",
  "records": [
    {
      "date": "2025-06-26",
      "bonus_rmb": 27.673,
      "transfer_ratio": 0,
      "bonus_ratio": 0,
      "plan": "实施"
    }
  ],
  "source": "FuyaoFetcher"
}
```

---

### Dragon Tiger Board (龙虎榜)

**个股龙虎榜:**
```bash
GET /api/v1/stocks/{code}/dragon-tiger?trade_date=2026-05-20
```

```json
{
  "code": "002475",
  "name": "立讯精密",
  "records": [
    {"date": "2026-05-20", "reason": "日涨幅偏离值达7%", "net_buy_wan": 15230.5, "turnover_pct": 5.2}
  ],
  "seats": {
    "buy": [{"name": "机构专用", "buy_wan": 8900.0, "sell_wan": 1200.0, "net_wan": 7700.0}],
    "sell": [{"name": "中信证券", "buy_wan": 500.0, "sell_wan": 4500.0, "net_wan": -4000.0}]
  },
  "institution": {"buy_wan": 8900.0, "sell_wan": 600.0, "net_wan": 8300.0},
  "source": "eastmoney"
}
```

> 单日查询:`records` 最多包含一条对应 `trade_date` 的上榜记录;不传 `trade_date` 时默认查询最新一个交易日。

**全市场龙虎榜:**
```bash
GET /api/v1/dragon-tiger?trade_date=2026-05-20&min_net_buy=5000
```

全市场默认按 zzshare → eastmoney → fuyao 回退。个股接口由 zzshare → eastmoney
提供。fuyao 需要配置 `FUYAO_TOKEN` 并启用 `FUYAO_ENABLED`。响应 `source`
是命中的 fetcher 注册名，fuyao 命中时为 `"FuyaoFetcher"`，`date` 为实际榜单交易日。

- `trade_date` 使用 `YYYY-MM-DD`，兼容紧凑格式 `YYYYMMDD`。非法日期返回 HTTP 400。
  fuyao 支持最近一年内的交易日，显式查询按指定日期请求并校验回显。超出范围时 zzshare
  和 eastmoney 仍可服务。省略日期并回退到 fuyao 时，由上游选择最近可用交易日。
- `min_net_buy` 按万元对每条记录应用下限。`total` 等于过滤后的 `stocks` 行数。
  同一证券可以在当日榜、3 日榜或其他区间各有记录，各行按上游顺序返回。
  fuyao 榜单包含的六位证券代码可在缺少 `thscode` 时直接用作 `code`。
- fuyao 的涨跌幅从小数转换为百分数，买入、卖出和净买入金额从元转换为万元。
  fuyao 的 `close` 为 `null`，缺失的买入或卖出金额也为 `null`。上榜原因沿用
  空字符串，换手率沿用默认值 `0`。上游的 `limit_reason` 表示涨跌停原因，
  `net_rate` 表示龙虎榜净买入占比。
- 所有候选均无可用记录时返回 HTTP 503。回退到 fuyao 时，错误详情可区分空榜、净买入
  过滤后无匹配、非交易日（上游业务码 `1002`）及响应校验失败。

[fuyao 龙虎榜上游文档](https://fuyao.aicubes.cn/docs/api-reference/dragon-tiger-data/)

---

### Fund Flow (资金流)

**分钟级实时:**
```bash
GET /api/v1/stocks/{code}/fund-flow
```

**120日历史:**
```bash
GET /api/v1/stocks/{code}/fund-flow/daily
```

```json
{
  "code": "600519",
  "type": "daily",
  "records": [
    {
      "date": "2026-05-20",
      "main_net": 5000000,
      "small_net": -1000000,
      "mid_net": 2000000,
      "large_net": 3000000,
      "super_net": -500000
    }
  ],
  "source": "eastmoney"
}
```

---

### Hot Topics (热点题材)

```bash
GET /api/v1/hot-topics?date=2026-05-20
```

```json
{
  "date": "2026-05-20",
  "total": 125,
  "topics": [
    {
      "code": "688017",
      "name": "绿的谐波",
      "reason": "人形机器人+减速器+特斯拉",
      "change_pct": 12.5,
      "turnover_pct": 8.3,
      "amount": 5000000000.0,
      "dde_net": 1500.0
    }
  ],
  "source": "ths"
}
```

---

### North-bound Flow (北向资金)

```bash
GET /api/v1/north-flow/realtime
```

```json
{
  "records": [
    {"time": "09:30", "hgt_yi": 0.5, "sgt_yi": 0.3},
    {"time": "09:31", "hgt_yi": 0.7, "sgt_yi": 0.4}
  ],
  "source": "ths"
}
```

---

### Research Reports (研报)

```bash
GET /api/v1/stocks/{code}/reports?max_pages=3
GET /api/v1/stocks/{code}/reports/{report_id}/pdf
```

```json
{
  "code": "688017",
  "name": "绿的谐波",
  "reports": [
    {
      "title": "绿的谐波深度报告",
      "publish_date": "2026-05-15",
      "org": "中信证券",
      "info_code": "ABC123",
      "rating": "买入",
      "predict_eps_this": 3.5,
      "predict_eps_next": 5.2,
      "predict_eps_next2": 7.1,
      "target_price": 100.6,
      "target_price_low": 100.6,
      "broker_rating": "强烈推荐"
    }
  ],
  "total": 45,
  "source": "eastmoney"
}
```

`target_price` / `target_price_low`（单位：元）：研报未给出目标价时为 `null`；单值目标价时两字段相等，区间目标价时 `target_price` 为上沿。`broker_rating` 是券商自身评级（如 `强烈推荐`），与 `rating`（东财评级口径，如 `买入`）是两套体系。约 15-30% 的研报带目标价。

---

### Corporate Announcements (公告)

```bash
GET /api/v1/stocks/{code}/announcements?page_size=30
```

`page_size` accepts 1–100 and defaults to 30. `total` counts the returned rows.
The default order is EastMoney → legacy THS → Cninfo → fuyao. fuyao requires
`FUYAO_TOKEN` and is skipped when `FUYAO_ENABLED=false`. It is the final fallback
for announcements, regardless of `FUYAO_PRIORITY`.

fuyao reads announcements for A-share symbols using exchange-suffixed codes.
It requests all classifications, follows `next_ctime` as an opaque string when
more rows are needed, and deduplicates by `seq`. It maps `pc_url` to the
announcement web page in `url` and returns `raw_url: ""`. Legacy THS continues
to return a PDF link in `raw_url` when its list supplies one. The public response
uses the actual fetcher name in `source`. [fuyao announcement API](https://fuyao.aicubes.cn/docs/api-reference/news-notice/)

```json
{
  "code": "688017",
  "name": "绿的谐波",
  "announcements": [
    {
      "title": "2025年年度报告",
      "type": "年报",
      "date": "2026-03-31",
      "url": "https://www.cninfo.com.cn/new/disclosure/detail?annoId=...",
      "raw_url": ""
    }
  ],
  "total": 30,
  "source": "CninfoFetcher"
}
```

---

### News Search (关键词 / 股票代码 / 主题)

```bash
GET /api/v1/news/search?q=茅台&from=2026-05-01&to=2026-05-20&limit=20
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `q` | string | required | Search query (1-200 chars, Chinese supported) |
| `from` | string | null | Start date `YYYY-MM-DD` |
| `to` | string | null | End date `YYYY-MM-DD` |
| `limit` | int | 20 | Result count (1-100) |

Routed via `NEWS_SEARCH` capability. **EastMoney** (P6) is primary;
**ThsFetcher** (P7) and **BaiduFetcher** (P7, requires `BAIDU_API_KEY`) are
the failovers. All three sources are restricted to canonical news
subdomains (`finance.eastmoney.com`, `www.cls.cn`, `news.10jqka.com.cn`);
Baidu also honors `BAIDU_NEWS_DOMAINS` overrides.

```json
{
  "data": [
    {
      "title": "贵州茅台一季度营收...",
      "url": "https://finance.eastmoney.com/news/...",
      "publish_date": "2026-05-15",
      "publish_time": "2026-05-15 08:00:00",
      "source_domain": "finance.eastmoney.com",
      "media_name": "证券时报网",
      "snippet": "..."
    }
  ],
  "total": 20,
  "limit": 20,
  "query": "茅台",
  "source": "EastMoneyFetcher"
}
```

#### `publish_date` vs `publish_time`

Every news-family item (`/news/search`, `/stocks/{code}/news`,
`/boards/{code}/news`, `/news/content`) carries **both** fields:

| Field | Meaning |
|---|---|
| `publish_date` | Always `YYYY-MM-DD`. This is what the `from`/`to` filters compare against. |
| `publish_time` | The most precise stamp the upstream offers — normally `YYYY-MM-DD HH:MM:SS`, degrading to `YYYY-MM-DD HH:MM` or `YYYY-MM-DD` when the source omits seconds/clock time. `""` on `/news/search` + `/stocks/{code}/news` (and `null` on `/news/content`) when upstream has no date at all. |

`publish_date` is always the first ten characters of `publish_time`
whenever the latter is non-empty, so the two can never disagree. We
never fabricate the missing parts (no synthetic `:00` seconds) — a
degenerate `publish_time` means the source really is that coarse.
`/news/flash` carries only `publish_time` (a 7×24 feed is always
second-resolution), so the pair does not apply there.

### Flash News (全球财经 7×24 实时推送)

```bash
GET /api/v1/news/flash?limit=50
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `limit` | int | 50 | Item count (1-200) |

Routed via `NEWS_FLASH` with a 60-second default cache. The default order is
EastMoney → legacy THS → fuyao. fuyao requires `FUYAO_TOKEN`, is skipped when
`FUYAO_ENABLED=false` and remains the final fallback regardless of `FUYAO_PRIORITY`.

fuyao coverage is the union of its six public columns (A shares, Hong Kong,
US, futures, unusual moves and announcements). It reads each column, follows
its string `seq` cursor as needed, deduplicates by string `id`, sorts by upstream
timestamp and returns up to `limit` items. A failed required page fails the
fuyao attempt. `encoded_url` supplies the article web link, `create_time_ms`
supplies `publish_time` in Shanghai time, and `summary` supplies `snippet`.
[fuyao flash news API](https://fuyao.aicubes.cn/docs/api-reference/news-flash/)

```json
{
  "data": [
    {
      "title": "央行宣布降准0.5个百分点",
      "publish_time": "2026-05-20 09:31:00",
      "url": "https://finance.eastmoney.com/news/...",
      "source_domain": "finance.eastmoney.com",
      "snippet": "央行宣布下调存款准备金率0.5个百分点，释放长期资金约1万亿元。"
    }
  ],
  "total": 50,
  "limit": 50,
  "source": "EastMoneyFetcher"
}
```

### News Content (URL → 正文)

```bash
GET /api/v1/news/content?url=https://finance.eastmoney.com/news/...
```

Given a news detail-page URL, fetches and extracts the article body.
Pure utility endpoint (no fetcher routing). URL is rejected when it
points at internal networks (`127.0.0.1`, `10.0.0.0/8`, etc.).

```json
{
  "url": "https://finance.eastmoney.com/news/...",
  "title": "贵州茅台一季度营收...",
  "body": "...",
  "publish_date": "2026-05-15",
  "publish_time": "2026-05-15 08:00:00",
  "author": "财经早知道",
  "source_domain": "finance.eastmoney.com",
  "extractor": "default",
  "byte_size": 4321,
  "content_status": "ok",
  "reason": null,
  "canonical_url": "https://finance.eastmoney.com/news/...",
  "http_status": 200
}
```

---

### 财联社早报 / 焦点复盘 (CLS Morning Briefing / Market Recap)

Two date-keyed full-text feeds scraped from 财联社 (CLS) via
`__NEXT_DATA__` JSON extraction (subject 1151 = 早报, subject 1135 = 焦点复盘).
Backed by `ClsFetcher` (P8) — not configurable with a `?source=` parameter
(no other fetcher exposes this content).

**Important — date window:** both endpoints accept dates within the past
**28 days only**. CLS list page returns ~20-28 most recent articles; older
dates return `404 No article published for this date`. The `date` param is
required and validated against Asia/Shanghai server time (so a UTC server
between 16:00–23:59 still accepts "today" for a BJT-located caller).

```bash
GET /api/v1/news/morning-briefing?date=2026-07-14
GET /api/v1/news/market-recap?date=2026-07-14
```

**Parameters:**
| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `date` | string | required | Article date `YYYY-MM-DD` (within last 28 days; not in the future). |

**Response (200):**
```json
{
  "subject": "morning_briefing",
  "subject_id": 1151,
  "date": "2026-07-14",
  "article": {
    "article_id": 1842356,
    "title": "财联社7月14日早报",
    "brief": "今日市场重点关注：...",
    "author": "财联社编辑部",
    "date": "2026-07-14",
    "ctime": 1752441600,
    "read_num": 25431,
    "comments_num": 0,
    "share_num": 87,
    "images": ["https://..."],
    "body_text": "【今日头条】\n...\n【行业动态】\n..."
  },
  "source": "cls"
}
```

- `body_text` is BS4-extracted plain text with paragraph breaks preserved
  (`get_text("\n", strip=True)` + 折叠连续 3+ 空行 → 2 个).
- `source` is the fetcher slug (`"cls"`); capability-routed failover means a
  future second provider (e.g. EastMoney) joining the chain will surface
  its slug here.
- Cached in-process for 3600s (`CLS_FEED_CACHE`).

**Errors:**
- `400 Invalid date` — bad format / future date / older than 28 days.
- `404 No article published for this date` — date within window but CLS
  didn't publish that day.
- `503 All fetchers failed` — upstream 4xx/5xx or network failure.

Subject ids are imported from `stock_data.data_provider.fetchers.cls_fetcher`
(`CLS_SUBJECT_MORNING_BRIEFING = 1151`, `CLS_SUBJECT_MARKET_RECAP = 1135`,
probed 2026-07-14); if CLS rotates these the manifest will surface drift
via the `subject_id mismatch` warning before the article body.

---

## Agent Batch API

All routes in this section live under `/api/v1/agent/*`
(`stock_data/api/routes/agent.py`, plus `agent_correlation.py` for the
correlation matrix endpoint). They are server-side aggregations: the
typical AI-agent flow of "fetch N boards, pairwise compute intersection,
summarize" is folded into one request. Ten endpoints ship in v1:

| Endpoint | Method | Purpose |
|---|---|---|
| `/agent/boards/stock-overlap` | POST | Pairwise stock-set intersection + Jaccard across 2-10 boards |
| `/agent/stocks/board-overlap` | POST | Pairwise board-set intersection + Jaccard across 2-10 stocks |
| `/agent/boards/filter-stocks` | POST | Server-side numeric filter on a board's constituents |
| `/agent/indices/batch-profile` | GET | Per-index extended `MinimalQuote` (23 fields, see [inventory](#minimalquote-field-inventory)) + trend/pivots/volume features (3 default CSI indices) |
| `/agent/market-context` | GET | Slim daily snapshot: morning briefing + market recap + flash news (no `limit_pools` / `dragon_tiger` blocks — see below) |
| `/agent/market-recap` | GET | One-call end-of-day panorama: `market-context` + `market-stats` + 3 指数 quotes (上证 / 深成指 / 创业板) — replaces a 3-call fan-out for recap workflows |
| `/agent/stocks/batch-profile` | POST | Per-stock fan-out across extended `MinimalQuote` (23 fields) / features / info / boards (1-5 codes) |
| `/agent/boards/batch-profile` | POST | Per-board fan-out: extended `MinimalQuote` (23 fields, board-only `volume_unit="wan_shou"`) + trend/pivots/volume features (1-5 THS platecodes, single source THS) |
| `/agent/correlation/matrix` | POST | Pairwise Pearson + Spearman correlation matrix across 2-10 stocks/boards (A-share only) |
| `/agent/market-stats` | GET | Full-market stats (mean / median / max / min + percentage buckets for stocks + boards) **with `limit_pools` block (zt/dt) sourced from the same call** (post-2026-09-02: the pools block moved here from `market-context`) |

**Common contract:**

- **Per-item error isolation.** One upstream `DataFetchError` / `ValueError`
  on a single code is recorded in the response `errors[]` array; the
  remaining items still complete. The route never aborts the whole
  response on a single failure.
- **60s in-memory cache.** Cached under the existing `QUOTE_CACHE`
  (reused as a generic 60s TTLCache slot for agent results). The
  `filter-stocks` cache key also includes `limit`, because `limit` is
  forwarded to upstream `get_board_stocks(..., top_n=limit)`. The
  `market-stats` cache key also includes `trade_date` + `include_pools`
  (the pools upstream call is `date=` keyed); two requests with
  different `trade_date` use different cache entries (a stale
  2026-08-31 pool snapshot must not serve a 2026-09-01 request).
  `market-context` no longer needs a `session` dimension
  (`pre-market` / `intraday` / `post-market` / `closed`) — the slim
  contract returns homogeneous content across sessions, so removing
  that dimension eliminates a class of cross-session cache drift
  (pre-market 09:00 vs post-market 16:00). `market-recap` does not
  expose `trade_date` as a query param (always server-resolved to the
  latest trade date on/before today), so its 3-segment key
  (`flash_limit, include_boards, include_pools`) is shorter than the
  inner context/stats keys — repeat hits on the same query shape share
  one entry.
- **No LLM judgment.** These endpoints emit only numeric / set-arithmetic
  facts. "Which stock is the leader" / "Which board is the better pick"
  remains the agent's job via `skills/market-principles.md`.
- **Capability-free.** Routes are decorated with
  `@endpoint_meta(capabilities=[])` — they don't map to a single
  `DataCapability` flag.

**`?format=json|md` projection:**

All 7 endpoints accept an optional `?format` query parameter:

| Value | Content-Type | Use case |
|---|---|---|
| `json` (default) | `application/json` | Programmatic clients, JSON pipelines |
| `md` | `text/markdown; charset=utf-8` | LLM agents (lower token cost; native in training data) |

The MD projection renders the Pydantic response to a stable markdown
layout (tables + headings + bullet lists). No data is dropped — every
JSON field appears in the MD output (e.g. the `matched_stocks` table
on `filter-stocks` carries all 16 fields; the `limit_pools.zt` /
`limit_pools.dt` lists on `market-stats` show the real-schema-column
tables — see [`?format=md` shape for market-stats](#get-apiv1agentmarket-stats)
for the exact column list; the batch-profile feature blocks carry
`pivots.params` and the full OHLC of each `z_anomalies` bar;
`market-recap` adds a 14-column `IndexQuote` table covering all
`code / name / source / current_price / change_amount / change_pct /
open / high / low / prev_close / volume / volume_unit / amount /
update_time` fields). Pinned by
`tests/test_agent_endpoints.py::TestFormatMdDataCompleteness` (7 tests,
covering boards/stock-overlap + stocks/board-overlap + market-context)
and `tests/test_agent_batch_features.py::TestFormatMdFeatureCompleteness`
(3 tests, covering the batch-profile feature blocks) and
`tests/test_agent_market_stats.py::TestMarketStatsPoolsBlock::test_format_md_renders_pools_section`
(MD table columns for `limit_pools.zt` / `limit_pools.dt`) and
`tests/test_agent_market_recap.py::test_market_recap_md_format_no_field_drop`
(14-column index table + verbatim context/stats sub-block render).
A block
computed from an empty DataFrame renders `（无数据）` rather than an
empty table skeleton — `build_features` returns `{}` without raising,
so `errors` stays None and the marker is the only signal that no
bars were available.

**Cache + format interaction:** the cache is **format-agnostic** — the
same Pydantic model serves both `?format=json` and `?format=md`. A
single body hashes to one cache entry; the dispatch happens at the
response layer.

**MD render failure → JSON fallback:** if a per-endpoint template
raises (e.g. an unexpected field shape), the helper returns the
original JSON payload as `application/json` plus an
`X-MD-Render-Error: <ExceptionClassName>: <message>` header. The
client always gets data, just not in their preferred format.

---

### POST /api/v1/agent/boards/stock-overlap

Pairwise intersection + Jaccard of the stock sets belonging to 2-10
boards. Use case: "given 2-10 candidate boards, which stocks appear in
more than one?".

```bash
POST /api/v1/agent/boards/stock-overlap
Content-Type: application/json
```

**Request body:**

| Field | Type | Required | Description |
|---|---|---|---|
| `codes` | string[] | yes | 2-10 board codes (THS platecode — `885xxx` concept, `881xxx` industry). |

**Response (200):**

```json
{
  "sets": [
    {"code": "885595", "count": 87, "source": "ths"},
    {"code": "881270", "count": 12, "source": "ths"}
  ],
  "pairs": [
    {
      "a": "881270",
      "b": "885595",
      "intersection": ["000568", "600519"],
      "intersection_count": 2,
      "jaccard": 0.0206
    }
  ],
  "errors": []
}
```

| Field | Type | Description |
|---|---|---|
| `sets[].code` | string | The board code. |
| `sets[].count` | int | Number of stocks in the board's set (post-dedupe). |
| `sets[].source` | string | `effective_source` (the fetcher that actually served the upstream call). On a persistence hit this is the cache-key label (`"ths"`). |
| `pairs[].a` / `pairs[].b` | string | The two board codes (alphabetical, `a < b`). |
| `pairs[].intersection` | string[] | Stock codes appearing in both sets, sorted ascending. |
| `pairs[].intersection_count` | int | `len(intersection)`. |
| `pairs[].jaccard` | float | `|A ∩ B| / |A ∪ B|`. `0.0` when union is empty. |
| `errors[]` | object[] | Per-code failure records. Empty on success. |

**Error record shape:** `{"code": "<board_code>", "error": "<ExceptionClassName>", "message": "<str>"}`.

**Errors:**

- `400 invalid_request` — empty `codes` / > 10 codes / non-string items.
- `503 board_unavailable` — every board in `codes` failed (no successful
  set to compare); partial failures are still in `errors[]` with HTTP 200.
- `422 cid_unresolved` — returned by the shared `get_board_stocks`
  helper when the THS platecode→cid index is cold; the route propagates
  this as 422, not a misleading 200 with empty `matched_stocks`.

**Cache:** `make_boards_overlap_cache_key(sorted(codes))` →
`agent_boards_stock_overlap:<sorted_codes>`. Same key across `?include_quote=`
variants (always fetches with `include_quote=False`).

---

### POST /api/v1/agent/stocks/board-overlap

Pairwise intersection + Jaccard of the board sets each of 2-10 stocks
belongs to. Use case: "given 2-10 candidate stocks, do they share
sector/board affinity?".

```bash
POST /api/v1/agent/stocks/board-overlap
Content-Type: application/json
```

**Request body:**

| Field | Type | Required | Description |
|---|---|---|---|
| `codes` | string[] | yes | 2-10 A-share codes. Accepts [stock code aliases](#stock-code-aliases). |

**Response (200):**

```json
{
  "sets": [
    {
      "code": "600519",
      "boards": [
        {"code": "885595", "name": "白酒", "type": "industry", "subtype": "同花顺行业", "source": "ths"}
      ]
    }
  ],
  "pairs": [
    {
      "a": "000858",
      "b": "600519",
      "common_boards": [
        {"code": "881270", "name": "白酒", "type": "industry", "subtype": "同花顺行业", "source": "ths"}
      ],
      "intersection_count": 1,
      "jaccard": 0.5
    }
  ],
  "errors": []
}
```

| Field | Type | Description |
|---|---|---|
| `sets[].code` | string | The stock code. |
| `sets[].boards[]` | object[] | `{code, name, type, subtype, source}` — the stock's full board membership as returned by the persistence layer. |
| `pairs[].a` / `pairs[].b` | string | The two stock codes (alphabetical). |
| `pairs[].common_boards` | object[] | Boards that both stocks belong to (deduped by `(code, name)`, sorted by code). |
| `pairs[].intersection_count` | int | `len(common_boards)`. |
| `pairs[].jaccard` | float | `|A ∩ B| / |A ∪ B|`. |
| `errors[]` | object[] | Per-stock failure records. |

**Cache:** `make_stocks_board_overlap_cache_key(sorted(codes))` →
`agent_stocks_board_overlap:<sorted_codes>`. Internal `get_stock_memberships`
call hard-codes `sources=['ths']` (the documented default for agent
inference per spec §3.2.5).

---

### POST /api/v1/agent/boards/filter-stocks

Server-side numeric filter on a board's constituent stocks. Use case:
"given board X, return members passing turnover / change / amount /
mcap / max-gain thresholds" — the server runs the filter, so the agent
doesn't have to fetch and re-parse the full list itself.

```bash
POST /api/v1/agent/boards/filter-stocks
Content-Type: application/json
```

**Request body:**

| Field | Type | Required | Description |
|---|---|---|---|
| `board_code` | string | yes | THS platecode (`885xxx` / `881xxx`). |
| `source` | string | yes | Data source: `ths` (recommended), `zzshare`, `eastmoney`, or `zhitu`. |
| `filters.turnover_pct` | `{min?, max?}` | no | Range filter on turnover rate (%). |
| `filters.change_pct` | `{min?, max?}` | no | Range filter on change percent (%). |
| `filters.amount_yi` | `{min?, max?}` | no | Range filter on traded amount in **亿元**. |
| `filters.mcap_yi` | `{min?, max?}` | no | Range filter on total market cap in **亿元**. |
| `filters.max_gain_pct` | `{min?, max?}` | no | Range filter on `(high - open) / open * 100`. |
| `limit` | int | no | Max rows to return (also forwarded as upstream `top_n`; default 50, THS upstream hard cap). |

**Range semantics:**

- `min` / `max` are both optional; `{min: 5.0}` is a one-sided lower bound.
- A constituent row with `value=None` is **excluded** when the corresponding
  range is set, **included** when the range is absent. (Pinned by
  `tests/test_agent_endpoints.py::TestFilterStocks::test_filter_excludes_row_when_value_is_none`.)
- An empty `filters` object returns all constituents (subject to `limit`).

**Response (200):**

```json
{
  "code": "885595",
  "board_name": "白酒",
  "filters_applied": {"turnover_pct": {"min": 5.0, "max": 20.0}, "change_pct": {"min": 0.0}},
  "matched_stocks": [
    {
      "code": "000568",
      "name": "泸州老窖",
      "price": 178.5,
      "change_pct": 1.23,
      "max_gain_pct": 2.11,
      "turnover_pct": 7.4,
      "amount_yi": 12.3,
      "mcap_yi": 2610.0,
      "change_amount": 2.16,
      "volume": 1234567,
      "volume_ratio": 1.4,
      "pe_ratio": 25.8,
      "open": 176.0,
      "high": 179.2,
      "low": 175.5,
      "prev_close": 176.3,
      "amplitude_pct": 2.1
    }
  ],
  "summary": {
    "total_in_board": 87,
    "matched": 1,
    "limit_applied": true
  }
}
```

> v2 union fillup (post 2026-07-30, commit 4e6a570) 在 THS top-50 行上也补齐 `open`/`high`/`prev_close`/`volume`，所以 `max_gain_pct` 过滤会对**全部**行生效（之前仅对 suffix 行生效——top-50 行的 None 值会被 `_passes_range` 剔除）。`change_amount` / `volume_ratio` / `pe_ratio` / `amplitude_pct` 为新增可读字段；`total_mv` 仍是 THS-only（suffix 行 `mcap_yi=None` 仍会触发任何 `mcap_yi` 过滤剔除）。

| Field | Type | Description |
|---|---|---|
| `board_code` / `board_name` | string | The board; `board_name` is best-effort (cache miss ⇒ fallback to the code). |
| `filters_applied` | object | Echo of the request `filters`. |
| `matched_stocks[]` | object[] | Sorted by `max_gain_pct desc, turnover_pct desc`; truncated to `limit` if set. |
| `summary.total_in_board` | int | The board's total membership (best-effort; equals `len(stocks)` when the THS 50-row heuristic didn't fire). |
| `summary.matched` | int | `len(matched_stocks)`. |
| `summary.limit_applied` | bool | `true` if `limit` was set; otherwise `false` (the cache hit does not retroactively re-truncate). |

**Sort order:** `(max_gain_pct desc, turnover_pct desc)`. `None` values
sort to the bottom (treated as `-inf` for both keys).

**Errors:**

- `400 invalid_request` — missing `board_code` / `source` / `filters`,
  or `limit` outside [1, 500].
- `503 board_unavailable` — upstream `get_board_stocks` raised
  `DataFetchError` or `ValueError` (e.g. THS 50-row login wall, network
  failure, source-routed fetcher outage). `board_unavailable` is **not**
  silently swallowed as "0 matches".
- `422 cid_unresolved` — THS platecode→cid index is cold; the
  persistence helper cannot dispatch. Run a board-list refresh
  (`GET /boards?source=ths`) before retrying. (Pinned by
  `test_cid_unresolved_returns_422`.)

**Caching — important:** `make_filter_stocks_cache_key(board_code, source, filters, limit)`
hashes `{filters, limit}` together. Two requests with identical
board/source/filters but **different `limit`** use **different cache
entries** and trigger **separate upstream `top_n` fetches**. The cached
value stores the upstream-bounded (un-truncated) result; the response
path applies `limit` on the way out. This is required for correctness
when `limit` is forwarded as upstream `top_n` — do not collapse
`filter-stocks` and `boards/stock-overlap` into a single cache key
namespace.

---

### GET /api/v1/agent/indices/batch-profile

Per-index fan-out: extended `MinimalQuote` (23 fields — OHLV + 量价; valuation / limit / board fields are `null` for indices) + computed
trend / pivots / volume features at one `frequency`. Use case: "give
me a one-call snapshot of the major CSI indices for the market-recap
'指数全景' step".

```bash
GET /api/v1/agent/indices/batch-profile
GET /api/v1/agent/indices/batch-profile?codes=000001,000300&frequency=d&days=120
```

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `codes` | string | `000001,399001,399006` | Comma-separated CSI index codes (1-5). Empty = the 3 core indices (上证 / 深证 / 创业板). > 5 → 422. |
| `frequency` | string | `d` | One of `d/w/m/1m/5m/15m/30m/60m`. Single-valued per call — long + short frames = two calls. |
| `days` | int | per-frequency default | Calendar days. Per-frequency min/max enforced server-side (table below); out-of-range → 422. |
| `format` | string | `json` | `json` (default) or `md` — see [`?format=json|md` projection](#agent-batch-api). |

**`days` range** (per-frequency min / max / default when omitted):

| frequency | min | max | default |
|---|---|---|---|
| `d`  | 2  | 365  | 60  |
| `w`  | 14 | 1095 | 156 |
| `m`  | 60 | 1825 | 365 |
| `1m` | 2  | 3    | 3   |
| `5m` | 2  | 5    | 5   |
| `15m`| 2  | 8    | 8   |
| `30m`| 2  | 15   | 15  |
| `60m`| 2  | 30   | 30  |

**Response (200):**

```json
{
  "frequency": "d",
  "days": 120,
  "indices": [
    {
      "code": "000001",
      "name": "上证指数",
      "quote": {
        "price": 3540.2, "change_pct": 0.8, "change_amount": 28.1,
        "open": 3515.0, "high": 3555.0, "low": 3512.0, "prev_close": 3512.1,
        "volume": 312000000, "volume_unit": "share", "amount": 4.52e11,
        "turnover_pct": 0.85, "amplitude_pct": 1.22, "volume_ratio": 1.10,
        "pe_ratio": null, "pb_ratio": null,
        "mcap_yi": null, "float_mcap_yi": null,
        "limit_up": null, "limit_down": null,
        "up_count": null, "down_count": null, "net_inflow": null, "rank": null
      },
      "features": {
        "trend": {
          "ma": {"ma5": 12.30, "ma10": 12.10, "ma15": 12.00, "ma20": 11.80, "ma30": 11.40, "ma60": 10.90},
          "ma_change": {"ma5": 0.82, "ma10": 0.61, "ma15": 0.55, "ma20": 0.40, "ma30": 0.25, "ma60": 0.10},
          "adx": 28.3, "pdi": 24.1, "mdi": 18.6,
          "rsi": {"rsi_6": 72.1, "rsi_12": 65.4, "rsi_24": 58.2},
          "boll": {"mid": 11.80, "upper": 13.10, "lower": 10.50, "bandwidth": 22.0}
        },
        "pivots": {
          "window_high": {"price": 13.20, "date": "2026-08-10"},
          "window_low": {"price": 10.10, "date": "2026-07-15"},
          "max_vol_bar": {"price": 12.80, "volume": 5.2e7, "date": "2026-08-08"},
          "swings": [
            {"date": "2026-07-15", "type": "low", "price": 10.10, "confirmed": true},
            {"date": "2026-08-03", "type": "high", "price": 12.60, "confirmed": true},
            {"date": "2026-08-18", "type": "low", "price": 11.40, "confirmed": true}
          ],
          "pending": {"side": "topping", "bars": 2, "price": 13.10, "date": "2026-08-26"},
          "params": {"pivot_window": 2, "reversal_atr_mult": 1.0, "atr_period": 14}
        },
        "volume": {
          "latest_volume": 3.1e7,
          "vol_ratio_5": 1.45,
          "z_anomalies": [
            {"date": "2026-08-25", "open": 12.10, "high": 13.00, "low": 12.05,
             "close": 12.90, "volume": 8.4e7, "z_score": 3.1,
             "direction": "up", "change_pct": 6.6}
          ]
        }
      },
      "errors": {"quote": null, "features": null}
    }
  ],
  "summary": {"requested": 3, "ok": 3, "failed": 0, "elapsed_ms": 95}
}
```

| Field | Type | Description |
|---|---|---|
| `frequency` / `days` | string / int | The request's single frequency + resolved days, echoed at top level. |
| `indices[].code` | string | The index code (canonical 6-digit). |
| `indices[].name` | string | The index name (from `index_symbols` map or upstream). |
| `indices[].quote` | object \| null | Extended `MinimalQuote` (post-2026-08-28, see [MinimalQuote field inventory](#minimalquote-field-inventory)): OHLV + 量价 + valuation/limit (typically `null` for indices — index realtime doesn't carry these) + board-only fields (`null` for indices). `null` only when no fetcher could serve. |
| `indices[].features` | object \| null | Server-computed `{trend, pivots, volume}` at the requested `(frequency, days)`, or `null` when the K-line fetch / feature computation failed. |
| `indices[].errors` | object | `{quote: string\|null, features: string\|null}` — `null` means that block served OK. |
| `summary.requested` | int | `len(codes)`. |
| `summary.ok` | int | Number of entries with **both** quote AND features served. |
| `summary.failed` | int | `requested - ok`. |
| `summary.elapsed_ms` | int | Wall-clock for the fan-out (per request, not per fetcher). |

**No raw bars.** The response ships computed features instead of K-line
bars (token-light, judgment-ready). Clients that need raw bars go through
`/indices/{code}/kline?frequency=...&days=...&indicators=...`.

**Feature block** (`indices[].features`) is the same shape as the stocks
variant — see [POST /api/v1/agent/stocks/batch-profile](#post-apiv1agentstocksbatch-profile)
for per-block field semantics. Indices use `adjust=none`; stocks fix
`adjust=qfq`.

**K-line fan-out is sequential per index** (1 frequency × N codes). For
the default 3 codes that's 3 fetches; the route is not parallelized
(individual fetcher calls are already I/O-bound under their own circuit
breakers). Lookback is warmed server-side to `max(days, MA60 warm-up)`;
window-scoped stats (`window_high/low`, `max_vol_bar`, `z_anomalies`)
use the requested `days` window.

**Errors:**

- No upstream `DataFetchError` propagates out of the route — per-block
  quote / features failures populate `errors[]` and the entry is marked
  failed in the summary. The route returns 200 even when every block of
  every index failed (the failure is in the body, not the status).
- `422 invalid_request` — unknown `frequency`; `codes` > 5; `days`
  outside the per-frequency range.

**Caching.** Every request invokes the data provider manager for each
index and builds the batch response from those results.

---

### GET /api/v1/agent/market-context

Daily market **message snapshot** (slim contract post-2026-09-02):
morning briefing + market recap + flash news only. The zt/dt pools
that previously lived here have moved to
[`market-stats.limit_pools`](#get-apiv1agentmarket-stats) — agents
that need pool data should call that endpoint instead, and agents
that previously got pools + 龙虎榜 inline now fetch 龙虎榜 on demand
from `GET /api/v1/dragon-tiger` (per spec rationale: pool data is a
full-market snapshot that fits next to `stocks` / `boards`
distribution; 龙虎榜 is per-tag value-flow data the agent should
request only when attribution requires it). Use case: "give me the
morning briefing + recap + flash for one market-recap pass in one
call, without paying for unrelated pool / 龙虎榜 fetches".

```bash
GET /api/v1/agent/market-context
GET /api/v1/agent/market-context?flash_limit=50&trade_date=2026-07-14
```

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `flash_limit` | int | 20 | Flash news item count (1-200, matches `fetch_flash_news`'s `pageSize` hard cap). |
| `trade_date` | string | latest trade date ≤ today | `YYYY-MM-DD`; affects morning-briefing / market-recap. Flash news is real-time (not date-keyed). Malformed values → 400 `invalid_trade_date`. |
| `format` | string | `json` | `json` (default) or `md` — see [`?format=json|md` projection](#agent-batch-api). |

**Response (200):**

```json
{
  "trade_date": "2026-07-14",
  "is_trade_day": true,
  "market_session": "post-market",
  "messages": {
    "morning_briefing": {"article_id": 1842356, "title": "财联社7月14日早报", "date": "2026-07-14", "body_text": "..."},
    "market_recap":    {"article_id": 1842400, "title": "财联社7月14日复盘", "date": "2026-07-14", "body_text": "..."},
    "flash_news": [{"title": "...", "publish_time": "2026-07-14 09:31:00", "url": "..."}]
  },
  "summary": {"requested": 3, "ok": 3, "failed": 0, "elapsed_ms": 184}
}
```

| Field | Type | Description |
|---|---|---|
| `trade_date` | string | The trade date this snapshot represents (`YYYY-MM-DD`). |
| `is_trade_day` | bool | Whether today (server local CST) is a trade day. |
| `market_session` | enum | `pre-market` / `intraday` / `post-market` / `closed`. Anchored to Asia/Shanghai 09:15 / 15:00 per spec §3.2.3. |
| `messages.morning_briefing` | object \| null | CLS morning briefing article dict; `null` when no article published / fetch failed. |
| `messages.market_recap` | object \| null | CLS market recap article dict; same null semantics. |
| `messages.flash_news` | object[] | Global flash news list (default 20 items, configurable via `flash_limit`). Empty list on upstream failure. |
| `summary` | object | `{requested, ok, failed, elapsed_ms}` — `requested` is always 3 in the slim contract (briefing + recap + flash). |

**Removed in slim contract (2026-09-02):**

- `limit_pools` block — moved to [`agent-stats.limit_pools`](#get-apiv1agentmarket-stats).
- `dragon_tiger` block — agent endpoint now on-demand only; use
  `GET /api/v1/dragon-tiger?trade_date=YYYY-MM-DD`.
- `session` dimension from the cache key — the slim shape is
  homogeneous across sessions, so two requests with the same
  `(flash_limit, trade_date)` reuse the same cache entry.

**Per-block isolation:** each upstream call (briefing / recap / flash)
is wrapped in its own try/except, so a failure in one block (e.g.
CLS HTML parser crash on the briefing) does not abort the others.
The failed block's value is `null` (or `[]` for flash) and the failed
count is incremented.

**Cache:** `make_market_context_cache_key(flash_limit, trade_date)` →
`agent_market_context:<flash_limit>:<trade_date>`. The `session`
dimension is no longer part of the key (see "Removed in slim
contract" above).

**`trade_date` validation:** the route enforces a `^\d{4}-\d{2}-\d{2}$`
regex. Non-date strings (e.g. `yesterday`) → 400 `invalid_trade_date`,
not a silent 200 with empty results.

---

### GET /api/v1/agent/market-recap

One-call end-of-day panorama: embeds `market-context` + `market-stats`
+ 3 指数 quotes (上证 / 深成指 / 创业板) verbatim — designed for LLM
agents building a recap narrative, replacing the 3-call fan-out
(`/agent/market-context` + `/agent/market-stats` + 3× `/indices/{code}/quote`)
with a single round-trip. Use case: "give me everything I need to
write a market recap in one call".

```bash
GET /api/v1/agent/market-recap
GET /api/v1/agent/market-recap?flash_limit=50&include_pools=false&format=md
```

**Parameters:**

| Parameter | Type | Default | Description |
|---|---|---|---|
| `flash_limit` | int | 20 | Flash news item count (1-200). Plumbed to `market-context.messages.flash_news`. |
| `include_boards` | bool | `true` | Plumbed to `market-stats.boards`. `false` skips the boards upstream call (the inner `stats.boards` field still serializes as `null`). |
| `include_pools` | bool | `true` | Plumbed to `market-stats.limit_pools`. `false` skips the zt/dt upstream calls (the inner `stats.limit_pools` field still serializes as `{zt: null, dt: null}`). |
| `format` | string | `json` | `json` (default) or `md` — see [`?format=json\|md` projection](#agent-batch-api). |

**No `trade_date` query param** — recap always targets the
**server-resolved latest trade date on or before today**
(`trade_calendar.get_latest_trade_date_on_or_before(today)`).
Recap is an end-of-day summary; LLM agents rarely need historical
recaps and removing the param removes a 400 failure mode, shortens the
cache key, and keeps the surface minimal. Historical recaps can be
obtained by composing separate calls to
`/agent/market-context?trade_date=...` +
`/agent/market-stats?trade_date=...` directly.

**Response (200):**

```json
{
  "context": { /* full MarketContextResponse — verbatim from /agent/market-context */ },
  "stats":   { /* full MarketStatsResponse  — verbatim from /agent/market-stats */ },
  "indices": {
    "sh":                 {"code": "000001", "name": "上证综指", "source": "akshare",
                           "current_price": 3540.20, "change_amount": 28.10,
                           "change_pct": 0.80, "open": 3515.00, "high": 3555.00,
                           "low": 3512.00, "prev_close": 3512.10,
                           "volume": 312000000, "volume_unit": "share",
                           "amount": 4.52e11, "update_time": null},
    "shenzhen_composite": { /* IndexQuote for 399001 — 深证成指 */ },
    "chinext":            { /* IndexQuote for 399006 — 创业板指 */ }
  },
  "errors": [],
  "summary": {"requested": 5, "ok": 5, "failed": 0, "elapsed_ms": 320}
}
```

| Field | Type | Description |
|---|---|---|
| `context` | object | **Verbatim** `MarketContextResponse` — same shape as `/agent/market-context` (slim contract: `messages.{morning_briefing, market_recap, flash_news}` only). |
| `stats` | object | **Verbatim** `MarketStatsResponse` — same shape as `/agent/market-stats` (stocks + boards + `limit_pools` + `errors[]`). |
| `indices.sh` | `IndexQuote \| null` | 上证综指 (`000001`) — `null` on upstream failure. |
| `indices.shenzhen_composite` | `IndexQuote \| null` | 深证成指 (`399001`). |
| `indices.chinext` | `IndexQuote \| null` | 创业板指 (`399006`). |
| `errors[]` | object[] | **Top-level** recap errors only — `block ∈ {"context", "stats", "indices.sh", "indices.shenzhen_composite", "indices.chinext"}`. Sub-block errors (`context.errors[]` / `stats.errors[]`) stay nested in their respective blocks for debuggability. |
| `summary` | object | `{requested, ok, failed, elapsed_ms}` — `requested` is always `5` (1 context + 1 stats + 3 indices). |

**`IndexQuote` schema** (the three index blocks):

| Field | Type | Description |
|---|---|---|
| `code` | string | Canonical 6-digit code. |
| `name` | string | Index name (from `index_symbols` map or upstream). |
| `source` | string | Fetcher slug (`"akshare"` / `"yfinance"` / ...); `""` when upstream didn't report. |
| `current_price` | float | Current price. |
| `change_amount` | float \| null | Absolute change vs `prev_close`. |
| `change_pct` | float \| null | Percent change vs `prev_close`. |
| `open` | float \| null | Today's open. |
| `high` | float \| null | Today's high. |
| `low` | float \| null | Today's low. |
| `prev_close` | float \| null | Yesterday's close. |
| `volume` | int \| null | Raw volume. |
| `volume_unit` | string | Always `"share"` for indices (per spec §3.4). |
| `amount` | float \| null | Trading amount (元). |
| `update_time` | string \| null | Always `null` on the recap path — `UnifiedRealtimeQuote` has no `update_time` field. |

**No `features` block.** Recap deliberately does NOT include the
`trend` / `pivots` / `volume` features from `indices/batch-profile` —
that's ~7× the token cost per index and is redundant with the
narrative already in `context.messages.market_recap`
(ClsFetcher's recap is itself a synthesis of recent index action).
`batch-profile` describes the past 60 days; `market-recap` is asking
about today's session.

**Per-block error isolation** — the 5 blocks (context / stats /
3 indices) fan out via `asyncio.gather` (with sync helpers wrapped in
`asyncio.to_thread` to avoid blocking the event loop). Each block is
wrapped in its own try/except — one failure does not abort the rest.
Index fetches are **internally sequential** (not parallel) because
`manager.get_index_realtime_quote` → `_with_failover` mutates per-fetcher
circuit-breaker state and is not re-entrant safe under concurrent calls
on the singleton manager. Worst case adds ~50ms × 3; the 60s cache
absorbs repeat calls.

**Sub-block error visibility.** When `context` or `stats` itself fails,
the recap-level `errors[]` carries one entry (`{block: "context"}` /
`{block: "stats"}`) but the inner `context.errors[]` / `stats.errors[]`
are still populated for their partial-failure surfaces (e.g.
`context.messages.morning_briefing=null` from a CLS HTML parser crash).
The recap-level entry is the **recap's** view, not a recursive
flattening.

**Cache:** `make_market_recap_cache_key(flash_limit, include_boards, include_pools)`
→ `agent_market_recap:<flash_limit>:<include_boards>:<include_pools>`.
3 segments (no `trade_date` — server-resolved, identical for every
caller at a given moment). Shared 60s TTL via `QUOTE_CACHE`
(format-agnostic — JSON and MD share one entry; `_render_agent` formats
on the way out). Inner `market-context` and `market-stats` builders
keep their own existing cache keys
(`make_market_context_cache_key` /
`make_market_stats_cache_key`).

**Errors:**

- `422 invalid_request` — `format` value other than `json` / `md`.
- **No 5xx.** Per-block upstream failures surface in `errors[]` with
  the block name, exception class, and message. The route never
  aborts the whole response on a single failure.

**`?format=md` projection:** `render_market_recap_as_md` joins the
verbatim `render_market_context_as_md` + `render_market_stats_as_md`
sub-blocks with `---` separators, adds a 3-row `## 指数快讯` table
covering **all 14 `IndexQuote` columns** (per the CLAUDE.md `?format=md`
"no field dropped" contract), and renders the top-level `errors[]` as
a bullet list. Null cells render as `—`. Same `_render_agent` JSON-
fallback contract applies: a template failure returns JSON with an
`X-MD-Render-Error` header.

**Why not just call from the agent side:** every additional round-trip
is per-agent latency + N upstream fan-outs the server could have
collapsed into one. The server-side cache layers
(`make_market_context_cache_key` / `make_market_stats_cache_key` /
`make_market_recap_cache_key`) absorb repeated calls within 60s.

---

### POST /api/v1/agent/stocks/batch-profile

Per-stock fan-out across 4 server-side aspects: `quote` (minimal realtime),
`features` (computed trend / pivots / volume at one frequency — replaces
the old raw `kline` / `kline_5m`), `info` (company profile), `boards`
(THS-membership reverse lookup). Use case: "give me everything I need to
evaluate 1-5 candidate stocks in a single call".

```bash
POST /api/v1/agent/stocks/batch-profile
Content-Type: application/json

{"codes": ["600519", "000858"], "frequency": "d", "days": 60}
```

**Request body:**

| Field | Type | Required | Description |
|---|---|---|---|
| `codes` | string[] | yes | 1-5 A-share codes. Accepts [stock code aliases](#stock-code-aliases). The 5-code cap matches the stock-picking funnel. |
| `frequency` | string | no (default `d`) | One of `d/w/m/1m/5m/15m/30m/60m`. Single-valued per call — long + short frames = two calls. |
| `days` | int | no (per-frequency default) | Calendar days. Per-frequency min/max enforced server-side (same table as the indices variant above); out-of-range → 422. |

**Response (200):**

```json
{
  "frequency": "d",
  "days": 60,
  "results": [
    {
      "code": "600519",
      "name": "贵州茅台",
      "ok": true,
      "quote": {
        "price": 1721.0, "change_pct": 1.2, "change_amount": 20.4,
        "open": 1700.6, "high": 1725.0, "low": 1698.0, "prev_close": 1700.6,
        "volume": 12345678, "volume_unit": "share", "amount": 2.13e10,
        "turnover_pct": 0.45, "amplitude_pct": 1.55, "volume_ratio": 1.20,
        "pe_ratio": 25.3, "pb_ratio": 8.7,
        "mcap_yi": 21628.5, "float_mcap_yi": 21000.1,
        "limit_up": 1870.66, "limit_down": 1530.54,
        "up_count": null, "down_count": null, "net_inflow": null, "rank": null
      },
      "features": {
        "trend": {
          "ma": {"ma5": 12.30, "ma10": 12.10, "ma15": 12.00, "ma20": 11.80, "ma30": 11.40, "ma60": 10.90},
          "ma_change": {"ma5": 0.82, "ma10": 0.61, "ma15": 0.55, "ma20": 0.40, "ma30": 0.25, "ma60": 0.10},
          "adx": 28.3, "pdi": 24.1, "mdi": 18.6,
          "rsi": {"rsi_6": 72.1, "rsi_12": 65.4, "rsi_24": 58.2},
          "boll": {"mid": 11.80, "upper": 13.10, "lower": 10.50, "bandwidth": 22.0}
        },
        "pivots": {
          "window_high": {"price": 13.20, "date": "2026-08-10"},
          "window_low": {"price": 10.10, "date": "2026-07-15"},
          "max_vol_bar": {"price": 12.80, "volume": 5.2e7, "date": "2026-08-08"},
          "swings": [
            {"date": "2026-07-15", "type": "low", "price": 10.10, "confirmed": true},
            {"date": "2026-08-03", "type": "high", "price": 12.60, "confirmed": true},
            {"date": "2026-08-18", "type": "low", "price": 11.40, "confirmed": true}
          ],
          "pending": {"side": "topping", "bars": 2, "price": 13.10, "date": "2026-08-26"},
          "params": {"pivot_window": 2, "reversal_atr_mult": 1.0, "atr_period": 14}
        },
        "volume": {
          "latest_volume": 3.1e7,
          "vol_ratio_5": 1.45,
          "z_anomalies": [
            {"date": "2026-08-25", "open": 12.10, "high": 13.00, "low": 12.05,
             "close": 12.90, "volume": 8.4e7, "z_score": 3.1,
             "direction": "up", "change_pct": 6.6}
          ]
        }
      },
      "info":   {"source": "zhitu", "data": {"code": "600519", "name": "贵州茅台", "industry": "白酒"}},
      "boards": {"source": "persistence", "data": [{"code": "885595", "name": "白酒", "type": "industry", "subtype": "同花顺行业", "source": "ths", "change_pct": 1.23, "up_count": 15, "down_count": 8, "limit_up_count": 2, "limit_down_count": 0, "explain": "...", "relevance": 2}]},
      "errors": []
    }
  ],
  "summary": {"requested": 2, "ok": 2, "failed": 0, "elapsed_ms": 85}
}
```

| Field | Type | Description |
|---|---|---|
| `frequency` / `days` | string / int | The request's single frequency + resolved days, echoed at top level. |
| `results[].code` | string | Canonical six-digit A-share code. |
| `results[].name` | string | Stock name (from the quote when available). |
| `results[].ok` | bool | `false` only when **all** aspects raised (entry-level failure); partial aspect failures keep `ok=true` and surface in `errors[]`. |
| `results[].quote` | object \| null | Extended `MinimalQuote` (post-2026-08-28, see [MinimalQuote field inventory](#minimalquote-field-inventory)): full OHLV + 量价 + valuation (PE/PB/mcap_yi/float_mcap_yi) + 涨跌停价. This is **not** the full `StockQuote` (`/stocks/{code}/quote` returns more — extra `pe_static`, `pb`, plus a `code/name/source` envelope); `MinimalQuote` is the trimmed 23-field form used by batch-profile. |
| `results[].features` | object \| null | Server-computed `{trend, pivots, volume}` at the requested `(frequency, days)`. |
| `results[].info` | object \| null | `{source, data}` company-profile envelope. |
| `results[].boards` | object \| null | `{source, data}` board-membership envelope. `data[]` carries the same entry contract as `/stocks/{stock_code}/boards` (5 legacy + 7 THS `change_pct` / `up_count` / `down_count` / `limit_up_count` / `limit_down_count` / `explain` / `relevance`). The 7 enrichment fields may be absent on individual entries — use `"key" in entry` (not `entry.get("...") is None`) to test presence. |
| `results[].errors[]` | object[] | Per-aspect failure: `{"aspect": "<name>", "error": "<ExceptionClassName>", "message": "<str>"}`. |
| `summary` | object | `{requested, ok, failed, elapsed_ms}`. |

**`features` block** — `{trend, pivots, volume}` field semantics:

- `trend`: latest SMA at periods [5,10,15,20,30,60] + per-period 1-bar
  slope (`ma_change`, % vs the previous bar) + latest DMI (`adx` / `pdi` /
  `mdi`, period 14) + RSI latest (`rsi_6` / `rsi_12` / `rsi_24`) + BOLL
  latest (`mid` / `upper` / `lower` / `bandwidth`, period 20). A
  cross-sectional + 1-bar-slope snapshot — direction is read from `pivots`
  / the agent's methodology.
- `pivots`: significance-filtered swing points (ZigZag).
  `window_high` / `window_low` / `max_vol_bar` are the max-high / min-low /
  max-volume bar within the requested `days` window (with dates);
  `swings` = last ≤ 50 confirmed pivots
  `{date, type: high|low, price, confirmed: true}` (default `max_swings=50`
  cap; d/w/m in practice emit ≤ 28, only minute frequencies approach the cap).
  `pending` = the in-flight (not yet confirmed) extreme; `params` echoes
  the fixed algorithm settings
  (`pivot_window=2, reversal_atr_mult=1.0, atr_period=14, max_swings=50`)
  — not request-tunable.
- `volume`: `latest_volume` + `vol_ratio_5` (latest / mean of the previous
  5 bars) + `z_anomalies` (bars whose volume Z-score > 2.0 within the
  window, sorted by `z_score` desc, capped at 20; each carries
  `{date, open, high, low, close, volume, z_score, direction: up|down,
  change_pct}`).

**No raw bars.** The old `kline` / `kline_5m` aspects are replaced by
`features`. Clients that need raw bars go through
`/stocks/{code}/kline?period=...&start_date=...&end_date=...&indicators=...`.
Stocks fix `adjust=qfq` server-side (no `adjust` request param); indices
use no adjust.

**Per-aspect error isolation:** each aspect (`quote` / `features` / `info`
/ `boards`) is wrapped in its own try/except. The `boards` aspect routes
through the persistence layer (`stock_board_cache.get_stock_memberships`),
NOT `manager.get_stock_boards`, to inherit the ZZSHARE↔THS fallback chain
and `effective_source` plumbing.

**`features` pinning:** the K-line fetch always passes `asset="stock"` to
the manager so that codes like `000001` (which is also a CSI index) route
to `STOCK_KLINE`, not `INDEX_KLINE`, and `adjust="qfq"`. Pinned by
`test_passes_adjust_qfq_and_converts_minute_freq_for_manager`.

**Caching.** Every request invokes the data provider manager for the
requested aspects of each stock and builds the batch response from those results.

**Errors:**

- `422 invalid_request` (Pydantic + route) — `codes` empty / > 5 / unknown
  `frequency` / `days` outside the per-frequency range.

---

### POST /api/v1/agent/boards/batch-profile

Per-board fan-out: extended `MinimalQuote` (23 fields — board-only `up_count` / `down_count` / `net_inflow` / `rank` + `volume_unit="wan_shou"` + `amount` ×1e8 转元; stock-only valuation/turnover/limit are `null`) + computed
`trend / pivots / volume` features at one frequency for 1-5 THS
platecodes (885xxx concept / 881xxx industry). Mirrors the
`/agent/indices/batch-profile` shape; `board_type` is auto-detected by
`ThsFetcher` from the `stock_board` cache with an internal fallback
(not exposed to the caller).

**Request body:**

```json
{
  "codes": ["885595", "881270"],
  "frequency": "d",
  "days": 60
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `codes` | `list[str]` (1-5) | yes | THS platecodes. Hard cap matches the stock-picking funnel. |
| `frequency` | `d / w / m / 1m / 5m / 15m / 30m / 60m` | no (default `d`) | Same per-frequency set as indices / stocks batch-profile. |
| `days` | `int ≥ 2` | no | Per-frequency default + range applied server-side. |
| `format` (query) | `json / md` | no (default `json`) | Same convention as every other agent route. |

**Response (JSON):**

```json
{
  "frequency": "d",
  "days": 60,
  "boards": [
    {
      "code": "885595",
      "name": "人形机器人",
      "quote": {
        "price": 1234.5, "change_pct": 1.23, "change_amount": 15.0,
        "open": 1230.0, "high": 1240.0, "low": 1225.0, "prev_close": 1219.5,
        "volume": 15343, "volume_unit": "wan_shou", "amount": 1.25e9,
        "turnover_pct": null, "amplitude_pct": null, "volume_ratio": null,
        "pe_ratio": null, "pb_ratio": null,
        "mcap_yi": null, "float_mcap_yi": null,
        "limit_up": null, "limit_down": null,
        "up_count": 12, "down_count": 5,
        "net_inflow": 1.23, "rank": "229/389"
      },
      "features": {
        "trend":  { "ma": {...}, "ma_change": {...}, "adx": ..., "rsi": {...}, "boll": {...} },
        "pivots": { "window_high": {...}, "swings": [...], "pending": {...}, "params": {...} },
        "volume": { "latest_volume": ..., "vol_ratio_5": ..., "z_anomalies": [...] }
      },
      "errors": { "quote": null, "features": null }
    }
  ],
  "summary": { "requested": 2, "ok": 2, "failed": 0, "elapsed_ms": 187 }
}
```

`ok` here means "at least one of `quote` / `features` succeeded"; entry-level
health is encoded by which `errors{}` keys are null.

Board codes use the THS namespace. The manager tries the complete THS quote
first and can fall back to a fuyao basic snapshot. The THS fetcher resolves
`board_type` from the board cache.

**Frequency translation note:** the public `frequency` string (`"5m"`) is
passed verbatim to `manager.get_board_history` — the board K-line path
validates against `BOARD_KLINE_FREQ_BY_SOURCE["ths"]`, which contains the
**public** strings. `_FEATURE_FREQS[frequency].mgr_frequency` (`"5"`) is
for the stock / index path (`manager.get_kline_data`) only; using it here
would raise `ValueError` → 400 on every minute-frequency request. This is
the inverse of `?adjust=qfq` on `/stocks/{code}/kline`, where the public
string is also passed through.

**Caching.** Every request reads board data through the board
persistence helpers and the data provider manager.

**Errors:**

- `422 invalid_request` (Pydantic + route) — `codes` empty / > 5 /
  unknown `frequency` / `days` outside the per-frequency range.
- Per-board upstream failure → entry-level `errors{}` set; **other boards
  unaffected**. Even an all-failed batch returns `200` with
  `summary.failed = len(codes)`.

**MD projection:** adds a `# 板块批量画像 — {frequency} {days}d` heading
per board entry, the trend / pivots / volume feature blocks
(reused via `_md_feature_block`; identical to indices / stocks batch),
plus a `## 汇总 — requested N, ok N, failed N, elapsed Nms` footer.
Empty feature blocks render `（无数据）` / `（无确认摆动点）` /
`（无 z>2 放量异动）` markers — never a bare `| 字段 |` skeleton.
The `quote` block renders as four sub-tables (价格 / 量价 / 估值 /
板块统计) per [MinimalQuote field inventory](#minimalquote-field-inventory)
— empty subgroups are skipped (per the "no data is dropped" contract).

---

### GET /api/v1/agent/lead-stocks

涨停龙头股服务端排名。按 `连板数 × limit band 涨幅 → 最后涨停时间 → 封单金额`
三层链对 10cm/20cm 涨停股排序，附带涨停原因、完整 quote / info / boards
profile（**不**包含 computed technical indicators——features 计算在
2026-09-06 spec 修订中移除，避免 N+1 fetch 跨 `top_n=20` 顶端时的
延迟膨胀）。替代 LLM agent 客户端手算排名 + N+1 拉数。

**Limit band 分类**（2026-09-06 spec 修订）：

| 区间 | band | `limit_pct` | 含义 |
|---|---|---|---|
| `9.0 ≤ change_pct ≤ 11.0` | **10cm** | `10.0` | 主板 / 中小板 / 创业板非注册制 |
| `19.0 ≤ change_pct ≤ 22.0` | **20cm** | `20.0` | 创业板注册制 / 科创板 |
| 其他（`< 9` / `(11, 19)` / `> 22` / `None`） | — | `0.0`（被排除） | ST / 上游噪声 / 北交所 30cm / 缺数据 |

score 改用 `lb_count × limit_pct`（10 或 20）而非 `lb_count × change_pct` —
消除上游浮点噪声（10.01% vs 9.85% 不再影响排名），让 20cm 同一连板数自然 2× 高于 10cm。

#### Query 参数

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `date` | `YYYY-MM-DD` | 否 | 最新交易日 | trade_calendar 解析 |
| `board_code` | str | 否 | `null` | 传入则与板块成分股做交集 |
| `top_n` | int | 否 | `3` | 范围 `[1, 20]`；超界 422 |
| `format` | `json\|md` | 否 | `json` | md 输出 `text/markdown` |

#### 排序算法（spec §3.4）

1. 调 `manager.get_zt_pool("zt", date)` 取涨停池（失败 → 503）
2. 若 `board_code` 提供：调 `stock_board_cache.get_board_stocks(source="ths")` 与成分股集合做交集（失败 → 503）
3. **Limit band 过滤**：保留 `[9.0, 11.0]` (10cm) 和 `[19.0, 22.0]` (20cm) 两段（**包含边界**）
   - `< 9.0` → `summary.excluded.below_9pct`（ST ~5%）
   - `(11.0, 19.0)` → `summary.excluded.neither_10_nor_20`（上游噪声，e.g. 15%）
   - `> 22.0` → `summary.excluded.above_22pct`（北交所 30cm）
   - `None` → 视为 0 → 落入 `below_9pct`
4. **三层排名**：
   - `score = lb_count × limit_pct` 降序（`limit_pct` ∈ {10.0, 20.0}）
   - `last_seal_time` 升序（None 视为 `99:99:99`）
   - `seal_amount` 降序（None 视为 `-1`）
5. 取前 `top_n`
6. 调 `manager.get_zt_reasons(date)` 拼 `reason`（失败 → 降级，`reason=null` + `errors[]`）
7. 对每只 lead 拿 quote / info / boards profile（features 跳过）

#### 响应字段

参见 `LeadStocksResponse` schema。`summary.excluded` 报告被过滤股票的分桶；
`errors[]` 在 `zt-reasons` 失败时填充 `{block: "reasons", error, message}`；
`warning` 在 volatile date 时透传 `zt-pools.warning`。

**关键字段**：

| 字段 | 类型 | 说明 |
|---|---|---|
| `date` | str | 解析后的日期（YYYY-MM-DD） |
| `board_code` | str \| null | 用户传入值或 null |
| `top_n` | int | 上限回显 |
| `leads[].rank` | int | 1-indexed |
| `leads[].score` | float | `lb_count × limit_pct`（10 或 20）— 由 limit band 决定，不是原始 change_pct |
| `leads[].code` | str | 6 位裸代码 |
| `leads[].change_pct` | float \| null | 当日涨幅原始值（保留上游数据，便于客户端交叉验证 limit band 归类） |
| `leads[].lb_count` | int \| null | 连板数 |
| `leads[].zt_count` | str \| null | "首板"/"3连板" |
| `leads[].last_seal_time` | str \| null | HH:MM:SS |
| `leads[].seal_amount` | float \| null | 元 |
| `leads[].reason` | str \| null | 涨停原因（来自 zt-reasons）|
| `leads[].quote` | MinimalQuote \| null | 完整报价 |
| `leads[].info` | dict \| null | `{source, data}` 公司画像 |
| `leads[].boards` | dict \| null | `{source, data}` 板块归属 |
| `leads[].errors` | list | per-aspect 失败 |
| `summary.requested` | int | 输入 `top_n` |
| `summary.matched` | int | 实际返回数 |
| `summary.elapsed_ms` | int | 处理耗时 |
| `summary.excluded` | dict | `{below_9pct, neither_10_nor_20, above_22pct}` 分桶 |

#### 示例

```bash
curl 'http://localhost:8888/api/v1/agent/lead-stocks?top_n=3&format=md'
```

#### 错误码

- `422 invalid_request`：`top_n` 越界 / `date` 格式错误
- `503 upstream_unavailable`：`zt-pools` 或 `board-stocks` 不可达
- `500 server_error`：内部错误

`zt-reasons` 失败是**降级**而非错误：返回 200、`reason=null`、`errors[]`
记录一条 `{block:"reasons", ...}`，其他字段照常填充。

详见 `docs/superpowers/specs/2026-09-06-agent-lead-stocks-design.md`。

---

### MinimalQuote field inventory

The `quote` block on `/agent/{stocks,indices,boards}/batch-profile`
uses one trimmed 23-field `MinimalQuote` schema (post-2026-08-28)
across all three endpoints. Fields not exposed by the serving
fetcher serialize as `null` (NOT omitted). This matches the
existing `StockQuote` / `BoardQuoteResponse` precedent where
"field present in schema, None upstream" is the documented
contract.

**Field inventory:**

| Field | Type | Stock | Index | Board | Source / note |
|---|---|:---:|:---:|:---:|---|
| `price` | float \| null | ✓ | ✓ | ✓ | UnifiedRealtimeQuote / board dict |
| `change_pct` | float \| null | ✓ | ✓ | ✓ | same |
| `change_amount` | float \| null | ✓ | ✓ | ✓ | same |
| `open` / `high` / `low` / `prev_close` | float \| null | ✓ | ✓ | ✓ | OHLC (board upstream `prev_close`) |
| `volume` | int \| null | ✓ | ✓ | ✓ | Raw value; see `volume_unit` |
| `volume_unit` | string | `"share"` | `"share"` | `"wan_shou"` | Disambiguates raw `volume` (matching `KLineData.volume_unit`) |
| `amount` | float \| null | ✓ | ✓ | ✓ | Unified to 元 (CNY); board upstream is 亿元 × 1e8 — same conversion `/boards/{code}/quote` applies at `routes/boards.py:857` |
| `turnover_pct` | float \| null | ✓ | ✓ | — | stock/index only (board realtime doesn't carry it) |
| `amplitude_pct` | float \| null | ✓ | ✓ | — | Fallback `(high - low) / prev_close * 100` when upstream omitted |
| `volume_ratio` | float \| null | ✓ | ✓ | — | 量比 |
| `pe_ratio` / `pb_ratio` | float \| null | ✓ | — | — | index / board upstream don't expose |
| `mcap_yi` / `float_mcap_yi` | float \| null | ✓ | — | — | Total / float mcap in 亿元 (`/1e8` from `total_mv` / `circ_mv`) |
| `limit_up` / `limit_down` | float \| null | ✓ | — | — | 涨跌停价; Zzshare / Tencent only |
| `up_count` / `down_count` | int \| null | — | — | ✓ | THS board realtime only |
| `net_inflow` | float \| null | — | — | ✓ | 资金净流入 亿元 |
| `rank` | string \| null | — | — | ✓ | e.g. `"229/389"` |

**Unit conventions:**

- `volume` is raw; disambiguate via `volume_unit` (`"share"` for
  stock/index, `"wan_shou"` for board). The two differ by 1e6;
  normalizing into a single integer field would require either
  precision loss (round 万手 → 手) or range overflow (multiply
  万手 by 10000 → 股 into the int64 max-out zone for high-volume
  indices). Disambiguating by `volume_unit` follows the
  `KLineData.volume_unit` precedent.
- `amount` is unified to 元. The board helper multiplies the
  upstream value by 1e8 (board upstream is 亿元); stock/index
  passes through. This matches the rest of the server's public
  API surface (`StockQuote.amount` and `BoardQuoteResponse.amount`
  are both 元).

**MD projection:** Renders as four sub-tables under a `### 行情`
heading — 价格 / 量价 / 估值 / 板块统计. Empty subgroups are
skipped (per-endpoint field presence rules above); partial
subgroups render None cells as `—` (never omitted). Pinned by
`tests/test_agent_batch_features.py::TestFormatMdFeatureCompleteness`.

See `docs/superpowers/specs/2026-08-28-agent-batch-profile-quote-fields-design.md`
for the full design rationale and unit policy.

---

### POST /api/v1/agent/correlation/matrix

Cross-asset (stocks + boards, A-share only) pairwise correlation
matrix. Returns symmetric NxN Pearson + Spearman matrices (N = 2..10,
2 ≤ N ≤ 10) using bars shared by every asset. Use case: "which
boards track the same as my watchlist" or "how tightly does `885595`
track `600519` over 90 d".

```bash
POST /api/v1/agent/correlation/matrix
Content-Type: application/json
```

**Request body:**

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `stocks` | string[] | no | `[]` | 0-10 stock codes (bare 6-digit A-share; pre-normalized via `normalize_stock_code`). |
| `boards` | array | no | `[]` | 0-10 entries; each is either a bare code string (`"885595"` → source defaults to `"ths"`) or `{"code": "885595", "source": "ths" \| "eastmoney"}`. |
| `frequency` | enum | no | `"d"` | One of `d` / `w` / `m` / `1m` / `5m` / `15m` / `30m` / `60m`. |
| `days` | int | no | `90` | Calendar-day window for the alignment; range is frequency-dependent (table below). The route fetches `days + 1` (a +1 buffer for `pct_change`) and reports the actual overlapping bar count in `alignment.common_bars` — for d/w/m that is ~0.7×`days` (non-trading days carry no bars), so request ~1.4× the sample size you want. |
| `methods` | enum[] | no | `["pearson", "spearman"]` | One or both of `"pearson"` and `"spearman"`. De-duped, order preserved. |
| `format` | query | no | `"json"` | `json` (default) or `md` — see [`?format=json\|md` projection](#agent-batch-api). |

**Cross-field:** `len(stocks) + len(boards)` must be in `[2, 10]`. Each
list independently capped at 10.

**`frequency` × `days` validation table** (out-of-range → 422
`bad_request`):

| `frequency` | `days` range | Boards `ths` | Boards `eastmoney` |
|---|---|---|---|
| `d` | 2..365 | yes | yes |
| `w` | 14..1095 | yes | yes |
| `m` | 60..1825 | yes | yes |
| `1m` | 2..3 | yes | **no** → 422 if any board has `source="eastmoney"` |
| `5m` | 2..3 | yes | yes |
| `15m` | 2..5 | yes | yes |
| `30m` | 2..10 | yes | yes |
| `60m` | 2..20 | yes | yes |

The board-source/frequency table is **server-validated in advance** —
the route refuses early with `422` rather than letting
`manager.get_board_history(..., frequency="1m", source="eastmoney")`
explode downstream. Ranges are calendar days; the lower bound guarantees
≥ 2 return observations (minute `days=1` would be trimmed to a single
return → 422). Low d/w/m values can still 422 on holiday/weekend
alignment. THS upstream caps 1m at ~800 most-recent bars, so the `1m`
upper bound is `days ≤ 3` (~3.3 trading sessions).

**Response (200):**

```json
{
  "labels": [
    {"type": "stock", "code": "600519", "name": "贵州茅台", "source": null},
    {"type": "stock", "code": "000858", "name": "五粮液",  "source": null},
    {"type": "board", "code": "881270", "name": "白酒",    "source": "ths"}
  ],
  "frequency": "d",
  "days": 90,
  "alignment": {
    "requested_days": 90,
    "common_bars": 63,
    "missing_after_join": 1
  },
  "matrices": {
    "pearson":  [[1.0, 0.87, 0.41], [0.87, 1.0, 0.39], [0.41, 0.39, 1.0]],
    "spearman": [[1.0, 0.79, 0.32], [0.79, 1.0, 0.34], [0.32, 0.34, 1.0]]
  },
  "errors": []
}
```

| Field | Type | Description |
|---|---|---|
| `labels[i]` | object | `{type, code, name, source}`. Order = request order (stocks block first, then boards block). `labels[i]` corresponds to `matrices.<m>[i][:]`. For stock labels `source` is always `null`; for board labels `source` is the *requested* source (`"ths"` / `"eastmoney"`), **not** the actually-serving fetcher (no per-asset `effective_source` on this composite endpoint). |
| `frequency` / `days` | enum / int | Echoed back so an agent can confirm what the matrix was computed over. |
| `alignment.requested_days` | int | The `days` you asked for. |
| `alignment.common_bars` | int | Number of rows in the inner-joined DataFrame — the actual sample size used to compute the matrix. For d/w/m this is typically **less than `days`** (~0.7× for daily): `days` is a calendar-day window and non-trading days carry no bars, so the trailing trim (ceiling `days+1`) is a no-op there. Minute frequencies return dense bars, so `common_bars` ≈ `days+1`. |
| `alignment.missing_after_join` | int | Dates dropped by the inner-join itself (longest source minus joined length, computed **before** the trailing-window trim so it reflects real date gaps, not calendar padding). |
| `matrices.<method>` | `list[list[float]] \| null` | Symmetric NxN matrix, diagonal=1.0, NaN→0, rounded to 4 dp. `null` when the method wasn't requested. Key always exists for shape checks. |
| `errors[]` | object[] | Per-asset failures. Each: `{type, code, source, reason}` where `reason ∈ {"data_unavailable", "empty", "too_short"}`. Empty on success. |

**Errors:**

- `400 bad_request` — malformed JSON or invalid stock code in `stocks`
  (e.g. `normalize_stock_code` rejected the input).
- `422 bad_request` — `frequency` not in enum, `days` outside
  frequency-dependent range, `methods` empty / unknown, `len(stocks) +
  len(boards)` outside `[2, 10]`, board `source` not in `{"ths",
  "eastmoney"}`, or `frequency × source` pair not allowed (e.g.
  `1m` + `eastmoney`).
- `422 insufficient_assets` — fewer than 2 assets survived after per-item
  failures (no matrix computable). The response body is omitted on this
  hard 422.
- **No 5xx.** Per-item `DataFetchError` is always reported in `errors[]`;
  blanket upstream outages manifest as `len(errors) == N` plus a 422.

**`?format=md` projection:** renders one section per requested method
(`pearson` / `spearman`), each with a header summary, a top-pairs
table sorted by `|ρ|` descending, and the full NxN matrix below:

```markdown
## 相关性矩阵 — pearson (d × 90d)

> 资产数: 3 · 对齐 63/90 个日历日 · 缺失 1 个数据点

### 所有 pair (按 |ρ| 降序)
| # | Pair                                | ρ     |
|---|-------------------------------------|-------|
| 1 | 600519 ↔ 000858                   | 0.87  |
| 2 | 000858 ↔ 881270 (ths)             | 0.39  |
| 3 | 600519 ↔ 881270 (ths)             | 0.41  |

### 完整矩阵 (pearson)
|          | 600519 | 000858 | 881270 (ths) |
|----------|--------|--------|--------------|
| 600519   | —      | 0.87   | 0.41         |
| 000858   | 0.87   | —      | 0.39         |
| 881270   | 0.41   | 0.39   | —            |
```

When `errors[]` is non-empty, an extra `### 数据缺失` subsection
appends one bullet per failed asset. Unlike the other 6 agent
endpoints, this projection is rendered directly via `PlainTextResponse`
inside the route — there is **no JSON-fallback / `X-MD-Render-Error`
header contract**: a template failure surfaces as a 500. The MD body
contains the same fields as the JSON response, no data is dropped.

**Caching.** Every request calculates the correlation matrix from the
requested series fetched through the data provider manager.

**Per-item error isolation:** each fetch is wrapped in
`try/except (DataFetchError, ValueError, KeyError, AttributeError,
TypeError)`. Failure → `errors[]` entry, asset dropped from analysis,
remaining continue. The route never aborts the whole response on a
single failure (unless fewer than 2 survive, which becomes the
`insufficient_assets` 422 above).

**Alignment internals**. Daily, weekly, and monthly bars are aligned by date.
Minute bars are aligned by their Shanghai-market closing timestamps. Each series is sorted and
deduplicated before the inner join, which keeps the bars present in **every** series. Then
`pct_change(fill_method=None)` per column drops the first row. The
final matrix uses `len(returns)` rows; `common_bars` reports the
pre-pct-change size. `np.corrcoef` handles zero-variance columns (NaN
→ 0 via `_finalize_matrix`'s `np.where(np.isnan, 0.0)` fallback).

---

### GET /api/v1/agent/market-stats

Full-market A-share stats aggregator: returns distribution statistics
(mean / median / max / min of `change_pct`, up / down / flat counts,
and a fixed-bucket histogram) for **both** the full stock universe and
the full board universe, **plus the daily zt/dt limit pools**
(post-2026-09-02 — zt/dt moved here from `market-context`). Per-block
error isolation: one upstream failure sets that block to `null` and
surfaces the exception in `errors[]`; the other blocks continue
normally. Use case: "give me a full-market dashboard — distribution +
pools — in one call" without an N+1 fetch + client-side bucket loop.

**Post-2026-09-09**, the `boards` block also surfaces
`top_gainers` / `top_losers` — each a list of up to 3 `BoardMoverEntry`
rows sorted by `change_pct` DESC/ASC. These are computed in-memory
from the same THS board list the aggregate stats already consume; no
extra upstream call. Use case: "which boards drove today's move"
without a separate `/boards/{code}/quote` fan-out.

**2026-09-09 (amended):** `BoardMoverEntry` is **flattened** — the
nested 23-field `MinimalQuote` (and the `subtype` / `source` /
`platecode` identity fields) were dropped. Each entry is now
`code` / `name` / `type` plus the quote fields flat. Unit semantics =
the **THS board-list surface** (amount 亿元 / volume 万手 / net_inflow
亿元) — **not** the quote endpoints' 元 convention (see the field
inventory below). Sparse board types still leave fields `null`
(concept movers typically carry only `change_pct` + `net_inflow`).

```bash
GET /api/v1/agent/market-stats
GET /api/v1/agent/market-stats?include_boards=false
GET /api/v1/agent/market-stats?trade_date=2026-09-01
GET /api/v1/agent/market-stats?format=md
```

**Query parameters:**

| Field | Type | Default | Description |
|---|---|---|---|
| `include_boards` | bool | `true` | When `false`, the boards block is skipped — no boards upstream call is made. The `boards` field is **still present in JSON as `null`**; presence is NOT a signal that boards were attempted — read `summary.requested`. |
| `include_pools` | bool | `true` | When `false`, the zt/dt upstream calls are **not** made (pool upstream is skipped). The `limit_pools` field is **still present in JSON as `{zt: null, dt: null}`**. Same rule as `include_boards`: field presence ≠ upstream attempt. |
| `trade_date` | string | `trade_calendar.get_latest_trade_date_on_or_before(today)` | `YYYY-MM-DD`; controls the `date=` parameter on `manager.get_zt_pool(pool_type=...)`. Affects `limit_pools` only (does NOT affect `stocks` / `boards` — those are real-time). Malformed values → 400. |
| `format` | enum | `"json"` | `json` (default) or `md` — see [`?format=json\|md` projection](#agent-batch-api). |

**Response (200):**

```json
{
  "stocks": {
    "sample_size": 5123,
    "mean_pct":   0.32,
    "median_pct": 0.18,
    "max_pct":   11.20,
    "min_pct":   -9.85,
    "up_count":   2840,
    "down_count": 2150,
    "flat_count":   133,
    "bin_width":   3.0,
    "buckets": [
      {"label":"(-∞, -12%]", "lower":null, "upper":-12.0, "count":   8},
      {"label":"(-12%, -9%]", "lower":-12.0, "upper": -9.0, "count":  42},
      {"label":"(-9%, -6%]",  "lower": -9.0, "upper": -6.0, "count": 185},
      {"label":"(-6%, -3%]",  "lower": -6.0, "upper": -3.0, "count": 712},
      {"label":"(-3%, 0)",    "lower": -3.0, "upper":  0.0, "count":1100},
      {"label":"0% (平盘)",   "lower":  0.0, "upper":  0.0, "count": 133},
      {"label":"(0, +3%]",    "lower":  0.0, "upper":  3.0, "count":1650},
      {"label":"(+3%, +6%]",  "lower":  3.0, "upper":  6.0, "count": 920},
      {"label":"(+6%, +9%]",  "lower":  6.0, "upper":  9.0, "count": 310},
      {"label":"(+9%, +12%]", "lower":  9.0, "upper": 12.0, "count":  55},
      {"label":"(+12%, +∞)",  "lower": 12.0, "upper":null,  "count":   8}
    ]
  },
  "boards": {
    "sample_size": 320,
    "mean_pct":   0.15,
    "median_pct": 0.10,
    "max_pct":    5.40,
    "min_pct":   -3.20,
    "up_count":   168,
    "down_count": 138,
    "flat_count":  14,
    "bin_width":   1.0,
    "source":     "ths",
    "buckets": [
      {"label":"(-∞, -3%]", "lower":null, "upper":-3.0, "count":  6},
      {"label":"(-3%, -2%]", "lower":-3.0, "upper":-2.0, "count": 11},
      {"label":"(-2%, -1%]", "lower":-2.0, "upper":-1.0, "count": 38},
      {"label":"(-1%, 0)",   "lower":-1.0, "upper": 0.0, "count": 78},
      {"label":"0% (平盘)",  "lower": 0.0, "upper": 0.0, "count": 14},
      {"label":"(0, +1%]",   "lower": 0.0, "upper": 1.0, "count": 89},
      {"label":"(+1%, +2%]", "lower": 1.0, "upper": 2.0, "count": 56},
      {"label":"(+2%, +3%]", "lower": 2.0, "upper": 3.0, "count": 22},
      {"label":"(+3%, +∞)",  "lower": 3.0, "upper":null, "count":  6}
    ],
    "top_gainers": [
      {"code": "881154", "name": "半导体", "type": "industry",
       "change_pct": 5.40, "amount": 12.0, "volume": 2345678,
       "up_count": 23, "down_count": 5, "net_inflow": 4.5}
    ],
    "top_losers": [
      {"code": "881127", "name": "煤炭", "type": "industry",
       "change_pct": -3.20, "amount": 5.0, "volume": 1000000,
       "up_count": 2, "down_count": 18, "net_inflow": -2.1}
    ]
  },
  "limit_pools": {
    "zt": [
      {"code": "600519", "name": "贵州茅台", "price": 1820.50, "change_pct": 10.01,
       "amount": 4.2e9, "circ_mv": null, "total_mv": 2.28e12, "turnover_pct": 0.18,
       "lb_count": 2,
       "first_seal_time": "09:30:00", "last_seal_time": "09:30:00",
       "seal_amount": 1.23e8, "seal_count": 0, "zt_count": "1天/2板"}
    ],
    "dt": [
      {"code": "000001", "name": "平安银行", "price": 10.50, "change_pct": -10.01,
       "amount": 8.5e8, "circ_mv": null, "total_mv": 2.0e11, "turnover_pct": 0.42,
       "lb_count": 1,
       "first_seal_time": "14:00:00", "last_seal_time": "14:00:00"}
    ]
  },
  "errors": [],
  "summary": {"requested": 4, "ok": 4, "failed": 0, "elapsed_ms": 220}
}
```

| Field | Type | Description |
|---|---|---|
| `stocks` | object \| null | Stock universe statistics, or `null` if `manager.get_realtime_quotes("csi")` failed. |
| `boards` | object \| null | Board universe statistics, or `null` if `stock_board_cache.get_board_list(source="ths", include_quote=True)` failed. `null` also when `include_boards=false` (no upstream attempt). |
| `stocks.sample_size` / `boards.sample_size` | int | Number of non-None `change_pct` values used. May be smaller than the full universe when upstream returns rows without `change_pct`. |
| `stocks.{mean,median,max,min}_pct` | float \| null | Aggregates over the sample. `null` if `sample_size == 0`. |
| `stocks.up_count` / `down_count` / `flat_count` | int | `up` = `change_pct > 1e-9`; `down` = `< -1e-9`; `flat` = `\|change_pct\| ≤ 1e-9` (covers upstream-reported "exactly 0" and float-near-zero). |
| `stocks.buckets` / `boards.buckets` | object[] | **Fixed template** — always the full 11 (stocks) / 9 (boards) buckets in the same order, even when `sample_size == 0` (all counts then `0`). Clients can render a stable table shape regardless of how thin the data is. |
| `stocks.buckets[i].{label,lower,upper}` | str / float \| null | Bucket label and edges. `lower == upper == 0` for the flat bucket; one of `{lower, upper}` is `null` for ±∞ boundary buckets; otherwise left-open right-closed `[lower, upper]` (e.g. `(-3%, 0)` for the right-open bucket adjacent to the flat bucket — see bucket convention note below). |
| `stocks.buckets[i].count` | int | Number of values falling in this bucket. |
| `boards.source` | str | `"ths"` (or `"persistence"` if served from cache without a refresh). Mirrors the `effective_source` semantics of `/boards/{code}/stocks`. |
| `boards.top_gainers` | object[] | **Post-2026-09-09.** Up to 3 boards with the highest `change_pct`. Each entry follows the [`BoardMoverEntry`](#boardmoverentry-field-inventory) contract. Absent when `boards` is null (`include_boards=false` or upstream raised). Empty `[]` when the upstream returned 0 rows with non-None `change_pct`. |
| `boards.top_losers` | object[] | **Post-2026-09-09.** Same shape as `top_gainers` but sorted by `change_pct` ASC. |
| `limit_pools.zt` | object[] \| null | ZT pool list. **`null` in pre-market** (池子未成形) OR when the upstream call failed OR `include_pools=false`. Empty list `[]` is distinct from `null` (means "fetch succeeded, 0 stocks"). Each item follows the `ZTPoolStock` contract — see the [field inventory below](#limit_pools-field-inventory). |
| `limit_pools.dt` | object[] \| null | DT pool list. Same null semantics. Same field inventory as `zt`. |
| `errors[]` | object[] | Per-block failures: `{block, error, message}` where `block` ∈ `stocks` \| `boards` \| `zt_pool` \| `dt_pool`. Empty on success. See error isolation matrix below. |
| `summary` | object | `{requested, ok, failed, elapsed_ms}` — `requested` is the **number of actual upstream attempts** (varies by `include_boards` / `include_pools`; default with all four blocks enabled: `requested=4`). Same contract as `IndicesBatchProfileResponse` / the slim `MarketContextResponse`. |

#### `limit_pools` field inventory

Each item in `limit_pools.zt[]` / `limit_pools.dt[]` follows the
`ZTPoolStock` schema (see `stock_data/api/schemas.py`). Fields a
caller can rely on across all upstream fetchers:

| Field | Type | Description |
|---|---|---|
| `code` | string | Bare 6-digit stock code. |
| `name` | string | Stock name. |
| `change_pct` | float | `change_pct` at the moment of the pool snapshot. |
| `first_seal_time` | string \| null | First seal time `HH:MM:SS` (zzshare normalizes `"HH:MM"` → `"HH:MM:SS"`). |
| `last_seal_time` | string \| null | Last seal time `HH:MM:SS`. |
| `lb_count` | int \| null | Consecutive limit-up count (涨停连板) for zt / consecutive limit-down count for dt. |
| `turnover_pct` | float \| null | Turnover rate (%). |
| `seal_amount` | float \| null | Seal amount / 封单金额 (元). **ZT-only in practice**; DT pools typically `null`. |
| `seal_count` | int \| null | Seal-break count (炸板次数). |
| `zt_count` | string \| null | "x天/y板" notation. **ZT-only**. |
| `amount` / `circ_mv` / `total_mv` | float \| null | Trading amount + market-cap fields (元). |

> ⚠️ **`industry` is not a field** — no fetcher populates a per-stock
> 行业 on zt/dt pool items, and `ZTPoolStock` does not declare it.
>  zzshare's `area/industry_left empty` upstream contract carries
>  through unchanged. A backfill path is a separate spec item.

#### `BoardMoverEntry` field inventory

Each item in `boards.top_gainers[]` / `boards.top_losers[]` follows
the `BoardMoverEntry` schema (`stock_data/api/schemas.py`).
**Post-2026-09-09 amendment: flattened** — the quote fields sit
directly on the entry (no nested `MinimalQuote`, and the `subtype` /
`source` / `platecode` identity fields were dropped). Each field maps
1:1 from a `stock_board_cache.get_board_list(source="ths",
include_quote=True)` row.

| Field | Type | Unit | Description |
|---|---|---|---|
| `code` | string | | Board code, in the serving source's own namespace: THS platecode (`881xxx` industry, `885xxx`/`886xxx` concept), zzshare `801xxx`/`803xxx`/`710xxx`/`883xxx`, EastMoney `BKxxxx`, Zhitu `sw_xxx`. |
| `name` | string | | Board name (Chinese). |
| `type` | string | | `"concept"` / `"industry"`. |
| `change_pct` | float \| null | % | Day change. Always non-null on emitted entries (it is the sort key). |
| `amount` | float \| null | 亿元 | Board turnover. Every source reports 亿元 — zzshare's native 元 is converted in ZzshareFetcher, not at a merge step (the merge is gone). NOT the quote endpoints' 元 convention. |
| `volume` | int \| null | 万手 | Board volume. THS industry-rank rows only. |
| `up_count` / `down_count` | int \| null | | Rising / falling member counts. THS industry-rank rows only. |
| `net_inflow` | float \| null | 亿元 | Net capital inflow (pass-through, NOT ×1e8). |

**Sparseness by row origin** — fields are `null` (not absent) when the
upstream didn't supply them:

| Row origin | `change_pct` | `amount` | `volume` | `up_count`/`down_count` | `net_inflow` |
|---|---|---|---|---|---|
| THS concept (gnSection) | ✓ | — | — | — | ✓ |
| THS industry (rank table) | ✓ | ✓ | ✓ | ✓ | ✓ |
| zzshare (plates_rank) | ✓ | ✓ | — | — | — |

So concept movers — which dominate most days' top lists — typically
carry only `change_pct` + `net_inflow`; `amount` / `volume` /
`up_count` / `down_count` are `null` for them. This is an upstream
constraint, not a projection.

The MD projection renders the same fields in an 8-column table
(`成交额(亿)` / `成交量(万手)` / `资金净流入(亿)` headers make the
亿元/万手 units explicit; no division — the JSON already carries 亿元).

**Algorithm** (top movers selection):

1. Filter rows to those with finite numeric `change_pct` (excludes
   `None` / non-numeric — same predicate the aggregate stats use at
   `agent.py:1547`).
2. `top_gainers` = sorted DESC → first 3.
3. `top_losers` = **same eligible set** sorted ASC → first 3.
4. **Tie-break**: `code` ASC for determinism.
5. If fewer than 3 rows qualify, emit the available rows; do NOT pad.

**Both lists mirror the same eligible set** — there is **no sign
 filter**. With N eligible rows + top_n=3, `len(top_gainers) ==
 len(top_losers) == min(N, 3)`. The two lists may contain the same
 board at different ranks if `change_pct == 0.0`.

**Cache impact**: none. The boards block already makes ONE upstream
call site (`stock_board_cache.get_board_list`, one THS call);
top movers are pure in-memory sort over the rows already in cache.
`make_market_stats_cache_key` signature and value are unchanged;
60s TTL via `QUOTE_CACHE` covers the new fields automatically.

**Error isolation matrix** (per `block` field of `errors[]`):

| `block` value | Triggering condition |
|---|---|
| `stocks` | `manager.get_realtime_quotes("csi")` raised. |
| `boards` | `stock_board_cache.get_board_list(source="ths", include_quote=True)` raised OR `include_boards=false` was set. |
| `zt_pool` | `manager.get_zt_pool(pool_type="zt", date=...)` raised OR `include_pools=false` was set OR `pre-market` (no pool yet). |
| `dt_pool` | Same as `zt_pool`, for `pool_type="dt"`. |

**Cache:** `make_market_stats_cache_key(include_pools, include_boards, trade_date)` →
`agent_market_stats:<include_pools>:<include_boards>:<trade_date>`.
All three query parameters participate in the key — a same-shape
request with a different `trade_date` (or different `include_pools`)
uses a different cache entry. Agents that re-fetch with stale dates
must not hit yesterday's pool snapshot.

**Bucket convention** (left-open right-closed with flat-first routing):

- Interior buckets use `(lower, upper]` — i.e. `lower < v ≤ upper`. So
  `-3.0` lands in `(-6%, -3%]` (the right-closed upper), and `-9.0` lands
  in `(-12%, -9%]` for the same reason.
- The 0-adjacent buckets (`(-3%, 0)` / `(-1%, 0)`) are **right-open** —
  the label uses `)` not `]` — because the `{0}` flat bucket absorbs all
  near-zero values first (`|v| ≤ 1e-9` → flat bucket, NOT the adjacent
  bucket).
- The flat bucket `{0}` is `{lower=0, upper=0, label="0% (平盘)"}` and
  is checked FIRST in the assignment logic.
- ±∞ boundary buckets (`(-∞, -12%]` / `(+12%, +∞)` for stocks;
  `(-∞, -3%]` / `(+3%, +∞)` for boards) use `None` for the unbounded side.

**Caching.** The cache key includes `include_boards`, `include_pools`
and the resolved trading date. JSON and Markdown share one entry in
`QUOTE_CACHE` with a default TTL of 60 seconds. Cached responses can
include per-block errors.

**Error isolation matrix** (all return `200`; partial data is signaled by `null` blocks + `errors[]`):

| Failure | `stocks` | `boards` | `errors[]` | HTTP |
|---|---|---|---|---|
| Both upstream OK | populated | populated | `[]` | 200 |
| Only stocks fails | `null` | populated | `[{"block":"stocks",...}]` | 200 |
| Only boards fails | populated | `null` | `[{"block":"boards",...}]` | 200 |
| Both fail | `null` | `null` | 2 entries | 200 |
| `include_boards=false` | populated | `null` (not attempted) | `[]` | 200 |

**Errors:**

- `422 invalid_request` (Pydantic) — `format` value other than `json` / `md`.
- **No 5xx.** Upstream failures always surface in `errors[]` with the
  block name, exception class, and message. The endpoint never aborts
  the whole response on a single failure.

**`?format=md` projection:** renders each block (个股 + 板块) as a markdown
table with the same fields as JSON (sample size, six summary stats,
up/down/flat counts, bucket distribution with 占比 column), plus the
errors list and the standard summary line. The same `_render_agent` JSON-
fallback contract applies: a template failure returns JSON with an
`X-MD-Render-Error` header (data is never dropped on the way out).

