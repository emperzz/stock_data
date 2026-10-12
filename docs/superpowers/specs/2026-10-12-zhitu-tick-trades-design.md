# 个股逐笔成交 API（Zhitu + 本地持久化）设计

日期：2026-10-12 · 状态：待用户审阅 · 分支：实现走 `feat/*`，本文档直接进 master

## 1. 目的与背景

客户端（AI agent / 画图工具）需要"某只股票某天的逐笔成交"来绘制
价位×成交量分布（成交分布直方图 / 组价图）。聚合与分箱在客户端完成，
服务端只提供原始逐笔事实。

上游能力来自智兔（Zhitu）两组共 4 个端点：

| 端点 | URL | 说明 |
|---|---|---|
| 当天逐笔（沪深） | `GET /hs/real/zbjy/{code}` | `docs/zhitu/05-realtime-trading.md` L63 |
| 历史逐笔（沪深） | `GET /hs/real/zbjy/{yyyyMMdd}/{code}` | 同上 L584，归档自 **2026-08-13** 起 |
| 当天逐笔【京】 | `GET /bj/stock/real/zbjy/{code}` | `docs/zhitu/15-beijing-a-share-api.md` L264 |
| 历史逐笔【京】 | `GET /bj/stock/real/zbjy/{yyyyMMdd}/{code}` | 同上 L304，与沪深同源归档 |

设计要点（用户已确认的决策见 §11 决策记录）：server 只暴露**一个**端点，
按日期自动选择 4 条上游路径；历史数据不可变，落 SQLite 持久化，不重复打上游。

## 2. 上游实测事实（2026-10-12 探测，token 已配置）

以下为本设计实现前的真实探测结论，**与文档冲突处以实测为准**：

1. **成功响应是 JSON 数组**，字段 `d/t/v/p/ts`；`v` 单位股、`p` 单位元、
   `ts ∈ {0,1,2}`（0 中性 / 1 买 / 2 卖，快照级外内盘归责，非真逐笔）。
2. **实测顺序是时间升序**（首行 09:15:00、末行 15:00:00 / 15:29:28），
   文档声称"按时间倒序"——**不可信文档**。fetcher 必须显式按 `t` 升序排序，
   不依赖上游顺序。当天 600000 = 4370 行、昨日 = 4473 行、920000 = 322/428 行。
3. 存在 **15:00 之后时间戳**的成交行（如 `15:28:46`，盘后固定价格交易时段），
   fetcher 原样保留，不做时段过滤。
4. **错误一律 HTTP 200 + JSON 对象 `{"error": "404:…"}`**，非 HTTP 状态码：
   - 早于归档起点 → `{"error":"404:历史数据自2026-08-13起积累…"}`
   - 非交易日 / 无效代码 → `{"error":"404:资源不存在…"}`
   - error 文案是 **GBK 编码**（UTF-8 解码为乱码）；成功数据纯 ASCII 不受影响。
   fetcher 判定规则：**解析结果是 list → 成功（可为空）；是 dict（或非 list）→ `DataFetchError`**。
5. 当天 leg 盘中约 60 分钟更新一批，收盘后盘后任务定稿；
   历史 leg 返回定稿数据（次日请求 `date=昨日` 时上游盘后任务已过完成时点，
   见 §5 残余风险的接受决策）。

## 3. 架构与数据流

```
GET /api/v1/stocks/{code}/ticks?date=YYYY-MM-DD          api/routes/stocks.py 新路由
  │ 路由层校验（ValueError→400 归路由，fetcher 不抛参数异常）：
  │   _reject_invalid_stock_code(code)（指数代码给 /indices 重定向文案）
  │   date 格式、date 晚于今天 → 400
  ▼
persistence/tick_daily.get_ticks(code, date, manager)     ← 日期策略唯一决策点（pool_daily 先例）
  │  ① date <  _TICK_ARCHIVE_START("2026-08-13") → status="before_archive"，不读 DB、不打上游
  │  ② not is_trade_date(date)                  → status="non_trading_day"，不读 DB、不打上游
  │  ③ date == today                            → manager 直连，不读不写 DB，finalized=False
  │  ④ 历史交易日                                → 读 DB → miss 则 manager → 落盘 → finalized=True
  ▼
manager.get_tick_trades(code, date) → _with_failover('csi', STOCK_TICK)   （唯一 provider：zhitu）
  ▼
ZhituFetcher.get_tick_trades(code, date)
     URL 二维选择：code_to_exchange(code)=="BJ" ? /bj/stock/real/zbjy/ : /hs/real/zbjy/
                   date==today ? 无日期段（当天 URL） : 加 /{yyyyMMdd}/ 段
     list→归一化+升序返回；dict-error / 网络错 / 非 list → DataFetchError
```

"当天 vs 历史"的判定同时存在于 persistence（要不要落盘）和 fetcher（选哪条 URL）
两处，但语义不同：前者是**数据可用性策略**（定稿规则），后者是**传输路径选择**。
两处都以 `date == date.today()`（server CST 全局假设）为界，同源同值。

## 4. 数据契约

### 4.1 fetcher 归一化逐笔行

```json
{"time": "15:00:00", "price": 9.67, "volume": 668800, "side": "sell"}
```

- 按 `time` 字符串升序（`HH:MM:SS` 定宽格式，字典序即时间序）。
- `volume` 单位**股**（与 `KLineData.volume_unit="share"` 同口径）。
- `side`：`ts` 0→`"neutral"`、1→`"buy"`、2→`"sell"`；其他值视为坏行丢弃
  （计数 + logger warning）。
- 坏行规则：缺任一必备字段或类型不可转换的行丢弃并 warning；
  全部行被丢弃或结构非法 → `DataFetchError`（**不落盘**）。
  停牌导致的合法空数组照常返回并允许落盘。

### 4.2 响应模型（`api/schemas.py` 新增 `TickTradesResponse`）

| 字段 | 类型 | 说明 |
|---|---|---|
| `stock_code` | str | 裸 6 位（canonical，不带后缀） |
| `name` | str\|null | 股票名（`persistence.stock_list.get_stock_name`，查不到为 null） |
| `date` | str | 查询归属日 `YYYY-MM-DD` |
| `data_status` | str | `"ok"` / `"non_trading_day"` / `"before_archive"` |
| `data_available_from` | str\|null | 仅 `before_archive` 时 `"2026-08-13"`，否则 null |
| `finalized` | bool | `date < today` 为 true；当天 leg false |
| `volume_unit` | str | 恒 `"share"` |
| `ticks` | list[dict] | §4.1 行；非 `ok` 状态恒 `[]` |
| `source` | str | `"zhitu"`（实时拉取/当天）或 `"persistence"`（历史 DB 命中） |

**三态语义不可混**（board-overlap 事故原则："unknown 永远不能伪装成事实"）：

- `ok + ticks=[]`：停牌整日无成交——**真事实**；
- `non_trading_day`：该日未开盘——真事实，空是正确答案；
- `before_archive`：上游没存过——**无法得知**，绝非"零成交"。

### 4.3 路由参数

- `date`（可选，`YYYY-MM-DD`）：缺省解析为 `get_latest_trade_date_on_or_before(today)`
  （交易日→今天本身，周末/节假日→最近交易日）。
- 未来日期、格式错误 → 400 `{"error":"invalid_request", ...}`。

## 5. 持久化（`data_provider/persistence/tick_daily.py`）

```sql
CREATE TABLE IF NOT EXISTS tick_daily (
    stock_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,      -- YYYY-MM-DD
    payload    BLOB  NOT NULL,     -- zlib.compress(json.dumps(归一化 ticks).encode("utf-8"))
    row_count  INTEGER NOT NULL,   -- 与 payload 同写；空日=0，用于完整性自检与调试
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stock_code, trade_date)
);
```

- `init_schema()` 幂等，沿用 `pool_daily.py` 的 `_schema_initialized_paths`
  按路径去重模式，并在 persistence 包初始化处随 pool_daily 一起注册。
- **写入时机**：仅 §3 的 ④（历史交易日、fetch 成功）。当天永不写；
  `before_archive`/`non_trading_day` 永不写（它们根本没有 fetch 调用）。
  合法空日写 `row_count=0` + 空数组 blob，下次命中直返，不再打上游。
- **读取**：有行即返回（含 `row_count=0`）；区分"有行=查过"与"无行=未查"。
- gzip：整天约 4400 行 JSON ≈ 300KB → zlib 后 40-60KB。编解码收进
  `_encode_payload` / `_decode_payload` 两个 helper，不散落。
- 并发 miss 双写：同一定稿数据 `INSERT OR REPLACE` 幂等覆盖，接受。
- **已接受的残余风险**（用户确认）：凌晨 0 点后、上游盘后定稿任务尚未完成的
  时窗内，若恰好首次请求"昨天"，可能落一份不完整数据且按不可变约定不再刷新。
  时窗窄（定稿在晚间）+ 需恰好首查，v1 接受；不加"次日 06:00 门槛"保险。
  若日后需要，钩子在 `_write` 前加时间门即可，响应契约不变。

## 6. 缓存与限频

- `api/cache.py` 新增 `_ticks_cache: TTLCache(maxsize=64, ttl=_TTL_STOCK_TICKS)`；
  `get_ticks_cache()` 访问器，命名与其余 per-capability cache 一致。
- 新 env 变量 `CACHE_TTL_STOCK_TICKS`，默认 **600** 秒（上游当天 leg 本身 60 分钟
  一批，600s 足够；历史 leg 的正确缓存是 SQLite，TTL 命中只是省一次本地读）。
  maxsize=64 是内存上限约束：单响应 ~350KB，256 槽会到 90MB，不可取。
- 受 `ENABLE_API_CACHE` 总开关控制（`cache_endpoint` 装饰器现有行为）。

## 7. Capability 与 manager

- `DataCapability.STOCK_TICK = auto()  # 个股逐笔成交（某天全日，zhitu 单源）`
- `CAPABILITY_TO_METHOD[STOCK_TICK] = "get_tick_trades"`（`test_capability_method_map.py` 强制）。
- `ZhituFetcher.supported_data_types` 追加 `STOCK_TICK`；其余 12 个 fetcher 不动。
- `DataFetcherManager.get_tick_trades(stock_code, trade_date)` 走
  `_with_failover(market='csi', capability=STOCK_TICK)`，**不开**
  `empty_is_failure`（停牌空日是真事实，dragon-tiger 式短路不适用于此）。
- 单 provider 时 failover 链长度为 1，符合先例（NORTH_FLOW）。

## 8. 路由与 explorer

- 文件 `api/routes/stocks.py`，路径 `/stocks/{code}/ticks`。
- 装饰器栈（硬性规定顺序）：
  `@router.get → @endpoint_meta(summary=..., markets=["csi"], capabilities=[DataCapability.STOCK_TICK]) → @map_errors → @cache_endpoint(...) → def get_tick_trades(...)`
  （同步 handler；`@endpoint_meta` 必须原样返回 func，否则 manifest 静默丢路由）。
- `@endpoint_meta` 提供后，explorer 列表、`/control/fetcher-test`
  Stage 2 drill-down（zhitu 行）自动出现，无需 explorer 侧改动。
- 错误→状态码：路由校验 ValueError → 400；`DataFetchError` → 503；
  其余 → 500 `{"error":"internal_error"}`（均依赖 map_errors，不手写 try/except）。

## 9. 错误处理矩阵

| 场景 | fetcher | persistence | 路由 |
|---|---|---|---|
| 上游 200 + list（含空） | 归一化返回 | 历史 leg 落盘 | 200 `ok` |
| 上游 200 + `{"error":…}` | `DataFetchError`（文案 GBK 解码容错） | 不写 | 503 |
| 上游非 list 结构 / 全部坏行 | `DataFetchError` | 不写 | 503 |
| 网络错误 / 超时 | tenacity 重试后 `DataFetchError` | 不写 | 503 |
| date < 2026-08-13 | （不被调用） | `before_archive` | 200 + null ticks |
| 非交易日 | （不被调用） | `non_trading_day` | 200 + null ticks |
| date 未来 / 格式错 | （不被调用） | （不被调用） | 400 |
| 指数代码（000300 等） | — | — | 400 重定向文案（`_reject_invalid_stock_code` 现有分支） |
| 不在 stock_list 的代码 | （不被调用） | （不被调用） | 400 not-found 文案（`_reject_invalid_stock_code`） |
| 在列表但 zhitu 无数据（如已退市） | `DataFetchError`（上游 dict-error） | 不写 | 503 |

代码合法性由路由层 `_reject_invalid_stock_code` 按 stock_list 判定（400）；
"在列表但上游逐笔覆盖缺失"无法预判，落 503——与其余按代码查询端点的
现行分层一致（路由管可判定的，fetcher 故障归 503）。

## 10. 测试计划

Fixture 一律**镜像 §2 实测 payload**（字段名、顺序、GBK 错误 envelope），
记忆规则 fixture-must-match-real-upstream：

- `tests/test_zhitu_tick_fetcher.py`
  - URL 四象限选择（HS/BJ × 当天/历史），断言最终请求 path；
  - 升序排序与文档倒序声称无关——构造乱序输入验证显式排序；
  - `ts→side` 映射、未知 ts 坏行丢弃、缺字段行丢弃、全坏→`DataFetchError`；
  - dict-error envelope → `DataFetchError`；
  - `live_network` 标记的真实探针一条（600000 昨日）。
- `tests/test_tick_daily_persistence.py`（temp DB，monkeypatch manager）
  - ①② 两个闸门**断言 manager 未被调用**（before_archive / 非交易日）；
  - 当天 leg：断言无读无写；
  - 历史 miss→fetch→写→再读命中 `source="persistence"` 且 manager 不再被调；
  - 空日 `row_count=0` 落盘并命中（不再打上游）；
  - gzip roundtrip 与 `row_count` 一致性。
- `tests/test_routes_ticks.py`
  - 三态响应矩阵（ok/non_trading_day/before_archive 各自 status/ticks/
    data_available_from/finalized/source）；
  - 缺省 date 解析（周末→最近交易日）；400 四例（未来日 / 坏格式 / 指数码
    重定向文案 / 不在 stock_list 的 not-found 文案）；
  - 契约字段全在（`name` 可为 null）。
- 自动覆盖：`test_capability_method_map.py`、explorer manifest、
  `test_map_errors_async_handlers.py`（sync handler 不受约束）。

## 11. 决策记录

| # | 决策 | 理由 |
|---|---|---|
| D1 | BJ 一起做（4 条 URL 全接） | 用户要求；实测【京】端点同构、同源归档，fetcher 仅加一个前缀分支 |
| D2 | `200 + data_status` 枚举而非 404 | agent 循环回填不需异常分支；404 体携带 `data_available_from` 不自然；三态不可混（board-overlap 教训） |
| D3 | 只回原始逐笔，不做服务端聚合、无 `?format=md` | 客户端自聚合（用户选择）；md 渲染 4400 行无意义；价位聚合有任意分箱问题 |
| D4 | 每天一行 gzip blob 而非每笔一行 | 唯一访问单元是整天；SQL 行级切片无消费方；写入/读取/体积全占优；pool_daily 行级先例的动机（按票查行）在这里不存在 |
| D5 | 定稿规则 = 跨过日界即落盘，接受凌晨未定稿窄窗 | 用户确认；定稿任务在晚间完成 + 需恰好凌晨首查该票该日，概率极低；补救钩子位置已在 §5 标注 |
| D6 | 顺序以实测为准（升序），fetcher 显式排序 | §2.2 实测与文档矛盾，不信任上游顺序 |
| D7 | 上游顺序判定/闸门全在 persistence，fetcher 不做日期策略 | pool_daily "日期策略集中一处" 先例；fetcher 只按 date==today 选 URL（传输层事实） |

## 12. 明确不做（YAGNI）

- 服务端价位/时段聚合参数、`?format=md`；
- 历史批量回填脚本 / 调度器（懒落盘已覆盖使用模式）；
- 真逐笔（委托级）数据（上游本身是 3 秒快照聚合，给不出）；
- 当日 leg 收盘后自动转存（由次日首次请求懒触发，见 D5）；
- 其他 fetcher 的 STOCK_TICK 能力（暂无第二提供方）。

## 13. 文档改动清单

- `zhitu_fetcher.py` module docstring：4 端点、单位、限频、GBK-error、实测顺序事实；
- `docs/api-reference.md`：新端点节（三态语义表 + payload 体积提示：单日 ~4400 行 /
  ~350KB，agent 应逐日拉取而非多日扇出）；
- `docs/source-tracking.md`：`/stocks/{code}/ticks` 行（`zhitu` / `persistence`）；
- `.env.example`：`CACHE_TTL_STOCK_TICKS`；
- `CLAUDE.md`：fetcher overview 表 Zhitu 行 capabilities 追加 `STOCK_TICK`、
  API→Capability 路由表加行、Standardized Data Schema 加三态语义要点。
