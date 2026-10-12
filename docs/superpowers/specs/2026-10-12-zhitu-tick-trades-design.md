# 个股逐笔成交 API（Zhitu + 本地持久化）设计

日期：2026-10-12 · rev2（subagent 对抗评审后修订：2 P0 + 5 P1 全部验证属实并修复，P2 择要纳入）· rev4（代码实现 + 第二轮 code review：P1 陈旧日历纳入 D8、P2-3 键形制自愈纳入 §5、spec 三处文字按"测试是契约"回改 §4.1/§4.3/§5，实现期偏离常量重命名 `TICK_ARCHIVE_START` 同步）· 状态：已实现并通过全套 · 分支：实现走 `feat/*`，本文档直接进 master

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
  │ 路由层校验（ValueError→400 归路由，fetcher 不抛参数异常）——两层，模式照抄
  │ _require_csi_stock_code（stocks.py L777-800，其 docstring 明写 _reject_invalid_stock_code
  │ 只是 POSITIVE existence check，HK 码暖化后会通过）：
  │   a) market_tag(code) != "csi" → 400 not-A-share 文案
  │   b) _reject_invalid_stock_code(code, endpoint_kind="ticks", manager=...)
  │      —— 指数码命中 helpers.py L135 的 .get() fallback 文案
  │      （"This endpoint does not serve index codes."；**禁止**给
  │      _INDEX_CODE_HINT_TEMPLATES 加 "ticks" 模板——没有 /indices/{code}/ticks 可指）
  │   date 格式、date 晚于今天 → 400
  ▼
persistence/tick_daily.get_ticks(code, date, manager)     ← 日期策略唯一决策点（pool_daily 先例）
  │  ① date <  TICK_ARCHIVE_START("2026-08-13") → status="before_archive"，不读 DB、不打上游
  │     （纯字符串比较，不依赖日历，日历冷/陈旧下依然正确工作）
  │  ② 日历闸门（见下"日历覆盖判定"）：确认非交易日 → status="non_trading_day"，不读 DB、不打上游
  │  ③ date == today                            → manager 直连，不读不写 DB，finalized=False
  │  ④ 历史交易日                                → 读 DB → miss 则 manager → 落盘 → finalized=True
  │
  │ 日历覆盖判定（P1-5 空表 + 评审 P1 陈旧非空，统一为一条不变式）：
  │ 日历是"覆盖至 latest 交易日的完整清单"——某日在 latest 之内查无 = 真非交易日；
  │ 落在 latest 之外（空表，或进程跨年跑过 TRADE_CALENDAR_END_YEAR / 从旧备份恢复的
  │ 陈旧非空表）= unknown。is_trade_date 对两者都返回 False（trade_calendar.py L128-139），
  │ 直接当闸门结果会把 unknown 伪报成 non_trading_day（D8 禁止）。判定基准取
  │ **查询日**（比 routes/calendar.py L58-60 的"vs today"更严）：
  │   - _ensure_calendar(manager, need_date)：latest_cached >= need_date 即通过；
  │     否则经 manager.get_trade_calendar() best-effort 暖化一次后复查；
  │   - 暖化后仍 latest < need_date（含 None 空表）→ 抛
  │     DataFetchError("trade calendar does not cover {date}…") → 503。
  │     绝不放行给上游判定（非交易日上游同样 dict-error，会把"无法判定"伪装成 503 上游故障）。
  │   - pool_daily 对空日历选了"当非 volatile 继续"（其 docstring L263-267，写侧安全默认）；
  │     ticks 的 ② 是读侧事实声明，必须显式不可知。
  │   - 缺省 date 解析用 need_date=today（必须覆盖到今天，否则解析出过期日）。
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
- 坏行规则：缺任一必备字段、类型不可转换、或值非物理（`price <= 0` /
  `volume < 0` 占位/畸形值）的行丢弃并 warning；
  全部行被丢弃或结构非法 → `DataFetchError`（**不落盘**）。
  停牌导致的合法空数组照常返回并允许落盘。
  （`price<=0` 守卫是实现相对本文初稿的加强——评审判定代码对，spec 回改；
  `volume<0` 同防御姿态 2026-10-12 rev4 落地。）

### 4.2 响应模型（`api/schemas.py` 新增 `TickTradesResponse`）

| 字段 | 类型 | 说明 |
|---|---|---|
| `stock_code` | str | 裸 6 位（canonical，不带后缀） |
| `name` | str\|null | 股票名（`persistence.stock_list.get_stock_name`，查不到为 null） |
| `date` | str | 查询归属日 `YYYY-MM-DD` |
| `data_status` | str | `"ok"` / `"non_trading_day"` / `"before_archive"` |
| `data_available_from` | str\|null | 仅 `before_archive` 时 `"2026-08-13"`，否则 null |
| `finalized` | bool\|null | `ok` 时：`date < today` 为 true，当天 leg false；两个闸门态为 null（不适用——没有任何数据可谈定稿） |
| `volume_unit` | str | 恒 `"share"` |
| `ticks` | list[dict] | §4.1 行；非 `ok` 状态恒 `[]` |
| `source` | str\|null | `"ZhituFetcher"`（任何走了 manager 的 leg，**含停牌空日**）/ `"persistence"`（历史 DB 命中）/ `null`（两个闸门状态，无 serving fetcher，归 CLAUDE.md Source Tracking 第三类"缺失"）。大小写按 `/stocks/*` 家族 CamelCase `fetcher.name` 惯例（`docs/source-tracking.md` 2026-10-08 注，`test_routes.py` 钉住）。注意：manager 对"fetcher 返回空列表且无错误"走 `([], "")` 成功路径（manager.py L436-441，`return_source` 给出的是空串）——**persistence 消费 tuple source，非空用之（今日/正常日即 `"ZhituFetcher"`），空串时回退常量 `"ZhituFetcher"`**（停牌空日） |

**三态语义不可混**（board-overlap 事故原则："unknown 永远不能伪装成事实"）：

- `ok + ticks=[]`：停牌整日无成交——**真事实**；
- `non_trading_day`：该日未开盘——真事实，空是正确答案；
- `before_archive`：上游没存过——**无法得知**，绝非"零成交"。

### 4.3 路由参数

- `date`（可选，`YYYY-MM-DD` 或 `YYYYMMDD`——实现复用 `_fin_query_date`
  先例接受紧凑形态并回发 ISO，响应 `date` 恒 `YYYY-MM-DD`）：缺省解析为
  `get_latest_trade_date_on_or_before(today)`（交易日→今天本身，周末/节假日→最近交易日）。
- 未来日期、格式错误 → 400 `{"error":"bad_request", ...}`（走 map_errors 的
  handler-内 ValueError 统一出口；`invalid_request` 只属于
  `_reject_invalid_stock_code`/`_require_csi_stock_code` 手抛的 HTTPException 支路。
  测试是契约，`test_routes_ticks.py::Test400And503` 钉死两侧措辞，spec 初稿此处写反已改）。

## 5. 持久化（`data_provider/persistence/tick_daily.py`）

```sql
CREATE TABLE IF NOT EXISTS tick_daily (
    stock_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,      -- YYYY-MM-DD
    payload    BLOB  NOT NULL,     -- zlib.compress(json.dumps(归一化 ticks).encode("utf-8"))
    row_count  INTEGER NOT NULL,   -- 与 payload 同写；空日=0，用于完整性自检与调试
    updated_at TEXT NOT NULL,        -- 显式写 datetime.now() 本地串（同 pool_daily 惯例，非 UTC DEFAULT）
    PRIMARY KEY (stock_code, trade_date)
);
```

- `init_schema()` 幂等，沿用 `pool_daily.py` 的 `_schema_initialized_paths` 按路径
  去重模式。注册是**两处**（P1-4，`persistence/__init__.py` 实测 L97-102 / L135
  各是硬编码元组）：`init_schema()` 调用清单 **和** `reset_all()` 的
  `_schema_initialized_paths.clear()` 元组。只加前者漏后者的后果：`reset_all()`
  的 sqlite_master 扫描照样 DROP tick_daily，而 guard 未清使重建早退 → 表永久失踪
  → 之后每次读写 `no such table` 500。§10 配 reset_all 回归测试钉死。
- **写入时机**：仅 §3 的 ④（历史交易日、fetch 成功）。当天永不写；
  `before_archive`/`non_trading_day` 永不写（它们根本没有 fetch 调用）。
  合法空日写 `row_count=0` + 空数组 blob，下次命中直返，不再打上游。
- **读取**：有行即返回（含 `row_count=0`）；区分"有行=查过"与"无行=未查"。
  **损坏即 miss**（P2-5 解压/计数 + 评审 P2-3 键形制，自愈）：反序列化失败、
  `row_count` 与实际条数不一致、或行内键不含 `{time,price,volume,side}`（未来
  fetcher 形制漂移）三者任一 → logger warning + 按未命中重取并覆盖，
  绝不让一坨 blob 把 (code,date) 永久毒成路由层 `TickTrade(**t)` 的 500。
- 压缩统一叫 **zlib**（不是 gzip 容器格式，P2-4）：整天约 4400 行 JSON ≈ 300KB
  → zlib 后 40-60KB。编解码内联于 `_read` / `_write`（各仅一处调用点，
  初稿说要抽 `_encode_payload`/`_decode_payload` 两 helper 属过度设计，评审判定
  内联可接受，spec 回改）。
- `updated_at` 显式写本地时间字符串（`datetime.now()`，同 pool_daily L129 的写法），
  不用 `DEFAULT CURRENT_TIMESTAMP`（那是 UTC，P2-7）。纯调试字段，但沿用先例口径。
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
  maxsize=64 的口径（P2-2 修正）：TTLCache 存的是 **Python 对象**（~4400 个 4 键 dict，
  每槽实占 ~1MB，不是序列化后的 350KB），64 槽最坏 ~60-90MB。接受该上限，因为真正
  会高频重复的只有当天 leg（600s TTL 下同一 hot code 一个槽），历史 leg 的正确缓存
  是 SQLite；若观测到内存压力降 maxsize 即可，契约不变。
- cache key（P2-3）：新增 `make_ticks_cache_key(code, date)`，照 `cache.py` 既有
  key-builder 先例——code 经 `normalize_stock_code`（`SH600519` 与 `600519` 共享槽）、
  date 做 dash 归一（`_fin_key_date` 先例）；key-builder 先于 handler 执行，**不得抛异常**
  （非法输入留给 handler 的 400，不能死在 key 构造里）。
- **缺省 date 的跨午夜命中**（评审 P2-1，接受）：请求不带 `date` 时 key 是
  `ticks:{code}:`（date 段空），命中槽内缓存——该槽存的是**上次解析出的那天**的结果，
  600s TTL 内跨午夜返回前一天属 stale 但 `date`/`ticks` 字段自洽诚实（标注的就是那天，
  不是伪造今天）。要精确需把缺省解析挪进 key_builder（多一次日历读 + 复杂度），不值。
  客户端要确定今天应显式传 `date`（与全部 batch 端点的缺省语义一致）。`finalized`
  在跨午夜命中下只会保守（把已定稿标成未定稿），方向安全。
- 受 `ENABLE_API_CACHE` 总开关控制（`cache_endpoint` 装饰器现有行为）。

## 7. Capability 与 manager

- `DataCapability.STOCK_TICK = auto()  # 个股逐笔成交（某天全日，zhitu 单源）`
- `CAPABILITY_TO_METHOD[STOCK_TICK] = "get_tick_trades"`（`test_capability_method_map.py` 强制）。
- `ZhituFetcher.supported_data_types` 追加 `STOCK_TICK`；其余 12 个 fetcher 不动。
- `DataFetcherManager.get_tick_trades(stock_code, trade_date)` 走
  `_with_failover(market='csi', capability=STOCK_TICK)`，**不开**
  `empty_is_failure`（停牌空日是真事实，dragon-tiger 式短路不适用于此——
  单 provider 下开了它等于把合法空日变 503）。已知行为：空列表命中 manager
  L436-441 的成功路径 `([], "")`，不抛错、tuple source 为空串——所以
  persistence **消费 tuple source，空串时回退常量 `"ZhituFetcher"`**（§4.2/D9）。
- 单 provider 时 failover 链长度为 1，符合先例（NORTH_FLOW）。

## 8. 路由与 explorer

- 文件 `api/routes/stocks.py`，路径 `/stocks/{code}/ticks`。
- 装饰器栈（硬性规定顺序）：
  `@router.get → @endpoint_meta(summary=..., markets=["csi"], capabilities=["STOCK_TICK"]) → @map_errors → @cache_endpoint(...) → def get_tick_trades(...)`
  （同步 handler；`@endpoint_meta` 必须原样返回 func，否则 manifest 静默丢路由）。
- **`capabilities` 传字符串 `"STOCK_TICK"`，不是枚举成员**（P0-1）：
  `EndpointMeta.capabilities` 注解是 `list[str]`（endpoint_meta.py L54），
  `manifest.py::_resolve_fetchers` 用 `DataCapability[cap_name]` 解析且只捕 KeyError
  （L286-291）——传枚举成员时 `_member_map__[member]` 恰好抛 KeyError 被吞、静默
  `continue`，该端点 fetchers 数组为空且无任何报错，正是 CLAUDE.md 警告的
  silent manifest loss 同类事故。全仓先例（stocks.py 各路由）均为字符串。
- `@endpoint_meta` 提供后，explorer 列表、`/control/fetcher-test`
  Stage 2 drill-down（zhitu 行）自动出现，无需 explorer 侧改动
  （前提：capabilities 按上条传字符串；`CAPABILITY_TO_METHOD` 默认方法名
  `get_tick_trades` 正确，**不需要** `fetcher_method` 覆盖，CLAUDE.md 覆盖表不加行）。
- 错误→状态码：路由校验 ValueError → 400；`DataFetchError` → 503；
  其余 → 500 `{"error":"internal_error"}`（均依赖 map_errors，不手写 try/except）。

## 9. 错误处理矩阵

| 场景 | fetcher | persistence | 路由 |
|---|---|---|---|
| 上游 200 + list（含空） | 归一化返回 | 历史 leg 落盘 | 200 `ok`，`ticks=[]` 也照写 |
| 上游 200 + `{"error":…}` | `DataFetchError` | 不写 | 503 |
| 上游非 list 结构 / 全部坏行 | `DataFetchError` | 不写 | 503 |
| 网络错误 / 超时 | `DataFetchError`（`utils/http.py::json_get` **无重试**——实测 grep 全文件零 tenacity；CLAUDE.md"tenacity wraps json_get"那句本身过时，勿照抄进实现或测试） | 不写 | 503 |
| date < 2026-08-13（不含当日） | （不被调用） | `before_archive` | 200 + `ticks=[]` |
| date == 2026-08-13 且上游当天恰好无归档 | （被调用） | dict-error → 503 | 503（忠实报告上游无数据，不降级成 before_archive） |
| 非交易日（有日历数据判定） | （不被调用） | `non_trading_day` | 200 + `ticks=[]` |
| **日历不覆盖查询日**（空表或陈旧非空）且暖化失败 | （不被调用） | `DataFetchError("trade calendar does not cover…")` | 503——绝不伪报 `non_trading_day`（§3 覆盖判定；含评审 P1 陈旧态） |
| 日历陈旧但**可暖化成功** | （暖化后按需调用） | 覆盖到则正常判定，不覆盖同上 | 暖化一次后复查（routes/calendar.py 陈旧先例） |
| date 未来 / 格式错 | （不被调用） | （不被调用） | 400 |
| HK/US 代码（HK00700/AAPL） | （不被调用） | （不被调用） | 400 not-A-share 文案（market_tag 闸门，§3a） |
| 指数代码（000300 等） | — | （不被调用） | 400 fallback 文案 "This endpoint does not serve index codes."（**非**重定向文案，§3b；无 /indices/…/ticks 可指） |
| 不在 stock_list 的代码 | （不被调用） | （不被调用） | 400 not-found 文案（`_reject_invalid_stock_code`） |
| 在列表但 zhitu 无数据（退市等） | `DataFetchError`（上游 dict-error） | 不写 | 503 |
| 前缀表外六位码（B 股 900xxx 等，`code_to_exchange`→None） | 走 `/hs/` → 上游 dict-error → `DataFetchError` | 不写 | 503（P2-6：行为可接受，结局明示） |

代码合法性由路由层两层守卫判定（400）；"在列表但上游逐笔覆盖缺失"无法预判，
落 503——与其余按代码查询端点的现行分层一致（路由管可判定的，fetcher 故障归 503）。
GBK 文案的"容错"仅指不崩（P2-8）：`_fetch_json` 只分类 `{"detail"…}`，`{"error"…}`
会原样透传、解码炸时返回 None——方法层"非 list → `DataFetchError`"一条规则同时
覆盖透传、None 与乱码三种情形，日志文案乱码可接受，不试图还原中文。

## 10. 测试计划

Fixture 一律**镜像 §2 实测 payload**（字段名、顺序、GBK 错误 envelope），
记忆规则 fixture-must-match-real-upstream：

- `tests/test_zhitu_tick_fetcher.py`
  - URL 四象限选择（HS/BJ × 当天/历史），断言最终请求 path；
  - 升序排序与文档倒序声称无关——构造乱序输入验证显式排序；
  - `ts→side` 映射、未知 ts 坏行丢弃、缺字段行丢弃、全坏→`DataFetchError`；
  - dict-error envelope → `DataFetchError`——显式断言走的是"非 list→失败"规则本身
    （`_fetch_json` 只分类 `detail` 键、`{"error"}` 会原样透传；GBK 乱码文案进日志
    可接受，"容错"仅指不崩，不承诺还原中文）；
  - `live_network` 标记的真实探针一条（600000 昨日）。
- `tests/test_tick_daily_persistence.py`（temp DB，monkeypatch manager）
  - ①② 两个闸门**断言 manager 未被调用**（before_archive / 非交易日）；
  - **日历冷态**：空表时 ② 触发一次 `get_trade_calendar` 暖化；暖化后仍空 →
    `DataFetchError`，绝不返回 `non_trading_day`（§3）；
  - 当天 leg：断言无读无写；
  - 历史 miss→fetch→写→再读命中 `source="persistence"` 且 manager 不再被调；
  - 空日 `row_count=0` 落盘并命中（不再打上游）；
  - zlib roundtrip 与 `row_count` 一致性；**损坏 payload**（手改坏 BLOB / 计数不符）
    → 按 miss 自愈重取覆盖，不 500；
  - **reset_all 回归**：`persistence.reset_all()` 后 tick_daily 存在且可读写
    （钉死 §5 的双处注册，防 P1-4 的永久失踪）。
- `tests/test_routes_ticks.py`
  - 三态响应矩阵（ok/non_trading_day/before_archive 各自 status/ticks(=[])/
    data_available_from/finalized/source——**闸门态 source 为 null**）；
  - 缺省 date 解析（周末→最近交易日）；400 五例（未来日 / 坏格式 / 指数码
    **fallback 文案** / 不在 stock_list 的 not-found 文案 / HK·US 码 not-A-share 文案）；
  - 契约字段全在（`name` 可为 null）；停牌空日 `ok + [] + source="ZhituFetcher"`。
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
| D8 | 日历覆盖判定：latest 未覆盖查询日（空表或陈旧）先暖化一次，仍不覆盖 → 503，不放行上游判定 | pool_daily 的空日历默认（当非 volatile 继续）是**写侧**安全选择；ticks 的 `non_trading_day` 是**读侧事实声明**，放行会让真周末变 503 上游故障、日历故障与上游故障不可区分——503 带 "trade calendar does not cover" 是唯一诚实出口（评审 P1-5 建议"暖化或显式 unavailable"，取后者并前置一次暖化）。**rev4 扩展**：代码评审 P1 指出"非空但陈旧"（跨年长跑进程 END_YEAR 过界 / 旧备份恢复）同样会把覆盖外交易日伪报成 non_trading_day——判定基准从"表非空"改为"latest >= 查询日"，比 routes/calendar.py 的"latest >= today"陈旧先例更精确（历史日查询不应因今天超出日历而误暖化/误 503） |
| D9 | `source` 三态：fetch leg 署 `"ZhituFetcher"`（tuple 值优先、空日回退同名常量）、DB 命中 `"persistence"`、闸门态 `null` | manager 空链返回 `([], "")`（L436-441），tuple 空串需回退；大小写遵循 `/stocks/*` 家族 CamelCase 惯例（source-tracking.md 2026-10-08 注——实现期核对后修正了本 spec 初稿的小写 `"zhitu"`）；闸门态无任何 serving fetcher，归第三类"缺失"，比伪造署名诚实（评审 P1-1） |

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
- `docs/source-tracking.md`：`/stocks/{code}/ticks` 行（`ZhituFetcher` /
  `persistence` / 闸门态 `null`——归"无单一 serving fetcher"第三类，同 `/agent/*` 约定）；
- `.env.example`：`CACHE_TTL_STOCK_TICKS`；
- `CLAUDE.md`：fetcher overview 表 Zhitu 行 capabilities 追加 `STOCK_TICK`、
  API→Capability 路由表加行、Standardized Data Schema 加三态语义要点。
