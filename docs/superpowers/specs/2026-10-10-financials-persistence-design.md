# 财务三端点的本地持久化与增量刷新设计

> 日期：2026-10-10
> 状态：已与用户对齐（方案 = per-stock 懒刷新 + 本地持久化；估值块与盈利块拆开，各按自己的节奏刷）
> 前置 spec：`2026-10-08-stock-financial-data-design.md`（三个端点的上游契约与字段口径，本文不重复）
> **该前置 spec §2.2 的 "zhitu 估值块 11 字段 → null" 已过时**：`d3032f9`（2026-10-08）已实现 zhitu 从 `/hs/real/ssjy/` + 自家单季序列推导估值（11 中 9，`pe_lyr`/`pcf` 仍 null）。本文以代码为准。

## 1. 问题与目标

`/stocks/{code}/financials`、`/financials/history`、`/business-composition` 三个端点当前只有 in-memory `TTLCache`（`CACHE_TTL_STOCK_FINANCIAL` 默认 **86400 秒**），进程重启即丢。而财务数据是季度级更新的，本地持久化后绝大部分请求可以零上游调用。

难点：**每只股票的报告期披露日期不固定**（先后发布），所以"固定 TTL"要么刷得太勤（浪费），要么让部分股票长期陈旧。

目标：**最大化减少 upstream 调用，同时不出现任一股票长期未更新**。

### 1.1 一个必须先拆开的前提

`/stocks/{code}/financials` 的响应**混合了两种刷新节奏**：

| 字段块 | 例子 | 真实节奏 | 基准字段 |
|---|---|---|---|
| 盈利块 | `eps` / `roe_pct` / 营收 / 净利 / 同比环比 | **季度**（只在披露日变） | `report_date` |
| 估值块 | `pe_ttm` / `pb` / `ps` / `market_cap_yi` / `turnover_ratio_pct` | **每交易日**（随股价漂移） | `trade_date` |

把整份快照按"季度"持久化会让 `pe_ttm` / `pb` / 市值**静默错误**（格式合法、数值合理、基准日是旧的）。因此本文按块分别设计。

`/financials/history` 与 `/business-composition` 只有季度块，不存在这个分裂。

### 1.2 v1 不做（YAGNI）

- **全市场批量刷新**（`finance_latest` / `finance_range` 不带 `codes=` 一次返回全市场）：它是 zzshare 独有能力，而本 server 的财务查询量是 per-stock 低频；3 次调用拉 ~5400 行的 payload 换当天 3 只股票的需求是净亏。**留作后续增量**（可选 `tools/` CLI 或 opt-in env），不进本次范围。
- PE 历史分位、估值本地推算（`spec §2.2` 的"宁可 null 不可近似"仍然有效）。
- `/agent/*` 的财务块集成。

## 2. 核心机制：一条推导出来的刷新门

### 2.1 季度起点门（`next_quarter_end`）

A 股报告期是监管固定的 4 个点（3/31 · 6/30 · 9/30 · 12/31），且**新一期的报告期必然晚于上一期**——某个报告期存在之后，下一个报告期在该季度结束前**不可能存在**。

```python
_QUARTER_ENDS = ((3, 31), (6, 30), (9, 30), (12, 31))

def next_quarter_end(d: date) -> date:
    """严格大于 d 的最小季末。"""
    for m, day in _QUARTER_ENDS:
        if (m, day) > (d.month, d.day):
            return date(d.year, m, day)
    return date(d.year + 1, 3, 31)
```

刷新门：

```
门开 ⟺ today >= next_quarter_end(已持久化的 report_date) + 1 天
```

| 已持久化 `report_date` | 下一期 | 门开起点 |
|---|---|---|
| 2026-03-31 | 6/30 | **2026-07-01** |
| 2026-06-30 | 9/30 | **2026-10-01** |
| 2026-09-30 | 12/31 | **2027-01-01** |
| 2026-12-31 | 3/31 | **2027-04-01** |

**这是报告期定义的直接推论，不是启发式**——所以它不可能导致漏刷新。它天然接住"年报 + 一季报挤在 4 月"的双披露季（两者截止日都是 4/30）：年报（12/31）入库后门自动落到 4/1，正好接住一季报。

**只做起点门，不做监管窗口终点门。** 理由：终点门（"4/30 截止"这类硬编码）一旦设错，失败模式是**该刷的不刷**（静默陈旧）；起点门失败模式只能是"多查几次"。用安全性换掉一个硬编码维护面。代价：一只**已经落后于最新报告期**的股票（罕见）会从起点起每日检查一次直到补上。

### 2.2 分块规则

| 块 | 持久化粒度 | 刷新触发 | 节流 |
|---|---|---|---|
| 快照盈利块 | `(code)` 最新一期 | 季度起点门（ref = 已存 `report_date`） | 每股票每块每交易日 ≤1 次 |
| 历史序列 | `(code, report_date)` | 季度起点门 **或** 本地 `min/max` 未覆盖请求窗口 | 同上 |
| 估值块 | `(code)` 最新交易日 | `已存 trade_date < get_latest_trade_date_on_or_before(today)` | 同上 |
| 主营构成 | `(code, report_date, category, item)` | 季度起点门 **或** 请求的 `report_date` 不在本地可用期集合 | 同上 |
| 权威空 | 无数据行 | 无季度门（无从推导），**仅日节流** | 同上 |

- 估值块的规则**等价于今天的 24h TTL 但按交易日算**——`valuation/latest` 上游本就是日频端点，一天最多变一次，per-stock 下 1 次/交易日已是下界。
- **权威空**（BJ 代码 zzshare 五表零覆盖 + zhitu fin/* 404；新股无报告期）没有 `report_date` 可锚定，因此不设季度门，只受日节流。代价：被请求的 BJ 股票每天最多 1 次调用——与今天的行为持平，不回归。

### 2.3 日节流与并发

**规则：`checked_date == today` 即跳过，无论上次成功还是失败。** 成功与失败写同一条状态，一天一次。

- 同一 code 的并发请求会各自判定"门开"→ 重复上游调用（agent 扇出场景真实存在）。用 **per-(code, block) 的进程内 `threading.Lock`** 把"判定 + 拉取 + 写入"整体串行化（`_refresh.py:19` 的 `DailyRefreshTracker` 同款做法）。跨进程不管（本地单进程 server）。
- Lock + "失败也写 `checked_date`" 合起来即消灭重复拉取：N 个并发请求 = 1 次刷新 + N-1 个等到锁后发现今天已刷。**不需要额外的失败冷却旋钮**——不同 code 各自刷新是正常负载，不是 stampede。
- **接受的代价**：一次瞬时上游抖动意味着该股票当天余下时间继续陈旧。对季度数据无关紧要；估值则有一天的 `trade_date` 在带内可见（§5.1）。换来的是少一个配置项、少一条规则。

**为什么不复用 `_refresh.py::DailyRefreshTracker`**：它是**进程内**状态，重启即丢——而本次改动的全部目的就是跨重启存活。状态必须落库。



## 3. 表结构

新增 `stock_data/data_provider/persistence/financials.py`（扁平模块，沿用 `stock_list.py` / `pool_daily.py` 惯例）。

```sql
-- 快照的盈利块（快照端点各自的口径：锚定 indicator/latest 的 statDate）
CREATE TABLE financial_snapshot (
  code TEXT PRIMARY KEY,
  report_date TEXT, pub_date TEXT,
  eps REAL, roe_pct REAL, gross_margin_pct REAL, net_margin_pct REAL,
  total_revenue_yi REAL, net_profit_attr_yi REAL, deduct_net_profit_attr_yi REAL,
  revenue_yoy_pct REAL, net_profit_yoy_pct REAL, revenue_qoq_pct REAL, net_profit_qoq_pct REAL,
  source TEXT, updated_at DATETIME
);

-- 历史序列（历史端点口径：income 为 join spine）
CREATE TABLE financial_quarterly (
  code TEXT NOT NULL, report_date TEXT NOT NULL, pub_date TEXT,
  total_revenue_yi REAL, net_profit_yi REAL, net_profit_attr_yi REAL,
  operating_profit_yi REAL, deduct_net_profit_attr_yi REAL,
  eps REAL, roe_pct REAL, gross_margin_pct REAL, net_margin_pct REAL,
  revenue_yoy_pct REAL, net_profit_yoy_pct REAL, revenue_qoq_pct REAL, net_profit_qoq_pct REAL,
  source TEXT, updated_at DATETIME,
  PRIMARY KEY (code, report_date)
);

-- 估值块（日频，与盈利块分离 => 刷新节奏不同，互不重写整行）
CREATE TABLE financial_valuation (
  code TEXT PRIMARY KEY, trade_date TEXT,
  pe_ttm REAL, pe_lyr REAL, pb REAL, ps REAL, pcf REAL,
  market_cap_yi REAL, float_market_cap_yi REAL,
  total_share_wan_shares REAL, float_share_wan_shares REAL, turnover_ratio_pct REAL,
  source TEXT, updated_at DATETIME
);

CREATE TABLE financial_composition (
  code TEXT NOT NULL, report_date TEXT NOT NULL, category TEXT NOT NULL, item TEXT NOT NULL,
  rank INTEGER, revenue_yi REAL, revenue_share_pct REAL,
  cost_yi REAL, cost_share_pct REAL, profit_yi REAL, profit_share_pct REAL, gross_margin_pct REAL,
  source TEXT, updated_at DATETIME,
  PRIMARY KEY (code, report_date, category, item)
);

-- 刷新状态：日节流 + 覆盖判定（不含数据；来源记在数据表的 source 列，此处不重复）
CREATE TABLE financial_refresh_state (
  code TEXT NOT NULL, block TEXT NOT NULL,   -- 'snapshot'|'series'|'valuation'|'composition'
  checked_date TEXT,        -- YYYY-MM-DD；最近一次尝试（成功 / 权威空 / 失败都写）
  last_error TEXT,          -- 最近一次失败信息；成功时清空（诊断用）
  updated_at DATETIME,
  PRIMARY KEY (code, block)
);
```

### 3.1 为什么盈利块要两张表

`financial_snapshot` 与 `financial_quarterly` **不能合并**：它们的上游调用不同、口径不同。快照锚定 `indicator/latest` 的 `statDate`（指标期），历史以 `income` 为 join spine。两者**可以合法地不同**——前置 spec §3.1 的"跨表 statDate 错配守卫"正是为此存在（指标有 Q3 而营收没有时，快照报 Q3 + 营收 null，而历史最新只到 Q2）。合并会把这个真实差异抹掉。

### 3.2 为什么估值块单独一张表

日频刷新。与季度数据同表会让整行每天被重写，并把"季度数据的 `updated_at`"污染成日频。

### 3.3 增长

`financial_snapshot` / `financial_valuation` / `financial_refresh_state` 的 PK 含 `code` → 每股票固定行数，原地替换；`financial_quarterly` 每股票每季度 +1 行且仅限被请求过的股票；`financial_composition` 受上游 F10 滑窗约束（600519 = 200 行）。**无无界增长，不需要保留策略。**

## 4. 刷新路径与分层

### 4.1 持久化放在 manager 层（仿 `get_zt_pool`）

`manager.py:916` 的 `get_zt_pool` 是现成先例：manager 方法**本身持久化感知**（内部委托 `persistence.pool_daily.get_pool`），路由一行不改；同时 `get_zt_pool_raw`（`manager.py:885`）是纯上游访问器（"no caching, no fallback ... the persistence layer is responsible for all read/write/fallback policy"）。

财务三方法照搬：

```python
# 公开（路由调用）：persist-aware
manager.get_financial_snapshot(code)                            -> tuple[dict|None, str]
manager.get_financial_history(code, start_date, end_date)       -> tuple[list[dict], str]
manager.get_main_business_composition(code, category, report_date) -> tuple[dict, str]

# 纯上游访问器（persistence 层调用；无缓存、无持久化策略）
manager.get_financial_snapshot_raw(code)
manager.get_financial_history_raw(code, start_date, end_date)
manager.get_main_business_composition_raw(code, category, report_date)
manager.get_financial_valuation(code)     # 新增，见 §4.3；无 persist-aware 兄弟，故不带 _raw 后缀
```

**选 manager 层而非路由层的理由**：

1. **未来的调用点会长**。若以后 `/agent/stocks/batch-profile` 要加财务块，走 manager 自动获得持久化；走路由层则每个新调用点都得**记得**走 persistence——CLAUDE.md 里 boards 那条 "Don't call `manager.get_board_stocks(...)` directly" 反模式条目存在本身，就说明路由层方案要靠**纪律**维持。
2. **改动半径最小**：已核实 `manager.get_financial_*` 的**唯一调用者**是 `routes/stocks.py` 的 3 个 handler，返回形状 `(data, source)` 不变 → 路由零改动，`source="persistence"` 自动流过。
3. **先例对称**：`get_zt_pool` 把持久化放进 manager，是因为它和财务一样是**单一可失败链、无 `?source=` 源路由**。boards 走路由层是因为它有源路由语义（`_with_source`、per-source 缓存键）——财务没有这个原因，故 CLAUDE.md 的 "Persistence-Only Routing (board endpoints)" 一节不适用。

依赖方向：route → manager(persist-aware) → `persistence.financials` → manager(_raw) → fetchers。`manager.py` 里对 `persistence.financials` 的 import 必须是**方法内惰性 import**（`get_zt_pool` 同款），避免循环导入。

### 4.2 请求路径

```
1. 读 SQLite（该 code 的相关块）
2. 逐块判定（§2.2 的门 + §2.3 的日节流）
3. 门开的块 → 调对应的 _raw / valuation 访问器 → upsert
4. 门未开的块 → 直接用 SQLite 的值
5. 合并返回；source：本次刷新过 = fetcher.name，纯本地 = "persistence"
```

| 块 | 刷新调用 | 调用数 | 频率 |
|---|---|---|---|
| 快照盈利块 | `get_financial_snapshot_raw` | 3（含估值，顺带写入） | ~4 次/年 |
| 历史序列 | `get_financial_history_raw(code, s, e)` | 2 | ~4 次/年 + 覆盖刷新 |
| 估值块 | `get_financial_valuation` | **1** | 1 次/交易日 |
| 主营构成 | `get_main_business_composition_raw` | 1 | ~4 次/年 |

快照盈利块刷新的同时把顺带拿到的估值块写入 `financial_valuation`（3 次调用里已包含，不浪费）。

### 4.3 估值块的独立刷新通道

估值数据当前只存在于 `get_financial_snapshot`（3 次调用的路径）里。估值是日频的，若走它则每股票每交易日白拉 2 次（~500 次/年/股票），**把季度门省下的调用全部吃回去**。因此需要一条 1 次调用的通道。

**做法：复用现有 `STOCK_FINANCIAL` capability，新增 manager 内部访问器**（`_with_failover` 直连，不经 `_route_cap`，仿 `get_zt_pool_raw`）：

```python
def get_financial_valuation(self, code: str) -> tuple[dict | None, str]:
    """纯上游估值块访问器（无缓存；持久化策略在 persistence.financials）。

    复用 STOCK_FINANCIAL capability —— 估值没有对外端点，不引入声明层成员。
    """
    return self._with_failover(
        DataCapability.STOCK_FINANCIAL, "csi", f"valuation {code}",
        lambda f: f.get_financial_valuation(code),
        return_source=True, empty_ok=True,
    )
```

**为什么不加新 capability**（`DataCapability` 是 `Flag` 枚举，成员即 capability）：capability 是**声明层**产物——它决定 explorer manifest 怎么列、`CAPABILITY_TO_METHOD` 怎么反射、对外语义上"存在这么一类能力"。估值块**没有对外端点**，为纯后端的取数切片加一个声明层成员是把实现细节泄漏到声明层。三条被否决的路径：

| 否决方案 | 否决理由 |
|---|---|
| 新 capability 成员 | 声明层污染（上） |
| 给 `get_financial_snapshot` 加 `blocks=` 参数 | 必须改 `_route_cap` 让它转发 `**kwargs`——那是 ~30 个方法共用的管道 |
| `hasattr` 过滤 candidates | 把"谁有能力"藏进隐式约定 |

fetcher 侧：

| Fetcher | `get_financial_valuation` 实现 | 覆盖 |
|---|---|---|
| `ZzshareFetcher` | 1 次 `valuation/latest` | **全 11 字段** |
| `ZhituFetcher` | `/hs/real/ssjy/` + 自家单季序列推导（复用已有 `_apply_realtime_valuation`） | 9/11；`pe_lyr` / `pcf` null |

**唯一隐式契约**：所有声明 `STOCK_FINANCIAL` 的 fetcher 必须实现 `get_financial_valuation`（否则 `_with_failover` 会吞掉 `AttributeError` → 静默降级）。用测试钉住，等价于 `test_capability_method_map.py` 对 capability 的作用：

```python
def test_every_stock_financial_fetcher_implements_valuation():
    for f in _fetchers_declaring(DataCapability.STOCK_FINANCIAL):
        assert hasattr(f, "get_financial_valuation")
```

空值协议：无任何估值字段可填时返回 **`None`**（不是 `{}`——`_is_meaningful({})` 为 True 会短路整条链），`empty_ok=True` 令全链空时走 coherent-empty `(None, "")`，由持久化层回退到陈旧行。

### 4.4 覆盖刷新（历史 / 主营构成）

季度门管的是"有没有新报告期"；此外还有**覆盖**问题：

- **历史**：`?start_date=2020-01-01` 请求的窗口比本地已有的更宽。规则：本地 `min/max(report_date)` 未覆盖请求窗口，或（缺省 12 期时）本地行数 < 12 → 触发一次覆盖刷新。
- **主营构成**：EastMoney F10 一次返回整个滑窗，所以刷一次即覆盖全部可服务期。`available_report_dates` 由 `SELECT DISTINCT report_date FROM financial_composition WHERE code=?` **推导**（不额外落列，也不泄漏进公开 schema）。⚠️ 可用期集合的查询**不带 category 过滤**——`category=industry` 对中期报告期合法为空，但其他分类有行。

覆盖刷新与门刷新共用同一份节流状态。

### 4.5 删除 in-memory 缓存层

删除 `api/cache.py` 的三个 `_financial_*_cache` 槽 + `get_*_cache()` + `make_*_cache_key()`，删除三个路由上的 `@cache_endpoint` 装饰器层，删除 `CACHE_TTL_STOCK_FINANCIAL`（`.env.example` 同步）。

理由：TTL 短（如 30s）时两层数据实质等价 → 这层什么都没买到；TTL 长（现状 86400s）时它与交易日门**分歧**——估值按交易日变、TTL 按墙钟烧，周五 15:00 拉的数据在周六 15:00 后每次请求都白白重拉（数据根本没变）。现状 24h 正好两头不讨好。SQLite 单行读取亚毫秒级，且持久化层就在下面。

## 5. 公开契约

### 5.1 `source` 三态

| 情形 | `source` |
|---|---|
| 本次请求触发了刷新 | `fetcher.name`（如 `"ZzshareFetcher"` / `"EastMoneyFetcher"`） |
| 纯本地命中（门未开） | `"persistence"` |
| 全链权威空（BJ 等） | `""`（不变） |

**这是面向 agent 的可见变化**（此前恒为 fetcher 名）。同时它**就是新鲜度信号**：`"persistence"` = 值来自本地、未在本次请求中刷新。配合 in-band 的 `report_date` / `trade_date` / `pub_date`，agent 可以自行判断年龄。与 boards 的 `data_source="persistence"` 先例一致。

### 5.2 陈旧语义

上游刷新失败（5xx / 超时）但本地有数据 → **200 + 陈旧数据 + `source="persistence"`**。不返回 503、不加显式陈旧标志字段。

理由：可用性优先（上游小抖动不应放大成大面积 503），且新鲜度已由 §5.1 的 `source` + in-band 日期表达。冷库 + 上游失败仍然是 503（现状不变）。

### 5.3 已知接受的代价：降级源被锁定一个季度

盈利块没有日频门——一旦刷新成功，下次刷新只能等到下个季度门开。因此如果 **zzshare 恰好在季度门开的那一刻故障**，该刷新的结果落为 zhitu 版本，并在**整个季度内不再重试**（估值块不受影响：它有独立的日频门，次日就会重新走 zzshare）。

**丢失的范围有限**：zhitu 管线只缺 `roe_pct` 一个字段（前置 spec §2.2），其余字段与主源同口径。即最坏情况 = 该股票一个季度内 `roe_pct` 为 null。

**为什么不修**：修法需要"存储的 source ≠ 当前可用链的首选源 → 重新尝试"这一条额外规则，而它要求持久化层去查 manager 的候选链优先级（新增 API 面）。用一个季度内单个字段的 null 换掉一条跨层规则，v1 倾向后者。

**注记**：响应里的 `source` 恒为 `"persistence"`（§5.1），agent 因此无法从响应分辨这条 null 是"上游本就无此字段"还是"备源锁定"。若实际使用中 `roe_pct` 的缺失造成困扰，可考虑把数据表里的 `source` 列上浮到响应（契约变更），或加上述重试规则。

### 5.4 未变的契约

三个端点的入参校验（`_require_csi_stock_code`、`_fin_query_date`、`category` 枚举、`report_date` 不在滑窗 → 400）、响应 schema、单位、可空语义**全部不变**。`business-composition` 的 400 判定从 fetcher 返回的 `requested_report_date_available` 改为"请求期 ∉ 本地可用期集合 ∩ 刷新后仍未出现"。

## 6. 降级矩阵

| 情形 | 行为 |
|---|---|
| 冷库 + 上游正常 | 拉取 → upsert → 200，`source=fetcher.name` |
| 暖库 + 门未开 | 本地 → 200，`source="persistence"`，**零上游调用** |
| 暖库 + 门开 + 上游失败 | 陈旧数据 → 200，`source="persistence"` |
| 冷库 + 上游失败 | 503（不变） |
| 权威空（BJ / 新股） | 200 空契约 + `source=""`；写 `financial_refresh_state`，日节流 |
| `ZZSHARE_ENABLED=false` | 链收缩为 zhitu 单源；估值 9/11（`pe_lyr`/`pcf` null） |
| 交易日历为空 | 估值门无法判定 → 退化为"每交易日一次"的墙钟日节流（保守方向：多刷不漏刷） |
| `STOCK_DB_INIT=true` | 表重建 → 全冷 |

## 7. 配置

**不新增任何环境变量。** 删除 `CACHE_TTL_STOCK_FINANCIAL`（§4.5 的缓存层移除，`.env.example` 同步）。刷新节奏全部由 §2.1 的推导门 + §2.3 的日节流决定，无需旋钮。

## 8. 测试计划

| # | 层 | 内容 |
|---|---|---|
| 1 | `persistence/financials.py` | `next_quarter_end` 边界（4 个门开起点 + 同/跨年 + 非季末日输入）；**门未开 → 断言 `_raw` 未被调用**（零上游，用 mock 计数）；日节流（成功与失败都写 `checked_date`）；并发同一 code 只拉一次；upsert 幂等；权威空写入；陈旧回退；覆盖刷新触发 |
| 2 | fetcher | `get_financial_valuation`：zzshare = 1 次 `valuation/latest`（fixture 取自实测）→ 全 11 字段；zhitu = 行情 + 推导 → 9/11、`pe_lyr`/`pcf` null；无可填字段 → `None`（非 `{}`） |
| 3 | manager | `get_financial_valuation` failover（zzshare→zhitu）；`test_every_stock_financial_fetcher_implements_valuation` 守卫 |
| 4 | route | **重指向持久化层**：`test_stock_financials_routes.py` 现有 mock manager 的断言需改写为 mock `persistence.financials`；断言冷/暖/陈旧三态与 `source` 三值；断言门未开时上游调用数为 0 |
| 5 | 回归 | `test_zzshare_financials.py` / `test_zhitu_financials.py` / `test_eastmoney_main_business.py` / `test_ths_fetcher_financials.py` 的 fetcher 级断言不动；`test_api_cache.py` 随缓存槽删除调整 |

fixtures 一律取自真实上游响应（字段名/类型/单位/笔误/占位串形态与真实上游一致），沿用前置 spec §7 的纪律。

## 9. 文档同步

- `CLAUDE.md`：新增"财务数据持久化与刷新门"一节（§2.1 的门 + §5.1 的 source 三态 + §5.2 的陈旧契约）；Configuration 节删 `CACHE_TTL_STOCK_FINANCIAL`；API→Capability routing 表 3 行加 "persist-aware" 注记。
- `.env.example`：删 `CACHE_TTL_STOCK_FINANCIAL`。
- `api-reference.md`：3 端点补 `source="persistence"` 与陈旧契约。
- `docs/source-tracking.md`：3 行矩阵更新（新增 `"persistence"` 取值）。
- 三个 fetcher 模块 docstring：`get_financial_valuation` 的上游规格。
- 前置 spec `2026-10-08-...` 顶注：标注 §2.2 zhitu 估值块条目已过时（交叉引用本文）。

## 10. 分支与提交

Python 代码走 `feat/financials-persistence` 分支 + PR；纯文档（CLAUDE.md / api-reference.md / source-tracking.md / 前置 spec 顶注）并入同 PR。

## 11. 决策记录（被否决方案及理由）

| 方案 | 否决理由 |
|---|---|
| 全市场批量刷新（`finance_latest` 无 `codes`） | 小查询量下净亏（3 次调用拉 ~5400 行换 3 只股票的需求）；且是 zzshare 独有能力。留作后续可选工具 |
| 整份快照按季度持久化 | 估值块（PE/PB/市值）静默陈旧 |
| 估值块只留 in-memory 缓存 | 与盈利块跨两层合并 → 三态 source 复杂化；且权威空仍需落状态表；TTL 在非交易日白拉上游 |
| 估值块本地推算（quote × 持久化基准） | 丢 `pe_lyr`/`pcf`；且把 fetcher 的推导逻辑复制进持久化层（分层违规） |
| 监管窗口终点门（1/1-4/30、7/1-8/31、10/1-10/31） | 硬编码一旦设错 → 该刷的不刷（静默陈旧）；起点门是数学推论，失败方向安全 |
| 新 capability `STOCK_FINANCIAL_VALUATION` | 声明层污染：估值无对外端点（§4.3） |
| 给 `get_financial_snapshot` 加 `blocks=` 参数 | 要改 ~30 个方法共用的 `_route_cap` 转发 kwargs |
| 持久化放路由层（仿 boards） | 未来每个新调用点都要靠纪律走 persistence；boards 的先例理由是源路由语义，财务不具备（§4.1） |
| 保留 in-memory `TTLCache` | 短 TTL 买不到东西、长 TTL 偏离交易日门（§4.5） |
| 失败后单独的重试冷却（`FIN_RETRY_COOLDOWN`） | Lock 已挡住同一 code 的并发重复拉取，冷却解决的是不存在的问题；换来一个多余的旋钮 + 一列 + 一条规则（§2.3） |
| 复用 `_refresh.py::DailyRefreshTracker` 做节流 | 进程内状态，重启即丢，与本次目标相悖（§2.3） |
