# 财务三端点的本地持久化与增量刷新设计

> 日期：2026-10-10（rev2）
> **状态：已搁置（2026-10-10）。** 设计完成并通过双 subagent 复审，但评估后认为开发必要性与收益不高，**未实施、无任何代码改动**。重启前先读 §11 决策记录（15 条被否决方案及理由），不要重新论证。方案 = per-stock 懒刷新 + 本地持久化；估值块与盈利块拆开，各按自己的节奏刷。
> 前置 spec：`2026-10-08-stock-financial-data-design.md`（三个端点的上游契约与字段口径，本文不重复）
> **rev2**：双 subagent 独立复审（契约事实审计 + 对抗性设计评审）后重写，修正 4 个 P0（THS 估值腿缺失 / 主营构成只存切片 / `trade_date` NULL 关死门 / 未来日期关死门）与一批 P1/P2。
> **前置 spec §2.2 的 "zhitu 估值块 11 字段 → null" 已过时**：`d3032f9`（2026-10-08）已实现 zhitu 从 `/hs/real/ssjy/` + 自家单季序列推导估值（11 中 9，`pe_lyr`/`pcf` 仍 null）。本文以代码为准。

## 1. 问题与目标

三个财务端点当前只有 in-memory `TTLCache`（`CACHE_TTL_STOCK_FINANCIAL` 默认 **86400 秒**），进程重启即丢。财务数据是季度级更新的，本地持久化后绝大部分请求可以零上游调用。

难点：**每只股票的报告期披露日期不固定**（先后发布），"固定 TTL"要么刷得太勤，要么让部分股票长期陈旧。

目标：**最大化减少 upstream 调用，同时不出现任一股票长期未更新**。

### 1.1 一个必须先拆开的前提

`/stocks/{code}/financials` 的响应**混合了两种刷新节奏**：

| 字段块 | 例子 | 真实节奏 | 基准字段 |
|---|---|---|---|
| 盈利块 | `eps` / `roe_pct` / 营收 / 净利 / 同比环比 | **季度**（只在披露日变） | `report_date` |
| 估值块 | `pe_ttm` / `pb` / `ps` / `market_cap_yi` / `turnover_ratio_pct` | **每交易日**（随股价漂移） | `trade_date` |

把整份快照按"季度"持久化会让 `pe_ttm` / `pb` / 市值**静默错误**（格式合法、数值合理、基准日是旧的）。因此本文按块分别设计。`/financials/history` 与 `/business-composition` 只有季度块，不存在这个分裂。

### 1.2 v1 不做（YAGNI）

- **全市场批量刷新**（`finance_latest` / `finance_range` 不带 `codes=` 一次返回全市场）：它是 zzshare 独有能力，而本 server 的财务查询量是 per-stock 低频；3 次调用拉 ~5400 行换当天 3 只股票的需求是净亏。**留作后续增量**（可选 `tools/` CLI 或 opt-in env）。
- PE 历史分位、估值本地推算（前置 spec §2.2 的"宁可 null 不可近似"仍然有效）。
- `/agent/*` 的财务块集成。

## 2. 核心机制：一条推导出来的刷新门

### 2.1 季度起点门（`next_quarter_end`）

A 股报告期是监管固定的 4 个点（3/31 · 6/30 · 9/30 · 12/31），且**新一期的报告期必然晚于上一期**。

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
门开 ⟺ ref > today              # 未来日期异常：直接放行复查（见下）
     或 today >= next_quarter_end(ref) + 1 天
其中 ref = min(已持久化的 report_date, today)
```

| 已持久化 `report_date` | 下一期 | 门开起点 |
|---|---|---|
| 2026-03-31 | 6/30 | **2026-07-01** |
| 2026-06-30 | 9/30 | **2026-10-01** |
| 2026-09-30 | 12/31 | **2027-01-01** |
| 2026-12-31 | 3/31 | **2027-04-01** |

**这是报告期定义的直接推论，不是启发式**——所以它不可能导致漏刷新。它天然接住"年报 + 一季报挤在 4 月"的双披露季（两者截止日都是 4/30）：年报（12/31）入库后门自动落到 4/1。

**未来日期护栏**：上游 `statDate` 异常 / 时区错位可能把 `report_date` 写到未来（该异常本仓库在 K 线侧已显式承认，见 CLAUDE.md「K-line today's partial bar」第 6 条）。若直接以它为锚，门会顺延到那个未来季末之后，该股票数月不再刷新——恰好推翻本节的"不可能漏刷新"论证。故 `ref = min(report_date, today)`，且 `report_date > today` 时直接判门开。

**只做起点门，不做监管窗口终点门。** 终点门（"4/30 截止"这类硬编码）一旦设错，失败模式是**该刷的不刷**（静默陈旧）；起点门失败模式只能是"多查几次"。用安全性换掉一个硬编码维护面。

### 2.2 分块规则

| 块 | 持久化粒度 | 刷新触发 | 节流 |
|---|---|---|---|
| 快照盈利块 | `(code)` 最新一期 | 季度起点门（ref = 已存 `report_date`） | 每股票每块每交易日 ≤1 次 |
| 历史序列 | `(code, report_date)` | 季度起点门，**或**请求带了显式 `start_date`/`end_date` | 同上 |
| 估值块 | `(code)` 最新交易日 | 已存 `trade_date` 为 NULL **或** `< latest_trade_date` | 同上 |
| 主营构成 | `(code, report_date, category, item)` | 本地表为空，**或**季度起点门，**或**请求的 `report_date` 不在本地可用期集合 | 同上 |
| 权威空 | 无数据行 | 无季度门（无从推导），**仅日节流** | 同上 |

- **估值门必须显式处理 NULL**：THS 腿的估值来自 GBK 概览页，该页**不带时间戳**，故 `trade_date` 恒 `None`（`ths_fetcher.py:3943-3945`），而 THS 是北交所财务/估值的唯一来源。若写成 `stored < latest`，NB 上 `None < "2026-10-09"` 会 `TypeError→500`（Python）或恒假（SQL）→ 门永久关死。规则固定为 `stored is None → 门开`（无日期的行每日复查，受日节流）。
- **`latest_trade_date` 的取值**：`get_latest_trade_date_on_or_before(today) or today`。交易日历表唯一的写入点是 `/api/v1/calendar`（`api/routes/calendar.py:65`），启动无预热——为空时按今天算，绝不能把 `None` 带进比较。
- **历史序列的覆盖**：本设计**不做覆盖判定**。带显式 `start_date`/`end_date` 的请求一律触发刷新（受日节流）。理由：`min/max` 判据探不到内部空洞（先取 [2024,2025] 再取 [2010,2012]，库里 2013-2023 是洞，但 min/max 判"已覆盖"→ 返回带洞的结果 = 把"没取到"渲染成"不存在"）；而精确判据要么假设每季必报（对停牌股永久误刷），要么引入覆盖状态表。代价：显式窗口查询每交易日最多 1 次上游调用；缺省（最近 12 期）走本地 + 季度门，仍享受全部收益。
- **主营构成同理**：可用期集合由本地 `DISTINCT report_date` 推导（须由 §4.4 的整窗刷新保证其等价于上游窗口），判定**不带 category 过滤**——`category=industry` 对中期报告期合法为空，但其他分类有行。
- **权威空**（BJ 代码 zzshare 五表零覆盖 + zhitu fin/* 404 + THS 仅部分字段；新股无报告期）没有 `report_date` 可锚定，因此不设季度门，只受日节流。

### 2.3 日节流与并发

**规则：`checked_date == today` 即跳过，无论上次成功还是失败。** 成功与失败写同一条状态，一天一次。

- 同一 code 的并发请求会各自判定"门开"→ 重复上游调用。用 **per-(code, block) 的进程内锁**把"判定 + 拉取 + 写入"整体串行化。锁**跨越上游调用**（三腿链 + 超时可能数十秒），同 (code, block) 的并发请求会排队——这是刻意的（否则就是 stampede）。**锁**用**固定大小的池**（`hash((code, block)) % N`，N=64）而非无界 dict：四块 × 全市场会是两万级永不回收的对象，且 `hash` 碰撞只造成多余串行、不影响正确性。
- 跨进程不管（本地单进程 server）。
- **接受的代价**：一次瞬时上游抖动意味着该股票当天余下时间继续陈旧。对季度数据无关紧要；估值则有一天的 `trade_date` 在带内可见（§5.1）。换来的是少一个配置项、少一条规则。

**为什么不复用 `_refresh.py::DailyRefreshTracker`**（`_refresh.py:12`）：它是**进程内**状态，重启即丢——而本次改动的全部目的就是跨重启存活。状态必须落库。（其 `Lock` 只护住 dict 查改，不护住"拉取+写入"，本次的锁要跨整段。）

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
  code TEXT PRIMARY KEY, trade_date TEXT,   -- 可为 NULL（THS 概览页无时间戳）
  pe_ttm REAL, pe_lyr REAL, pb REAL, ps REAL, pcf REAL,
  market_cap_yi REAL, float_market_cap_yi REAL,
  total_share_wan_shares REAL, float_share_wan_shares REAL, turnover_ratio_pct REAL,
  source TEXT, updated_at DATETIME
);

-- 主营构成（整窗落库，见 §4.4）
CREATE TABLE financial_composition (
  code TEXT NOT NULL, report_date TEXT NOT NULL, category TEXT NOT NULL, item TEXT NOT NULL,
  rank INTEGER, revenue_yi REAL, revenue_share_pct REAL,
  cost_yi REAL, cost_share_pct REAL, profit_yi REAL, profit_share_pct REAL, gross_margin_pct REAL,
  source TEXT, updated_at DATETIME,
  PRIMARY KEY (code, report_date, category, item)
);

-- 刷新状态：日节流（不含数据；来源记在数据表的 source 列，此处不重复）
CREATE TABLE financial_refresh_state (
  code TEXT NOT NULL, block TEXT NOT NULL,   -- 'snapshot'|'series'|'valuation'|'composition'
  checked_date TEXT,        -- YYYY-MM-DD；最近一次尝试（成功 / 权威空 / 失败都写）
  updated_at DATETIME,
  PRIMARY KEY (code, block)
);
```

**主键代码一律 `normalize_stock_code()` 后的裸 6 位**。route 把**原始** `stock_code`（可能是 `SH600519`）传给 manager，若不归一化，`SH600519` 与 `600519` 会各成一键、各自一门、各自一次上游调用、各自一份权威空状态。既有缓存键就是归一化的（前置 spec §5 的 `fin:{normalized}`），本次保持。

**新增模块必须同步的注册点**（漏一处即 `reset_all` 后 `no such table`）：

| 文件 | 位置 |
|---|---|
| `persistence/__init__.py` | import 列表（:14）、`init_schema()` 体（:97-102）、`reset_all()` 的模块元组（:135）、`__all__` |
| `tests/conftest.py` | `tmp_db` 的模块元组（:146-156） |

`reset_all()` 从 `sqlite_master` **动态**删表，但不会清各模块的 `_schema_initialized_paths`——这正是它自己 docstring（:108-113）警告的失效模式。

### 3.1 为什么盈利块要两张表

`financial_snapshot` 与 `financial_quarterly` **不能合并**：上游调用不同、口径不同。快照锚定 `indicator/latest` 的 `statDate`（指标期），历史以 `income` 为 join spine。两者**可以合法地不同**——前置 spec §3.1 的"跨表 statDate 错配守卫"正是为此存在（指标有 Q3 而营收没有时，快照报 Q3 + 营收 null，而历史最新只到 Q2）。合并会把这个真实差异抹掉。

### 3.2 为什么估值块单独一张表

日频刷新。与季度数据同表会让整行每天被重写，并把"季度数据的 `updated_at`"污染成日频。

### 3.3 增长

`financial_snapshot` / `financial_valuation` / `financial_refresh_state` 的 PK 是 `code` 前缀 → 每股票固定行数，原地替换。**`financial_quarterly` 与 `financial_composition` 是只增不减的**——后者每次整窗刷新覆盖当前滑窗（600519 ≈ 200 行 / 37 期），但滑窗滑走后旧期仍留在库里，约 +4 期/年/股票。这是特性不是问题（报告期数据不可变，累积反而让老期查询永久命中本地、让 400 契约对老期自然失效），但**不要**依赖"本地 ≤ 200 行"。两张表都无无界增长，不需要保留策略。

## 4. 刷新路径与分层

### 4.1 持久化放在 manager 层（仿 `get_zt_pool`）

`manager.py:916` 的 `get_zt_pool` 是现成先例：manager 方法**本身持久化感知**（内部委托 `persistence.pool_daily.get_pool`，方法内惰性 import），路由一行不改；同时 `get_zt_pool_raw`（`manager.py:885`）是纯上游访问器（"no caching, no fallback ... the persistence layer is responsible for all read/write/fallback policy"）。

财务照搬：

```python
# 公开（路由调用）：persist-aware，入口先 normalize_stock_code
manager.get_financial_snapshot(code)
manager.get_financial_history(code, start_date, end_date)
manager.get_main_business_composition(code, category, report_date)

# 纯上游访问器（persistence 层调用；无缓存、无持久化策略）
manager.get_financial_snapshot_raw(code)
manager.get_financial_history_raw(code, start_date, end_date)
manager.get_main_business_composition_raw(code, category, report_date)   # 单切片
manager.get_main_business_composition_full(code)                          # 整窗，见 §4.4
manager.get_financial_valuation(code)   # 新增，见 §4.3；无 persist-aware 兄弟，故不带 _raw
```

**选 manager 层而非路由层的理由**：

1. **未来的调用点会长**。若以后 `/agent/stocks/batch-profile` 要加财务块，走 manager 自动获得持久化；走路由层则每个新调用点都得**记得**走 persistence——CLAUDE.md 里 boards 那条 "Don't call `manager.get_board_stocks(...)` directly" 反模式条目存在本身，就说明路由层方案要靠**纪律**维持。
2. **改动半径最小**：已核实三个 `manager.get_financial_*`（生产代码）的唯一调用者是 `routes/stocks.py:857/902/958`，返回形状 `(data, source)` 不变 → **路由零改动**，`source="persistence"` 自动流过。
3. **先例对称**：`get_zt_pool` 把持久化放进 manager，是因为它和财务一样是**单一可失败链、无 `?source=` 源路由**。boards 走路由层是因为它有源路由语义（`_with_source`、per-source 缓存键）——财务没有这个原因，故 CLAUDE.md 的 "Persistence-Only Routing (board endpoints)" 一节不适用。

依赖方向：route → manager(persist-aware) → `persistence.financials` → manager(_raw) → fetchers。`manager.py` 里对 `persistence.financials` 的 import 必须是**方法内惰性 import**，避免循环导入。

### 4.2 请求路径

```
1. code = normalize_stock_code(code)
2. 读 SQLite（该 code 的相关块）
3. 逐块判定（§2.2 的门 + §2.3 的日节流）
4. 门开的块 → 调对应的访问器 → upsert（并写该块的 checked_date）
5. 门未开的块 → 直接用 SQLite 的值
6. 合成返回；source：本次刷新过 = fetcher.name，纯本地 = "persistence"
```

| 块 | 刷新调用 | zzshare 腿调用数 | 频率 |
|---|---|---|---|
| 快照盈利块 | `get_financial_snapshot_raw` | 3（含估值，顺带写入） | ~4 次/年 |
| 历史序列 | `get_financial_history_raw(code, s, e)` | 2 | ~4 次/年 + 显式窗口 |
| 估值块 | `get_financial_valuation` | **1**（zzshare `valuation/latest`） | 1 次/交易日 |
| 主营构成 | `get_main_business_composition_full` | 1 | ~4 次/年 + 本地空 |

**估值腿的调用数按腿不同**（成本模型必须按腿读）：

| 腿 | 调用数 | 覆盖 |
|---|---|---|
| zzshare (P2) | **1** | 全 11 字段 |
| zhitu (P5) | **2**（`/hs/fin/income` 全量序列 + `/hs/real/ssjy/`）——`pe_ttm`/`ps` 需 `recs[-4:]`（`zhitu_fetcher.py:1355-1361`） | 9/11；`pe_lyr`/`pcf` null |
| ths (P7) | **1**（GBK 概览页） | 部分；`trade_date`/`pcf`/`turnover_ratio_pct` null；92xxxx 另缺 `float_share_wan_shares`/`float_market_cap_yi` |

**快照路径顺带写估值后，必须同步写 `(code,'valuation')` 的 `checked_date = today`**——否则同一次请求里估值门仍判"开"，再拉一次（同日重复调用）。

### 4.3 估值块的独立刷新通道

估值数据当前只存在于 `get_financial_snapshot`（3 次调用的路径）里。估值是日频的，若走它则每股票每交易日至少白拉 2 次，**把季度门省下的调用吃回去**。因此需要一条"只取估值"的通道。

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

**为什么不加新 capability**（`DataCapability` 是 `Flag` 枚举 `base.py:167`，成员即 capability）：capability 是**声明层**产物——它决定 explorer manifest 怎么列、`CAPABILITY_TO_METHOD` 怎么反射、对外语义上"存在这么一类能力"。估值块**没有对外端点**，为纯后端的取数切片加声明层成员是把实现细节泄漏到声明层。被否决的替代路径：

| 否决方案 | 否决理由 |
|---|---|
| 新 capability 成员 | 声明层污染（上） |
| 给 `get_financial_snapshot` 加 `blocks=` 参数 | 必须改 `_route_cap` 让它转发 `**kwargs`——`_route_cap(capability, method_name, *args, …)` 只转发 `*args`（`manager.py:1364-1398`），且它是 ~15 个方法的共用管道 |
| `hasattr` 过滤 candidates | 把"谁有能力"藏进隐式约定 |

**声明 `STOCK_FINANCIAL` 的 fetcher 有三个**——`ZzshareFetcher`(P2, `zzshare_fetcher.py:188`)、`ZhituFetcher`(P5, `zhitu_fetcher.py:87`)、`ThsFetcher`(P7, `ths_fetcher.py:866`)。三个都必须实现 `get_financial_valuation`：

- zzshare：`valuation/latest` 单调用。
- zhitu：`/hs/real/ssjy/` + `_get_financial_series`（复用已有 `_apply_realtime_valuation`）。
- **ths**：把 `_build_ths_snapshot`（`ths_fetcher.py:3927`）里的**概览页解析**抽成可独立调用的 helper，然后只抓概览页。该函数在任一盈利腿缺失时返回 `None`，所以不能直接复用；估值腿与盈利腿必须解耦。THS 是**北交所估值的唯一来源**。

漏掉任何一条腿的后果：`_with_failover` 会吞掉 `AttributeError`（`manager.py:386`）并记入 `errors` → `errors` 非空使 `empty_ok` 分支（`manager.py:425` `if not errors and empty_ok and fetchers`）被跳过 → **投 503 而不是契约里的 200 空**。守卫测试（这是**新模式**，`test_capability_method_map.py` 没有同类断言，不要声称等价）：

```python
# 复用 explorer/manifest.py:411 的 _classes_declaring_capability
def test_every_stock_financial_fetcher_implements_valuation():
    for cls in _classes_declaring_capability(DataCapability.STOCK_FINANCIAL):
        assert hasattr(cls, "get_financial_valuation")
```

**空值协议（P1，比 `{}` 更隐蔽的坑）**：访问器**必须**在"没有任何一个非 null 估值字段"时返回 **`None`**，而不是带 11 个 null 键的 dict。`_is_meaningful` 对**任何非空 dict** 恒真（`manager.py:27-33`），所以全 null dict 会 ① 短路链、② 被当成功写入 → `INSERT OR REPLACE` 把当天好行覆盖成全 null，而日节流已写 `checked_date=today` → **当天无法再修**。zhitu 的估值腿是 "best-effort, never fatal"（`zhitu_fetcher.py:1329-1331` 捕获后直接 return，字段全 null），所以这个形状真实可达。测试要断言"全 null dict → None"，不能只测 `{}`。

### 4.4 整窗刷新：主营构成需要一条 full 通道

`EastMoneyFetcher.get_main_business_composition` 的返回**永远只是请求的那一个 (report_date, category) 切片**：`report_date=None` 时取 `served = avail[-1]` 一期（`eastmoney/fetcher.py:946-947`），随后 `p["report_date"] != served` 跳过其余所有期（:951-953），再按 `MAINOP_TYPE` 过滤 category（:956-957）。

**若按这个返回落库**，则"先查 `category=product` 再查 `region`"会把未获取渲染成不存在：可用期集合由 `DISTINCT report_date`（不带 category，§2.2）推导 → 判定"已覆盖" → 本地查 region 得 0 行 → **200 + `records: []`**（茅台有地区拆分），且不报 400。违反"未知≠0"铁律。

**修法**：新增 `EastMoneyFetcher.get_main_business_composition_full(code)` —— 返回**整个 F10 滑窗的全部期 × 全部分类**（上游 `zygcfx` 本就已经全部解析进 `parsed`，只是最后被 `served` 过滤掉；实现即跳过 :951-953 的那层过滤）。**先例**：`get_board_stocks_full`（`manager.py:1285`）就是"给持久化层用的整量变体"，注释明写 "only ThsFetcher implements it"。

由此：刷新一次即覆盖全部可服务期 → 本地 `DISTINCT report_date` 等价于上游窗口 → 可用期集合与 400 契约都成立。

**历史序列不需要 full 变体**——`finance_stock(income, start_date, end_date)` 本身就是窗口参数化的，按 §2.2 的"显式窗口 ⇒ 刷新"处理。

### 4.5 删除 in-memory 缓存层

删除 `api/cache.py` 的三个槽 + 访问器 + 键构造器：

| 槽 | 说明 |
|---|---|
| `_financial_snapshot_cache` / `get_financial_snapshot_cache()` / `make_financial_snapshot_cache_key()` | |
| `_financial_history_cache` / `get_financial_history_cache()` / `make_financial_history_cache_key()` | |
| **`_main_business_cache`** / `get_main_business_cache()` / `make_main_business_cache_key()`（`cache.py:79/181/429`）——**注意不叫 `_financial_*`** | 按 spec 字面 grep 会漏删 |

同时删三个路由上的 `@cache_endpoint` 装饰器层与 `CACHE_TTL_STOCK_FINANCIAL`（`cache.py:61` / `.env.example:147` / `CLAUDE.md:537`）。

**理由**：TTL 短（如 30s）时两层数据实质等价 → 这层什么都没买到；TTL 长（现状 86400s）时它与交易日门**分歧**——估值按交易日变、TTL 按墙钟烧，周五 15:00 拉的数据在周六 15:00 后每次请求都白白重拉。现状 24h 正好两头不讨好。SQLite 单行读取亚毫秒级。

**安全性已核实**：三个 handler 都是 sync `def`，`map_errors` 返回 sync wrapper（`errors.py:97-106`），不触碰 CLAUDE.md 的 async 装饰器铁律；`cache_endpoint` 位于 `map_errors` 内侧、本就不参与异常映射，删除后 503/400/500 契约逐字节不变。

## 5. 公开契约

### 5.1 `source` 三态

| 情形 | `source` |
|---|---|
| 本次请求触发了刷新 | `fetcher.name`（如 `"ZzshareFetcher"` / `"EastMoneyFetcher"`） |
| 纯本地命中（门未开） | `"persistence"` |
| **权威空**（BJ / 新股 / 无拆分） | `""` —— **无论本次是否刷新过** |

第三行必须写死：同一天内首次请求（触发刷新、得空）与第二次请求（日节流命中、本地无行）必须给同一个值，否则 agent 无法区分"上游无覆盖"与"今天已查过、上游无覆盖"。（"查过且空"与"从没查过"由 `checked_date` 是否为空区分，不需要额外标志列。）

**这是面向 agent 的可见变化**（此前恒为 fetcher 名），同时它**就是新鲜度信号**：`"persistence"` = 值来自本地、未在本次请求中刷新。配合 in-band 的 `report_date` / `trade_date` / `pub_date`，agent 可自行判断年龄。与 boards 的 `data_source="persistence"` 先例一致。

### 5.2 陈旧语义

上游刷新失败（5xx / 超时）但本地有数据 → **200 + 陈旧数据 + `source="persistence"`**。不返回 503、不加显式陈旧标志字段。冷库 + 上游失败仍是 503。

### 5.3 已知接受的代价

**a) 降级源被锁定一个季度（仅盈利块）**。盈利块没有日频门——刷新成功后只能等下个季度门。若 zzshare 恰好在门开那一刻故障，结果落为备源版本并在整个季度内不再重试。**按腿枚举损失**（不要只算 zhitu）：

| 胜出的腿 | 丢失 |
|---|---|
| zhitu (P5) | `roe_pct` |
| ths (P7) | `roe_pct`，且快照不同源口径混合 |

估值块不受此影响的主体是 zzshare/zhitu 场景（次日走日频门自愈）；**BJ 例外**——其唯一来源是 THS，`trade_date` 恒 NULL，按 §2.2 的"NULL ⇒ 门开"每日复查，永远走 THS。

**b) 旧期重述在一个季度内不可见**。门只锚定**最新** `report_date`，针对老期（如 2025-03-31）的重述不改变 `MAX(report_date)`，因此该股本季度不会重取。这是**陈旧**而非"近似"（前置 spec 的"宁可 null 不可近似"针对的是后者），v1 接受。明确一点：门下次开时的刷新是**整窗重取**，届时上游已修正的老期会一并带出。

**c) agent 无法从响应分辨 null 的来源**。响应 `source` 恒为 `"persistence"`（§5.1），故 `roe_pct: null` 既可能是"上游本就无此字段"也可能是"备源锁定"。若实际使用中造成困扰，可把数据表的 `source` 列上浮到响应（契约变更）。

### 5.4 未变的契约

三个端点的入参校验（`_require_csi_stock_code`、`_fin_query_date`、`category` 枚举、`report_date` 不在滑窗 → 400）、响应 schema、单位、可空语义**全部不变**，**路由一行不改**。关键是 manager 的 persist-aware 层必须**合成与 raw 同形的 dict**，包括 `available_report_dates` 与 `requested_report_date_available` —— 路由读的是 `data.get("requested_report_date_available") is False`（`stocks.py:959`），这两个键由持久化层从本地可用期集合构造（不泄漏进公开 schema）。冷库 + 远过去 `report_date` 的 400 提示文案因此仍然准确。

`report_date` 字符串在进门函数前做 `d[:10]` + 容错解析：东财的 `REPORT_DATE` 带 `" 00:00:00"` 尾巴（`eastmoney/fetcher.py:929` 靠 `split(" ")[0]` 洗），任何写路径漏洗一次，`date.fromisoformat("2026-06-30 00:00:00")` 就抛 → 500。

## 6. 降级矩阵

| 情形 | 行为 |
|---|---|
| 冷库 + 上游正常 | 拉取 → upsert → 200，`source=fetcher.name` |
| 暖库 + 门未开 | 本地 → 200，`source="persistence"`，**零上游调用** |
| 暖库 + 门开 + 上游失败 | 陈旧数据 → 200，`source="persistence"` |
| 冷库 + 上游失败 | 503（不变） |
| 权威空（BJ / 新股） | 200 空契约 + `source=""`；写 `checked_date`，日节流 |
| `ZZSHARE_ENABLED=false` | 链收缩为 **zhitu → ths 两条腿**（不是单源）；估值 9/11→按腿递减 |
| 交易日历为空 | `latest = … or today`，退化为墙钟日节流（保守方向：多刷不漏刷） |
| `STOCK_DB_INIT=true` | 表重建 → 全冷 |

## 7. 配置

**不新增任何环境变量。** 删除 `CACHE_TTL_STOCK_FINANCIAL`。刷新节奏全部由 §2.1 的推导门 + §2.3 的日节流决定。

## 8. 测试计划

| # | 层 | 内容 |
|---|---|---|
| 1 | `persistence/financials.py` | `next_quarter_end` 边界（4 个门开起点 + 同/跨年 + 非季末日 + **未来日期 ⇒ 门开**）；**门未开 → 断言 raw 未被调用**（零上游，mock 计数）；日节流（成功与失败都写 `checked_date`）；并发同 code 只拉一次；upsert 幂等；**`trade_date` NULL ⇒ 门开**；**代码归一化（`SH600519` 与 `600519` 同键）**；权威空写入与 `source=""`；陈旧回退 |
| 2 | fetcher | `get_financial_valuation` 三条腿：zzshare（1 次 `valuation/latest`，全 11 字段）；zhitu（2 次，9/11，`pe_lyr`/`pcf` null）；ths（1 次概览页，`trade_date` null）。**全 null dict → `None`**（不是 `{}`）。`get_main_business_composition_full` 返回整窗（多期 × 全 category），对比单切片方法 |
| 3 | manager | `get_financial_valuation` failover（zzshare→zhitu→ths）；`test_every_stock_financial_fetcher_implements_valuation` 守卫 |
| 4 | route | 冷/暖/陈旧三态 + `source` 三值（含权威空同日二次请求恒 `""`）；**门未开时上游调用数为 0**；`?report_date=` 不在滑窗的 400 文案仍准确。**必须用 `tmp_db`（per-test 冷库）**，否则 session DB 已被前一个测试焐热，"冷库"前提不成立 |
| 5 | 回归 | **`tests/test_stock_financials_core.py` 直接调 `m.get_financial_*`（约 10 处：:139/159/179/205/239/279/314/344），manager 变 persist-aware 后这些会开始碰 SQLite——必须补 `tmp_db` 或改走 raw**；`test_zzshare_financials.py` / `test_zhitu_financials.py` / `test_eastmoney_main_business.py` / `test_ths_fetcher_financials.py` 的 fetcher 级断言不动；`test_api_cache.py::TestFinancialCacheKeys` / `TestFinancialKeyDateNormalization`（:248-331）随缓存槽删除调整 |

fixtures 一律取自真实上游响应（字段名/类型/单位/笔误/占位串形态与真实上游一致），沿用前置 spec §7 的纪律。

## 9. 文档同步

- `CLAUDE.md`：新增"财务数据持久化与刷新门"一节（§2.1 的门 + §2.2 的 NULL 处理 + §5.1 的 source 三态 + §5.2 的陈旧契约）；Configuration 节删 `CACHE_TTL_STOCK_FINANCIAL`；API→Capability routing 表 3 行加 "persist-aware" 注记。
- `.env.example`：删 `CACHE_TTL_STOCK_FINANCIAL`。
- `api-reference.md`：3 端点补 `source="persistence"` 与陈旧契约。
- `docs/source-tracking.md`：3 行矩阵更新（新增 `"persistence"` 取值）。
- **三个** fetcher 模块 docstring：`get_financial_valuation`（zzshare / zhitu / ths 各一）+ `get_main_business_composition_full`（eastmoney）。
- 前置 spec `2026-10-08-...` 顶注：标注 §2.2 zhitu 估值块条目已过时（交叉引用本文）。

## 10. 分支与提交

Python 代码走 `feat/financials-persistence` 分支 + PR；纯文档（CLAUDE.md / api-reference.md / source-tracking.md / 前置 spec 顶注）并入同 PR。

**该分支从未创建**——2026-10-10 搁置时仓库只有本文档本身（两个 commit：`ab2fa8a` 初版、`7283d58` rev2），全部落在 master，工作树无改动。§8 的测试计划与 §9 的文档同步清单从未执行。

## 11. 决策记录（被否决方案及理由）

| 方案 | 否决理由 |
|---|---|
| 全市场批量刷新（`finance_latest` 无 `codes`） | 小查询量下净亏；且是 zzshare 独有能力。留作后续可选工具 |
| 整份快照按季度持久化 | 估值块静默陈旧 |
| 估值块只留 in-memory 缓存 | 与盈利块跨两层合并 → 三态 source 复杂化；权威空仍需落状态表；TTL 在非交易日白拉上游 |
| 估值块本地推算 | 丢 `pe_lyr`/`pcf`；把 fetcher 的推导逻辑复制进持久化层（分层违规） |
| 监管窗口终点门（1/1-4/30 等） | 硬编码设错 → 该刷的不刷；起点门是数学推论，失败方向安全 |
| 新 capability `STOCK_FINANCIAL_VALUATION` | 声明层污染：估值无对外端点 |
| 给 `get_financial_snapshot` 加 `blocks=` 参数 | 要改 ~15 个方法共用的 `_route_cap` 转发 kwargs |
| 持久化放路由层（仿 boards） | 未来每个新调用点都要靠纪律走 persistence；boards 的先例理由是源路由语义，财务不具备 |
| 保留 in-memory `TTLCache` | 短 TTL 买不到东西、长 TTL 偏离交易日门 |
| 失败后单独的重试冷却（`FIN_RETRY_COOLDOWN`） | 锁已挡住同一 code 的并发重复拉取；换来多余旋钮+列+规则 |
| 复用 `_refresh.py::DailyRefreshTracker` 做节流 | 进程内状态，重启即丢，与本次目标相悖 |
| 覆盖判定用 `min/max(report_date)`（§2.2） | 探不到内部空洞 → 返回带洞结果 = 把"没取到"渲染成"不存在"；改用"显式窗口 ⇒ 刷新" |
| 主营构成按 fetcher 单切片返回落库 | 会把未获取的分类渲染成"不存在"（200 + 空），且不报 400 |
| `financial_refresh_state.last_error` 列 | 只写不读；降级矩阵/路由/测试都不消费 |
| 无界 `(code, block)` → `Lock` dict | 四块 × 全市场 = 两万级永不回收对象；改固定大小锁池 |
