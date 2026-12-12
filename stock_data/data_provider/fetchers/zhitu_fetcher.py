"""
Zhitu fetcher for A-share realtime quote + index K-line (Priority 5).

API: https://api.zhituapi.com/hs/real/ssjy/{stock_code}?token={token}
Token configured via ZHITU_TOKEN environment variable.

The ETF catalog is /fund/list/etf. ETF snapshots use /fund/real/ssjy/{code}
with six digits, and the original snapshot volume (pv) is in shares.
The fund K-line endpoints do not document the price adjustment basis.

Financial backup chain (spec 2026-10-08): ``get_financial_snapshot`` /
``get_financial_history`` derive SINGLE-QUARTER records from
``/hs/fin/income/{code}`` — the only financial endpoint this fetcher uses.
Upstream emits CUMULATIVE report-period values (H1 含 Q1); the §2.2
pipeline cleans ``-``/``--`` placeholders, dedups restatement rows by max
``plrq``, never trusts upstream sort order, differences absolutes, re-derives
margins/yoy/qoq from the differences, and leaves ``roe_pct`` null (weighted
ROE is not additive — no fake conversions). Empty answer = ``None`` / ``[]``
(never ``{}``, which would short-circuit manager failover). Zhitu fin/* is
404 for 北交所 — BJ coverage exists nowhere in this chain's zhitu leg.
``/hs/fin/ratios`` and ``/hs/gs/cwzb`` exist but are cumulative-basis /
``"--"``-riddled and intentionally unused.

Tick trades (spec docs/superpowers/specs/2026-10-12-zhitu-tick-trades-design.md):
``get_tick_trades`` wraps four ``zbjy`` URL forms — 沪深 ``/hs/real/zbjy/`` and
京市 ``/bj/stock/real/zbjy/``, each × (当天 bare ``/{code}`` | 历史
``/{yyyyMMdd}/{code}``). Probed upstream facts that override the docs: payload
arrives ASCENDING (docs claim 倒序; we re-sort), v is 股, rows after 15:00
(盘后固定价格交易) exist, and EVERY error is HTTP 200 + a JSON dict
``{"error": "404:…"}`` with GBK text (garbled logs are tolerated, not
re-decoded). History archive starts 2026-08-13 — the gate lives in
``persistence/tick_daily``, never here. Today's data finalizes post-close
(~60 min batch cadence intraday). ``[]`` is the legitimate 停牌 all-day no
trade answer and must never raise.
"""

import logging
import os
import re
from datetime import date, datetime, timedelta

import pandas as pd

from ..base import BaseFetcher, DataCapability, DataFetchError, normalize_stock_code
from ..core.types import RealtimeSource, UnifiedRealtimeQuote, safe_float, safe_int
from ..utils.code_converter import (
    to_zhitu_format,
    to_zhitu_index_market_suffix,
    to_zhitu_market_suffix,
)
from ..utils.etf_symbols import etf_catalog_entry, parse_etf_symbol
from ..utils.market_time import SHANGHAI_TZ, is_tick_time, shanghai_today
from ..utils.normalize import code_to_exchange

logger = logging.getLogger(__name__)

# API base URL
ZHITU_API_BASE = "https://api.zhituapi.com"

# Zhitu /hs/index/tree type2 → (type, subtype) mapping
ZHITU_TYPE2_MAPPING: dict[int, tuple[str, str]] = {
    0: ("industry", "申万行业"),
    1: ("industry", "申万二级"),
    2: ("concept", "热门概念"),
    3: ("concept", "概念板块"),
    4: ("concept", "地域板块"),
    5: ("industry", "证监会行业"),
    6: ("index", "分类"),
    7: ("index", "指数成分"),
    8: ("special", "风险警示"),
    9: ("index", "大盘指数"),
    10: ("special", "次新股"),
    11: ("special", "沪港通"),
    12: ("special", "深港通"),
}

# type → 合法 subtype 集合（与 persistence/board.py 保持同步）
ZHITU_SUBTYPES_BY_TYPE: dict[str, set[str]] = {
    "industry": {"申万行业", "申万二级", "证监会行业"},
    "concept": {"热门概念", "概念板块", "地域板块"},
    "index": {"分类", "指数成分", "大盘指数"},
    "special": {"风险警示", "次新股", "沪港通", "深港通"},
}


class ZhituFetcher(BaseFetcher):
    """Zhitu API fetcher for A-share realtime quotes (no historical data)."""

    name = "ZhituFetcher"
    priority = int(os.getenv("ZHITU_PRIORITY", "5"))
    supported_markets: set[str] = {"csi"}
    supported_data_types = (
        DataCapability.STOCK_REALTIME_QUOTE
        | DataCapability.ETF_LIST
        | DataCapability.ETF_REALTIME_QUOTE
        | DataCapability.STOCK_ZT_POOL
        | DataCapability.STOCK_INFO
        | DataCapability.STOCK_KLINE
        | DataCapability.STOCK_LIST
        | DataCapability.STOCK_BOARD
        | DataCapability.DIVIDEND
        | DataCapability.FUND_FLOW
        | DataCapability.HOLDER_NUM
        # 沪深指数 (/hz/ 前缀) — docs/zhitu/10-indices-api.md
        | DataCapability.INDEX_REALTIME_QUOTE
        | DataCapability.INDEX_KLINE
        # 财务备源 (/hs/fin/income 差分推导, spec 2026-10-08) — 无 BJ 覆盖
        | DataCapability.STOCK_FINANCIAL
        | DataCapability.STOCK_FINANCIAL_SERIES
        # 逐笔成交 (zbjy, spec 2026-10-12) — 单源能力；沪深 /hs/、京市 /bj/ 双前缀
        | DataCapability.STOCK_TICK
    )

    # 上游 ts (交易方向) → 归一化 side。0/1/2 = 中性盘/买入/卖出（快照级外内盘
    # 归责，非委托级逐笔）。其他值视为坏行（实测未见，防御上游加值时静默混入）。
    _TICK_SIDE_BY_TS: dict[int, str] = {0: "neutral", 1: "buy", 2: "sell"}

    def __init__(self):
        self._token = os.getenv("ZHITU_TOKEN", "").strip()

    def is_available(self) -> bool:
        """Check if Zhitu API token is configured."""
        return bool(self._token)

    def supports_kline(self, period, adjust, market, asset):
        """Zhitu K-line support matrix.

        Stock (asset="stock"):
            5/15/30/60 minutes only, no qfq/hfq (Zhitu's stock history API
            forces ``n``/``f``/``b`` adjust and only has minute bars).
        Index (asset="index", csi market only):
            d/w/m + 5/15/30/60 minutes, no adjust (指数无 qfq/hfq).
            1m 不支持 — 智兔无 1m 接口。
        HK/US indices: Zhitu 不支持, 走 Akshare / Yfinance / Tencent。
        """
        if market not in self.supported_markets:
            return False
        if asset == "index":
            if adjust not in ("", None):
                return False
            return period in ("d", "w", "m", "5", "15", "30", "60")
        # stock
        return period in ("5", "15", "30", "60") and adjust in ("", None)

    def _subclass_unavailable_reason(self) -> str | None:
        """Return a human-readable reason this fetcher is unavailable, or None.

        Mirrors the actual availability check so the explorer's docs can
        surface *why* the fetcher didn't register. Derived from real state
        (no hardcoded "token not set" literal that could drift from
        is_available()).
        """
        if not self._token:
            return f"ZHITU_TOKEN environment variable not set (required by {self.name})"
        return None

    def _convert_code(self, stock_code: str) -> str:
        """Convert to Zhitu format. Delegates to ``to_zhitu_format``."""
        return to_zhitu_format(stock_code)

    def _market_suffix(self, stock_code: str) -> str:
        """Zhitu market suffix. Delegates to ``to_zhitu_market_suffix``."""
        return to_zhitu_market_suffix(stock_code)

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        """Zhitu does not support historical data normalization."""
        raise DataFetchError("ZhituFetcher does not support historical K-line data")

    def get_realtime_quote(self, stock_code: str) -> UnifiedRealtimeQuote | None:
        """Get realtime quote from Zhitu API.

        Args:
            stock_code: Stock code (e.g., 600519, 000001)

        Returns:
            UnifiedRealtimeQuote with realtime data, or None if unavailable.
        """
        if not self.is_available():
            logger.warning("[ZhituFetcher] ZHITU_TOKEN not configured")
            return None

        code = self._convert_code(stock_code)
        data = self._fetch_json(
            f"/hs/real/ssjy/{code}",
            op_label=f"quote {stock_code}",
        )

        # Zhitu returns a dict directly (not a list). _fetch_json already
        # returns None for transport errors AND for the {"detail": ...}
        # upstream error envelope; both cases short-circuit to None here.
        if not isinstance(data, dict):
            logger.warning(
                f"[ZhituFetcher] Unexpected response type for {stock_code}: {type(data)}"
            )
            return None

        if not data:
            logger.warning(f"[ZhituFetcher] Empty response for {stock_code}")
            return None

        row = data

        return UnifiedRealtimeQuote(
            code=normalize_stock_code(stock_code),
            name=str(row.get("nm", "")),
            source=RealtimeSource.ZHITU,
            price=safe_float(row.get("p")),
            change_pct=safe_float(row.get("pc")),
            change_amount=safe_float(row.get("ud")),
            volume=safe_int(row.get("v"), 0)
            * 100
            * 10000,  # 万手→股 per spec §3.4 (Zhitu public /hs/real/ssjy/ v is in 万手; broker /hs/real/time/ is in 手 — see [[zhitu-upstream-volume-unit-inconsistency]])
            amount=safe_float(row.get("cje")),
            open_price=safe_float(row.get("o")),
            high=safe_float(row.get("h")),
            low=safe_float(row.get("l")),
            pre_close=safe_float(row.get("yc")),
            amplitude=safe_float(row.get("zf")),
            volume_ratio=safe_float(row.get("lb")),
            turnover_rate=safe_float(row.get("hs")),
            pe_ratio=safe_float(row.get("pe")),
            pb_ratio=safe_float(row.get("sjl")),
            total_mv=safe_float(row.get("sz")),
            circ_mv=safe_float(row.get("lt")),
        )

    def get_all_etfs(self) -> list[dict]:
        """Read the dedicated ETF directory from /fund/list/etf."""
        data = self._fetch_json("/fund/list/etf", op_label="ETF catalog")
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise DataFetchError("Zhitu ETF catalog returned invalid data")
        entries = {}
        for row in data:
            entry = etf_catalog_entry(row.get("dm"), row.get("mc"), row.get("jys"))
            if code_to_exchange(entry["code"]) is not None:
                continue
            key = (entry["code"], entry["exchange"])
            if entries.setdefault(key, entry) != entry:
                raise DataFetchError("Zhitu ETF catalog returned conflicting names")
        if data and not entries:
            raise DataFetchError("Zhitu ETF catalog contained only stock codes")
        return list(entries.values())

    def get_etf_quote(self, symbol: str) -> UnifiedRealtimeQuote | None:
        """Read the broker ETF snapshot using the six-digit code.

        The snapshot carries raw shares in pv and whole lots in v. The
        ETF feed can report tr=0 while there is recorded turnover. Treat that
        combination as an unavailable turnover rate.
        """
        code, _ = parse_etf_symbol(symbol)
        data = self._fetch_json(f"/fund/real/ssjy/{code}", op_label=f"ETF quote {code}")
        if not isinstance(data, dict) or (data and "p" not in data):
            raise DataFetchError(f"Zhitu ETF quote {code} returned invalid data")
        if data.get("p") is None:
            return None
        price = safe_float(data["p"])
        if isinstance(data["p"], bool) or price is None or price <= 0:
            raise DataFetchError(f"Zhitu ETF quote {code} returned an invalid price")
        stamp = data.get("t")
        if not isinstance(stamp, str) or len(stamp.strip()) < 18:
            raise DataFetchError(f"Zhitu ETF quote {code} returned an invalid timestamp")
        stamp = stamp.strip()
        if stamp[10].isdigit():
            stamp = f"{stamp[:10]}T{stamp[10:]}"
        if stamp.endswith("Z"):
            stamp = f"{stamp[:-1]}+00:00"
        try:
            as_of = datetime.fromisoformat(stamp)
        except ValueError as exc:
            raise DataFetchError(f"Zhitu ETF quote {code} returned an invalid timestamp") from exc
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=SHANGHAI_TZ)
        volume = safe_int(data.get("pv"))
        lots = safe_int(data.get("v"))
        if volume is None and lots is not None:
            volume = lots * 100
        amount = safe_float(data.get("cje"))
        turnover_rate = safe_float(data.get("tr"))
        if turnover_rate == 0 and ((volume or 0) > 0 or (amount or 0) > 0):
            turnover_rate = None
        return UnifiedRealtimeQuote(
            code=code,
            source=RealtimeSource.ZHITU,
            price=price,
            change_pct=safe_float(data.get("pc")),
            change_amount=safe_float(data.get("ud")),
            volume=volume,
            amount=amount,
            open_price=safe_float(data.get("o")),
            high=safe_float(data.get("h")),
            low=safe_float(data.get("l")),
            pre_close=safe_float(data.get("yc")),
            amplitude=safe_float(data.get("zf")),
            turnover_rate=turnover_rate,
            as_of=as_of,
        )

    def get_intraday_data(
        self, stock_code: str, period: str = "5", adjust: str = ""
    ) -> pd.DataFrame | None:
        """Get intraday minute-level data from Zhitu history API.

        API: https://api.zhituapi.com/hs/history/{code}.{market}/{period}/{adjust}?token={token}&st={date}&et={date}

        Args:
            stock_code: Stock code (e.g., 600519, 000001)
            period: Minute period - "5", "15", "30", "60" (NOT "1")
            adjust: Adjustment type - ""=不复权, "qfq"=前复权, "hfq"=后复权

        Returns:
            DataFrame with columns: time, open, high, low, close, volume, amount
            or None if not supported or period=1 (not supported by Zhitu).
        """
        # Zhitu doesn't support period=1 — checked BEFORE the network call
        # so we can raise DataFetchError (lets manager try next fetcher)
        # instead of swallowing it via _fetch_json's None-return.
        if period == "1":
            raise DataFetchError("ZhituFetcher does not support period=1")

        if not self.is_available():
            logger.warning("[ZhituFetcher] ZHITU_TOKEN not configured")
            return None

        code = normalize_stock_code(stock_code)
        market = self._market_suffix(stock_code)
        symbol = f"{code}{market}"

        # Map adjust: API format
        adj_map = {"": "n", "qfq": "f", "hfq": "b"}
        adj_value = adj_map.get(adjust, "n")

        # Get latest trade date
        from ..persistence.trade_calendar import get_latest_cached_trade_date

        latest_date = get_latest_cached_trade_date()
        if not latest_date:
            latest_date = date.today().strftime("%Y%m%d")
        else:
            latest_date = latest_date.replace("-", "")

        data = self._fetch_json(
            f"/hs/history/{symbol}/{period}/{adj_value}",
            params={"st": latest_date, "et": latest_date},
            op_label=f"intraday {stock_code}",
        )

        if not isinstance(data, list):
            logger.warning(f"[ZhituFetcher] Unexpected response type: {type(data)}")
            return None

        if not data:
            return None

        df = pd.DataFrame(data)
        return self._normalize_intraday_zhitu(df)

    def get_zt_pool(self, pool_type: str, date: str) -> list[dict] | None:
        """
        Get ZT (涨跌停) pool data from Zhitu API.

        Args:
            pool_type: Pool type - "zt" (涨停), "dt" (跌停), "zbgc" (炸板)
            date: Pool date in YYYY-MM-DD format

        Returns:
            List of stock dicts with normalized fields, or None if unavailable.
        """
        if not self.is_available():
            logger.warning("[ZhituFetcher] ZHITU_TOKEN not configured")
            return None

        # Map pool_type to Zhitu API path
        path_map = {"zt": "ztgc", "dt": "dtgc", "zbgc": "zbgc"}
        api_path = path_map.get(pool_type)
        if not api_path:
            logger.warning(f"[ZhituFetcher] Unknown pool_type: {pool_type}")
            return None

        data = self._fetch_json(
            f"/hs/pool/{api_path}/{date}",
            op_label=f"ZT pool {pool_type} {date}",
        )

        if not isinstance(data, list):
            logger.warning(f"[ZhituFetcher] Unexpected response type: {type(data)}")
            return None

        # Normalize and return
        return [self._normalize_zt_stock(row, pool_type) for row in data]

    def _normalize_zt_stock(self, row: dict, pool_type: str) -> dict:
        """Normalize Zhitu ZT pool response to standard format."""
        code = row.get("dm", "")
        # Strip exchange prefix: "sz000657" -> "000657", "sh600519" -> "600519"
        if code.startswith(("sh", "sz", "SH", "SZ")):
            code = code[2:]

        return {
            "code": code,
            "name": row.get("mc", ""),
            "price": row.get("p"),
            "change_pct": row.get("zf"),
            "amount": row.get("cje"),
            "circ_mv": row.get("lt"),
            "total_mv": row.get("zsz"),
            "turnover_rate": row.get("hs"),
            "lb_count": row.get("lbc"),
            "first_seal_time": row.get("fbt"),
            "last_seal_time": row.get("lbt"),
            "seal_amount": row.get("zj"),
            "seal_count": row.get("zbc"),
            "zt_count": row.get("tj"),
        }

    def _normalize_intraday_zhitu(self, df: pd.DataFrame) -> pd.DataFrame:
        """Normalize Zhitu history API output.

        Per spec §3.4, output ``volume`` is always in shares (股). Zhitu's
        stock history endpoint (``/hs/history/...``) returns ``v`` in **万手**
        (10,000 lots) — empirically verified 2026-07-06 with real token
        against Myquant gm SDK (returns shares directly, ratio = 10000
        between the two for the same code+date). Convert to shares:
        ``万手 × 10000 手/万手 × 100 股/手 = × 1_000_000``.
        """
        df = df.copy()
        df = df.rename(
            columns={
                "t": "time",
                "o": "open",
                "h": "high",
                "l": "low",
                "c": "close",
                "v": "volume",
                "a": "amount",
            }
        )
        if "time" in df.columns:
            # Zhitu returns ISO format with T, extract HH:MM:SS
            df["time"] = df["time"].astype(str).str[-8:]
        numeric_cols = ["open", "high", "low", "close", "volume", "amount"]
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        # 万手 → 股 per spec §3.4 (1 万手 = 10,000 手 = 1,000,000 股).
        if "volume" in df.columns:
            df["volume"] = df["volume"] * 10000 * 100
        keep_cols = ["time", "open", "high", "low", "close", "volume", "amount"]
        df = df[[c for c in keep_cols if c in df.columns]]
        return df

    def get_all_stocks(self, market: str = "csi") -> list:
        """Get the full A-share stock list from Zhitu's ``/hs/list/all``.

        Zhitu only supports A-share (``csi``); HK/US return ``[]`` so the
        manager's failover keeps trying other fetchers. Each item is
        ``{"code": <normalized dm>, "name": <mc>, "exchange": <jys>}``.
        Persistence normalizes the exchange (e.g. ``"sz"`` to ``"SZ"``).

        Returns:
            List of stock dicts, or ``[]`` on token absence / HTTP
            failure / parse error. Empty list (not raise) keeps the
            failover loop alive so the next fetcher can try.
        """
        if market not in ("csi", "cn"):
            return []
        if not self.is_available():
            logger.warning("[ZhituFetcher] ZHITU_TOKEN not configured")
            return []

        data = self._fetch_json(
            "/hs/list/all",
            op_label="get_all_stocks",
        )

        if not isinstance(data, list):
            logger.warning(f"[ZhituFetcher] get_all_stocks unexpected type: {type(data)}")
            return []

        result: list = []
        for row in data:
            if not isinstance(row, dict):
                continue
            code = normalize_stock_code(str(row.get("dm", "")))
            if not code:
                continue
            result.append(
                {
                    "code": code,
                    "name": str(row.get("mc", "")).strip(),
                    "exchange": str(row.get("jys", "")).strip().lower(),
                }
            )
        return result

    def get_stock_info(self, stock_code: str) -> dict | None:
        """公司画像 — Zhitu gs/gsjj 端点 (https://api.zhituapi.com/hs/gs/gsjj/{code}).

        返回归一化的 18 user-data 字段 (source 由 manager 注入)。失败返 None 让 failover 工作。

        Real upstream payload (probed 2026-07-14) does NOT include a ``code``
        key; identity comes from the URL path. Field names differ from the
        original commit's imagined schema: address lives in ``addr`` (not
        ``raddr``), registered capital in ``rprice``, secretary in ``secre``
        / ``sphone`` / ``semail``. Note: ``principal`` upstream is the **IPO
        underwriter (主承销商)** — it is NOT the legal representative
        (法人代表), so we deliberately leave ``legal_representative`` empty
        rather than mis-map to ``principal``. Zhitu does NOT expose share
        counts on this endpoint — ``total_shares`` / ``float_shares`` are
        always ``None``.
        """
        if not self.is_available():
            return None
        stock_code = normalize_stock_code(stock_code)
        data = self._fetch_json(
            f"/hs/gs/gsjj/{stock_code}",
            op_label=f"stock_info {stock_code}",
        )
        # Validate shape: dict + must carry `name` (real gsjj payloads always
        # do; absence means upstream returned a placeholder row or our URL is
        # wrong). Note: we do NOT gate on a `code` key — upstream never sends
        # one (the identity is in the URL path).
        if not isinstance(data, dict) or not data.get("name"):
            logger.warning("[ZhituFetcher] get_stock_info %s: malformed payload", stock_code)
            return None
        return {
            "code": stock_code,
            "name": data.get("name", "") or "",
            "ename": data.get("ename", "") or "",
            "market": "csi",
            "listed_date": str(data.get("ldate", "") or ""),
            "delisted_date": "",
            "total_shares": None,  # Zhitu gsjj 不暴露总股本
            "float_shares": None,  # Zhitu gsjj 不暴露流通股本
            "registered_address": data.get("addr", "") or "",
            "registered_capital": data.get("rprice", "") or "",
            # Zhitu 不暴露法人代表 — `principal` 是 IPO 主承销商，不要错填。
            "legal_representative": "",
            "business_scope": data.get("bscope", "") or "",
            "established_date": str(data.get("rdate", "") or ""),
            "secretary": data.get("secre", "") or "",
            "secretary_phone": data.get("sphone", "") or "",
            "secretary_email": data.get("semail", "") or "",
        }

    # ---------- index methods ----------
    # 智兔指数 API (https://www.zhituapi.com/hsindexapi.html) 使用 /hz/ 前缀,只支持沪深;
    # 股票用 /hs/. 字段命名风格与股票略有差异(见 docs/zhitu/10-indices-api.md):
    #   realtime: p/o/h/l/yc/cje/v/pv/ud/pc/zf/t
    #   history : t/o/h/l/c/v/a/pc/(sf)
    # 关键差异:
    #   - 指数无 PE/PB/总市值/流通市值 → UnifiedRealtimeQuote 这些字段留 None
    #   - 指数 v 字段是手(×100 → 股),与股票不同:
    #       股票 /hs/real/ssjy/ (public): v 是**万手** (× 1_000_000 → 股)
    #       股票 /hs/real/time/ (broker): v 是手 (× 100 → 股)
    #       指数 /hz/real/ssjy/          : v 是手 (× 100 → 股)
    #     见 [[zhitu-upstream-volume-unit-inconsistency]] — 2026-07-06 实测
    #   - 指数历史不返回 pct_chg, 需从 (c - pc) / pc * 100 计算。

    def get_index_realtime_quote(self, index_code: str) -> UnifiedRealtimeQuote | None:
        """Get realtime quote for a CSI index via /hz/real/ssjy/<code>.<mkt>.

        API: https://api.zhituapi.com/hz/real/ssjy/000001.SH?token=...

        Returns:
            UnifiedRealtimeQuote with OHLC + pre_close + change + volume/amount,
            or None on token absence / HTTP / parse / empty payload.

        Notes:
            - 智兔指数实时报价**不返回**指数名称;name 留空让 route 层用
              ``index_symbols.CSI_INDEX_MAP`` 补。
            - 智兔指数 v 字段是**手**(1 手 = 100 股),与股票 ``/hs/real/ssjy/``
              的万手不同 — 见 [[zhitu-upstream-volume-unit-inconsistency]]。
              KLineData 契约要股,所以 ``* 100`` 归一。
            - 指数无 PE / PB / 振幅(部分) — UnifiedRealtimeQuote 相应字段
              保持 None。``cje`` 直接当 amount(单位: 元)。
        """
        if not self.is_available():
            logger.warning("[ZhituFetcher] ZHITU_TOKEN not configured")
            return None

        code = normalize_stock_code(index_code)
        # 指数 000xxx → SH, 399xxx → SZ — 与股票 to_zhitu_market_suffix 相反。
        # 智兔指数 URL 必须用大写 .SH / .SZ, 股票历史用小写 .sh / .sz 也可,
        # 但 /hz/ 接口实测接受大写; 统一大写,减少歧义。
        market_suffix = to_zhitu_index_market_suffix(code)
        symbol = f"{code}{market_suffix}"
        data = self._fetch_json(
            f"/hz/real/ssjy/{symbol}",
            op_label=f"index_quote {index_code}",
        )

        if not isinstance(data, dict):
            logger.warning(
                f"[ZhituFetcher] index_quote unexpected type for {index_code}: {type(data)}"
            )
            return None
        if not data:
            logger.warning(f"[ZhituFetcher] index_quote empty response for {index_code}")
            return None

        return UnifiedRealtimeQuote(
            code=code,
            name="",  # 上游不返回 name; route 层 _resolve_index_name 补
            source=RealtimeSource.ZHITU,
            price=safe_float(data.get("p")),
            open_price=safe_float(data.get("o")),
            high=safe_float(data.get("h")),
            low=safe_float(data.get("l")),
            pre_close=safe_float(data.get("yc")),
            change_amount=safe_float(data.get("ud")),
            change_pct=safe_float(data.get("pc")),
            amplitude=safe_float(data.get("zf")),
            volume=safe_int(data.get("v"), 0)
            * 100,  # 手→股 per spec §3.4 (指数 /hz/real/ssjy/ v is 手 — 2026-07-06 实测)
            amount=safe_float(data.get("cje")),  # 单位: 元
            # 以下指数无对应字段, 保持 None
            volume_ratio=None,
            turnover_rate=None,
            pe_ratio=None,
            pb_ratio=None,
            total_mv=None,
            circ_mv=None,
        )

    def _get_index_kline_data(
        self,
        index_code: str,
        start_date: str,
        end_date: str,
        frequency: str,
    ) -> pd.DataFrame:
        """Fetch + normalize Zhitu index K-line for a single (start, end, freq) window.

        API: GET /hz/history/fsjy/<code>.<mkt>/<level>?token=...&st=YYYYMMDD&et=YYYYMMDD

        Returns:
            DataFrame with standard columns (date/open/high/low/close/volume/
            amount/pct_chg). pct_chg is computed from (close - pre_close) /
            pre_close * 100, since Zhitu's index history payload only carries
            ``pc`` (前收盘) not a percent change field.

        Raises:
            DataFetchError when the payload is empty / malformed, so the
            manager's failover loop moves on to the next fetcher.
        """
        code = normalize_stock_code(index_code)
        # 指数后缀规则与股票相反: 000xxx → SH, 399xxx → SZ。
        # 复用 code_converter.to_zhitu_index_market_suffix — 见其 docstring 解释。
        market_suffix = to_zhitu_index_market_suffix(code)
        symbol = f"{code}{market_suffix}"
        # upstream 需要 YYYYMMDD, route/manager 用 YYYY-MM-DD
        st = start_date.replace("-", "")
        et = end_date.replace("-", "")

        data = self._fetch_json(
            f"/hz/history/fsjy/{symbol}/{frequency}",
            params={"st": st, "et": et},
            op_label=f"index_kline {index_code} {frequency}",
        )
        if not isinstance(data, list):
            logger.warning(f"[ZhituFetcher] index_kline {index_code} unexpected type: {type(data)}")
            raise DataFetchError(f"ZhituFetcher index_kline {index_code} returned non-list payload")
        if not data:
            raise DataFetchError(f"ZhituFetcher index_kline {index_code} returned empty payload")

        df = pd.DataFrame(data)
        # Zhitu 历史 payload 用单字母列名 (t/o/h/l/c/v/a/pc/sf), 统一到标准列。
        # 复用 _normalize_intraday_zhitu 的命名 — intraday 和 daily 都来自同一上游。
        df = df.rename(
            columns={
                "t": "date",
                "o": "open",
                "h": "high",
                "l": "low",
                "c": "close",
                "v": "volume",
                "a": "amount",
            }
        )
        # date → datetime
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        # 数值列转换
        for col in ("open", "high", "low", "close", "volume", "amount", "pc"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        # 手→股 per spec §3.4 (指数 /hz/history/fsjy/ v is 手 — 2026-07-06 实测,
        # Myquant gm SDK 同日 v_shares / Zhitu v = 100 精确匹配)。
        if "volume" in df.columns:
            df["volume"] = df["volume"] * 100
        # pct_chg 从 pc (前收盘) 计算: (close - pc) / pc * 100
        if "close" in df.columns and "pc" in df.columns:
            df["pct_chg"] = (df["close"] - df["pc"]) / df["pc"] * 100
            # pc == 0 时除得 inf, 替换为 NA — 用 Series.replace 而非 pd.option_context
            # (后者在 pandas 2.x 已被移除)。
            df["pct_chg"] = df["pct_chg"].replace([float("inf"), float("-inf")], pd.NA)
        else:
            df["pct_chg"] = pd.NA
        # 保留标准列,丢弃 pc/sf 等内部字段
        keep = [
            c
            for c in ("date", "open", "high", "low", "close", "volume", "amount", "pct_chg")
            if c in df.columns
        ]
        df = df[keep]
        # 与 base._normalize_dataframe 保持一致: 注入 ``code`` 列, 下游导出
        # 工具(CSV / DB) 与 stock pipeline 对齐。route 层的 _build_kline_data
        # 不读 code, 加上不会破坏响应。
        df["code"] = code
        # NaN OHLCV 过滤
        before = len(df)
        df = df.dropna(subset=["open", "high", "low", "close", "volume"])
        if len(df) < before:
            logger.debug(
                f"[ZhituFetcher] index_kline {index_code}: dropped {before - len(df)} rows with NaN OHLCV"
            )
        return df.sort_values("date").reset_index(drop=True)

    def get_kline_data(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        frequency: str = "d",
        adjust: str | None = None,
        *,
        asset: str | None = None,
    ) -> pd.DataFrame:
        """Dispatch index codes to ``_get_index_kline_data`` (``/hz/`` prefix).

        Zhitu serves index K-line via the ``/hz/`` API; it does not do stock
        historical K-line, so stock codes fall through to the base
        implementation (whose ``_normalize_data`` raises ``DataFetchError``).
        See ``BaseFetcher._kline_with_index_dispatch``.
        """
        return self._kline_with_index_dispatch(
            self._get_index_kline_data,
            stock_code,
            start_date,
            end_date,
            frequency,
            adjust,
            asset=asset,
        )

    # ---------- board methods ----------

    def _fetch_board_tree(self) -> list[dict] | None:
        """Fetch raw /hs/index/tree response leaves. Returns list or None on failure."""
        if not self.is_available():
            return None
        data = self._fetch_json(
            "/hs/index/tree",
            op_label="_fetch_board_tree",
        )
        if not isinstance(data, list):
            return None
        return [r for r in data if isinstance(r, dict) and r.get("isleaf") == 1]

    def get_all_boards(
        self,
        board_type: str | None = None,
        subtype: str | None = None,
        source: str = "zhitu",
        include_quote: bool = False,
    ) -> list[dict]:
        """Get boards of a given type and optional subtype (unified entry).

        ``board_type=None`` returns every type the source exposes (concept /
        industry / index / special). ``subtype`` is ignored in that case
        (subtypes are scoped per type).

        Args:
            board_type: one of ``concept / industry / index / special``,
                or ``None`` for all types.
            subtype: source-specific subtype (validated by persistence).
            source: fetcher name (accepted for Manager interface symmetry;
                Zhitu is the only source here).
            include_quote: accepted for interface symmetry but ignored —
                Zhitu's ``/hs/index/tree`` doesn't expose realtime quote fields.

        Returns list of ``{code, name, type, subtype}`` dicts.
        Returns ``[]`` on failure or no match.
        """
        # ``source`` and ``include_quote`` are accepted for Manager interface
        # symmetry but unused here — Zhitu is the sole source for this method
        # and its /hs/index/tree endpoint doesn't expose quote fields.
        _ = source, include_quote

        leaves = self._fetch_board_tree()
        if leaves is None:
            return []

        out: list[dict] = []
        for row in leaves:
            type2 = row.get("type2")
            mapped = ZHITU_TYPE2_MAPPING.get(type2)
            if mapped is None:
                continue
            row_type, row_subtype = mapped
            if board_type is not None and row_type != board_type:
                continue
            if subtype is not None and row_subtype != subtype:
                continue
            out.append(
                {
                    "board_code": str(row.get("code", "")),
                    "name": str(row.get("name", "")),
                    "board_type": row_type,
                    "subtype": row_subtype,
                    # Zhitu boards are sw_xxx — no THS cid exists for them.
                    "ths_cid": None,
                }
            )
        return out

    def get_board_stocks(self, board_code: str, **kwargs) -> list[dict]:
        """Get stocks belonging to a Zhitu board via /hs/index/stock/{code}.

        Returns ``[{stock_code, stock_name, exchange}]`` or ``[]`` on failure.

        ``**kwargs`` absorbs ``source``/``include_quote`` passed by the Manager
        for interface symmetry — Zhitu's board-stock endpoint does not expose
        realtime quote fields, so ``include_quote`` is ignored.
        """
        if not self.is_available():
            return []
        data = self._fetch_json(
            f"/hs/index/stock/{board_code}",
            op_label=f"get_board_stocks({board_code})",
        )
        if not isinstance(data, list):
            return []
        return [
            {
                "stock_code": str(r.get("dm", "")).strip(),
                "stock_name": str(r.get("mc", "")).strip(),
                "exchange": str(r.get("jys", "")).strip().lower(),
            }
            for r in data
            if isinstance(r, dict) and r.get("dm")
        ]

    def get_stock_boards(self, stock_code: str, **kwargs) -> list[dict] | None:
        """Get boards a stock belongs to via /hs/index/index/{stock_code}.

        Returns ``[{code, name, type, subtype}]`` or ``None`` on failure.
        ``None`` (not ``[]``) so callers can distinguish "no data" from "no match".

        ``**kwargs`` absorbs ``source`` passed by the Manager for interface symmetry.
        """
        if not self.is_available():
            return None
        data = self._fetch_json(
            f"/hs/index/index/{stock_code}",
            op_label=f"get_stock_boards({stock_code})",
        )
        if not isinstance(data, list):
            return None

        out: list[dict] = []
        for r in data:
            if not isinstance(r, dict):
                continue
            code = str(r.get("code", "")).strip()
            name = str(r.get("name", "")).strip()
            if not code:
                continue
            subtype = self._infer_subtype_from_name(name)
            row_type = self._infer_type_from_subtype(subtype)
            out.append(
                {
                    "board_code": code,
                    "name": name,
                    "board_type": row_type,
                    "subtype": subtype,
                    "ths_cid": None,
                }
            )
        return out

    @staticmethod
    def _infer_subtype_from_name(name: str) -> str:
        """Extract subtype from Zhitu's ``A股-{大类}-{细分}`` name format.

        Example: "A股-申万行业-银行" → "申万行业"
        """
        parts = name.split("-")
        if len(parts) >= 2 and parts[0] == "A股":
            return parts[1]
        return ""

    @staticmethod
    def _infer_type_from_subtype(subtype: str) -> str:
        """Map subtype back to type."""
        for board_type, subtypes in ZHITU_SUBTYPES_BY_TYPE.items():
            if subtype in subtypes:
                return board_type
        return ""

    # ---------- shared helpers ----------

    def _fetch_json(
        self,
        path: str,
        *,
        params: dict | None = None,
        op_label: str,
        timeout: int = 10,
    ) -> object | None:
        """GET ``https://api.zhituapi.com{path}`` and return parsed JSON.

        Thin wrapper over :func:`stock_data.data_provider.utils.http.json_get`
        that injects the Zhitu token, classifies Zhitu's ``{"detail": ...}``
        error envelope, and swallows network errors so the manager's
        failover loop can transparently move on to the next fetcher.

        Centralises the boilerplate used by every ``hs/gs/*`` /
        ``hs/history/transaction/*`` endpoint we wrap: token injection, error
        envelope check, response raise, and exception logging. Returns ``None``
        on any failure so callers can treat "no data" uniformly.

        Args:
            path: URL path beginning with ``/`` (e.g. ``/hs/gs/jnff/600519``).
            params: Extra query string params; ``token`` is auto-merged.
            op_label: Short label for log messages (e.g. ``"dividend 600519"``).
            timeout: requests timeout in seconds.

        Returns:
            Parsed JSON (typically ``list`` or ``dict``), or ``None`` on
            network/HTTP/parse failure or upstream ``detail`` error.
        """
        from ..utils.http import json_get

        if not self.is_available():
            logger.warning(f"[ZhituFetcher] ZHITU_TOKEN not configured; skipping {op_label}")
            return None
        url = f"{ZHITU_API_BASE}{path}"
        merged: dict = {"token": self._token}
        if params:
            merged.update(params)
        try:
            data = json_get(url, params=merged, timeout=timeout)
        except DataFetchError as e:
            # json_get raises on timeout / HTTP error / parse error.
            # Log at warning level (same severity as the original hand-
            # rolled except block) and return None for failover semantics.
            logger.warning(
                "[ZhituFetcher] %s HTTP error: %s", op_label, str(e).replace(self._token, "***")
            )
            return None
        if isinstance(data, dict) and "detail" in data:
            logger.warning(
                f"[ZhituFetcher] {op_label} API error: {str(data.get('detail', ''))[:80]}"
            )
            return None
        return data

    # ---------- dividend (hs/gs/jnff) ----------

    def get_dividend(self, code: str, page_size: int = 20) -> list[dict]:
        """Get dividend history via Zhitu ``hs/gs/jnff`` endpoint.

        Zhitu schema (per docs/zhitu/04-listed-company-details.md, 近年分红):
            sdate   — 公告日期 yyyy-MM-dd
            give    — 每 10 股送股
            change  — 每 10 股转增
            send    — 每 10 股派息 (元, pre-tax)
            line    — 进度 (实施 / 预案 / 股东大会通过)
            cdate   — 除权除息日 yyyy-MM-dd
            edate   — 股权登记日 yyyy-MM-dd
            hdate   — 红股上市日 yyyy-MM-dd

        Zhitu's ``send`` is per-10-share (每10股派息); the unified schema's
        ``bonus_rmb`` is per-share (每股派息), so we ÷10 on that field.
        ``give`` / ``change`` are already per-10-share and need no scaling.

        Records with empty ``cdate`` (pre-disclosure only) are dropped —
        the unified ``date`` field is ``除权除息日`` and surfacing
        ``date=""`` would mislead clients. Records are sorted by
        ``cdate`` descending so the result matches the EastMoney /
        Baostock contract (most-recent ex-date first).

        ``page_size`` is applied as a post-sort cap (Zhitu returns all
        records in one call).
        """
        code = normalize_stock_code(code)
        data = self._fetch_json(
            f"/hs/gs/jnff/{code}",
            op_label=f"dividend {code}",
        )
        if not isinstance(data, list) or not data:
            return []
        rows = [r for r in data if isinstance(r, dict) and str(r.get("cdate") or "")]
        rows.sort(key=lambda r: str(r.get("cdate") or ""), reverse=True)
        out: list[dict] = []
        for row in rows[: max(1, page_size)]:
            out.append(
                {
                    "date": str(row.get("cdate") or ""),
                    "bonus_rmb": safe_float(row.get("send"), 0.0) / 10,  # 每10股→每股
                    "transfer_ratio": safe_float(row.get("change"), 0.0),
                    "bonus_ratio": safe_float(row.get("give"), 0.0),
                    "plan": str(row.get("line") or ""),
                }
            )
        return out

    # ---------- fund flow (hs/history/transaction) ----------

    @staticmethod
    def _parse_fund_flow_row(t: object) -> dict:
        """Map a Zhitu ``hs/history/transaction`` row to a fund-flow record.

        Zhitu classifies orders as 特大单 / 大单 / 中单 / 小单 (super / large /
        mid / small). The unified schema groups them into
        ``main_net`` (主力 = 特大 + 大) + ``mid_net`` + ``small_net`` +
        ``large_net`` + ``super_net`` — same five-tuple the EastMoney
        fetcher emits. Empty / missing fields fall back to 0.

        Zhitu's ``t`` (trading time) is one of:
            - daily: ``YYYY-MM-DD``  → exposed as ``date``
            - minute: ``YYYY-MM-DD HH:MM:SS``  → exposed as ``time``
        We preserve the raw string; the route layer's ``_format_date``
        helper handles datetime conversion.
        """
        if not isinstance(t, dict):
            return {}
        # 主力净流入 = 特大单 + 大单 (主买 - 主卖)
        super_net = safe_float(t.get("zmbstdcje"), 0.0) - safe_float(t.get("zmsstdcje"), 0.0)
        large_net = safe_float(t.get("zmbddcje"), 0.0) - safe_float(t.get("zmsddcje"), 0.0)
        mid_net = safe_float(t.get("zmbzdcje"), 0.0) - safe_float(t.get("zmszdcje"), 0.0)
        small_net = safe_float(t.get("zmbxdcje"), 0.0) - safe_float(t.get("zmsxdcje"), 0.0)
        time_str = str(t.get("t") or "")
        # Zhitu minute records carry "YYYY-MM-DD HH:MM:SS"; daily records
        # carry "YYYY-MM-DD". The minute schema wants ``HH:MM:SS`` — slice
        # the last 8 chars (mirrors Zhitu's own ``_normalize_intraday_zhitu``
        # convention). For daily the time field is irrelevant and gets
        # dropped at the route boundary.
        has_time = " " in time_str
        record: dict = {
            "time": time_str[-8:] if has_time else "",
            "date": time_str.split(" ")[0] if time_str else "",
            "main_net": super_net + large_net,
            "small_net": small_net,
            "mid_net": mid_net,
            "large_net": large_net,
            "super_net": super_net,
        }
        return record

    def _fund_flow_records(
        self,
        code: str,
        *,
        st: str,
        et: str,
        limit: int,
        op_label: str,
    ) -> list[dict]:
        """Shared helper for minute / daily fund flow.

        ``st`` / ``et`` use Zhitu's ``YYYYMMDD`` format. ``limit`` caps the
        number of returned rows (Zhitu's ``lt=`` query param).
        """
        code = normalize_stock_code(code)
        data = self._fetch_json(
            f"/hs/history/transaction/{code}",
            params={"st": st, "et": et, "lt": str(limit)},
            op_label=op_label,
        )
        if not isinstance(data, list) or not data:
            return []
        out: list[dict] = []
        for t in data:
            row = self._parse_fund_flow_row(t)
            if row:
                out.append(row)
        return out

    def get_fund_flow_minute(self, code: str) -> list[dict]:
        """Get intraday minute-level fund flow via Zhitu.

        Returns the most recent trading day's minute bars (Zhitu updates
        ``hs/history/transaction`` at 21:30 with the day's final bars).
        Records expose ``time`` (HH:MM:SS) and zero out ``date`` so the
        response model (which is ``FundFlowMinuteRecord``) renders
        correctly.

        Per docs/zhitu/05-realtime-trading.md: 资金流向数据 with no
        ``st``/``et`` returns all historical data; we constrain to the
        latest cached trade date to keep payloads small.
        """
        from ..persistence.trade_calendar import get_latest_cached_trade_date

        latest = get_latest_cached_trade_date()  # YYYY-MM-DD or None
        ymd = latest.replace("-", "") if latest else date.today().strftime("%Y%m%d")
        rows = self._fund_flow_records(
            code,
            st=ymd,
            et=ymd,
            limit=480,
            op_label=f"fund_flow_minute {code}",
        )
        # Strip the date field — minute schema doesn't carry it.
        for r in rows:
            r.pop("date", None)
        return rows

    def get_fund_flow_120d(self, code: str) -> list[dict]:
        """Get 120-day fund flow history via Zhitu.

        Returns daily bars (Zhitu updates daily at 21:30). Records
        expose ``date`` (YYYY-MM-DD) and zero out ``time`` so the
        response model (``FundFlowDailyRecord``) renders correctly.
        """
        et = date.today().strftime("%Y%m%d")
        st = (date.today() - timedelta(days=120)).strftime("%Y%m%d")
        rows = self._fund_flow_records(
            code,
            st=st,
            et=et,
            limit=120,
            op_label=f"fund_flow_120d {code}",
        )
        # Strip the time field — daily schema doesn't carry it.
        for r in rows:
            r.pop("time", None)
        return rows

    # ---------- tick trades (逐笔成交, zbjy) ----------

    def get_tick_trades(
        self, code: str, trade_date: str, market_date: str | None = None
    ) -> list[dict]:
        """One trading day of 逐笔成交 via Zhitu ``zbjy`` (spec 2026-10-12).

        URL selection (2×2): ``code_to_exchange(code) == "BJ"`` picks the
        京市 prefix ``/bj/stock/real/zbjy``, everything else ``/hs/real/zbjy``;
        ``trade_date == today`` hits the 当天 endpoint (bare ``/{code}``), any
        earlier date the 历史 endpoint (``/{yyyyMMdd}/{code}``).

        Upstream facts (PROBED 2026-10-12 — trust these over the docs):
        - success is a JSON list of ``{d,t,v,p,ts}`` with ``v`` in **股** and
          ``p`` in 元; rows after 15:00 (盘后固定价格交易) exist and are kept;
        - the payload arrives ASCENDING in practice while the docs claim
          descending — we always re-sort explicitly (spec D6);
        - every error is ``HTTP 200`` + a JSON **dict** ``{"error": "404:…"}``
          (GBK text; garbled log is acceptable, "tolerant" only means
          "doesn't crash"). A non-list result therefore means failure.

        Returns normalized rows ascending by time:
        ``{"time": "HH:MM:SS", "price": float, "volume": int, "side": str}``.

        Raises:
            DataFetchError: fetch failure (no token / network / dict-error
                envelope / non-list) or a non-empty payload whose rows are
                ALL malformed. A legitimately empty trading day (停牌)
                returns ``[]`` — never raise, never fake.
        """
        code = normalize_stock_code(code)
        today_str = market_date or shanghai_today()
        prefix = "/bj/stock/real/zbjy" if code_to_exchange(code) == "BJ" else "/hs/real/zbjy"
        if trade_date == today_str:
            path = f"{prefix}/{code}"
        else:
            path = f"{prefix}/{trade_date.replace('-', '')}/{code}"

        data = self._fetch_json(path, op_label=f"tick_trades {code} {trade_date}")
        if not isinstance(data, list):
            # Covers the {"error": ...} envelope, None (network / missing
            # token — _fetch_json's failure channel), and any future
            # structural drift. _fetch_json only classifies the "detail"
            # key, so the "error" dict lands here verbatim by design.
            raise DataFetchError(f"Zhitu tick trades unavailable for {code} {trade_date}")

        rows: list[dict] = []
        dropped = 0
        for r in data:
            row = self._parse_tick_row(r, trade_date)
            if row is None:
                dropped += 1
                continue
            rows.append(row)
        if dropped:
            logger.warning(
                f"[ZhituFetcher] tick_trades {code} {trade_date}: dropped {dropped} malformed rows"
            )
        if data and not rows:
            raise DataFetchError(
                f"Zhitu tick trades for {code} {trade_date}: no valid rows in payload"
            )
        rows.sort(key=lambda r: r["time"])
        return rows

    def _parse_tick_row(self, row: object, trade_date: str) -> dict | None:
        """One zbjy row → normalized tick, or None if unusable."""
        if not isinstance(row, dict) or row.get("d", trade_date) != trade_date:
            return None
        t = row.get("t")
        price = safe_float(row.get("p"))
        volume = safe_int(row.get("v"))
        ts = safe_int(row.get("ts"))
        if not is_tick_time(t) or price is None or volume is None:
            return None
        if price <= 0 or volume < 0:  # 占位/畸形值拒收（评审 P2-7 同防御姿态）
            return None
        side = self._TICK_SIDE_BY_TS.get(ts) if ts is not None else None
        if side is None:
            return None
        return {"time": t, "price": price, "volume": volume, "side": side}

    # ---------- holder_num (hs/gs/gdbh) ----------

    def get_holder_num_change(self, code: str, page_size: int = 10) -> list[dict]:
        """Get shareholder count change via Zhitu ``hs/gs/gdbh`` endpoint.

        Zhitu schema (per docs/zhitu/04-listed-company-details.md, 股东变化趋势):
            jzrq — 截止日期 yyyy-MM-dd (报告期)
            gdhs — 股东户数 (string in payload — coerce to int)
            bh   — 比上期变化情况 (free text like ``减少28718`` / ``新增1702``)

        Unified schema (``HolderNumRecord``) wants:
            date / holder_num / change_num / change_ratio / avg_shares

        Zhitu doesn't expose ``change_ratio`` or ``avg_shares`` — those
        land as 0.0 / 0. We extract the absolute change from ``bh`` by
        skipping ``新增``/``减少`` prefixes (best-effort; falls back to 0
        on unrecognised text).
        """
        code = normalize_stock_code(code)
        data = self._fetch_json(
            f"/hs/gs/gdbh/{code}",
            op_label=f"holder_num {code}",
        )
        if not isinstance(data, list) or not data:
            return []
        rows: list[dict] = []
        for r in data:
            if not isinstance(r, dict):
                continue
            date_str = str(r.get("jzrq") or "")
            if not date_str:
                continue
            holder_num = safe_int(r.get("gdhs"), 0)
            bh_raw = str(r.get("bh") or "")
            # Extract the leading integer magnitude. ``bh`` shapes seen
            # in the docs: "减少28718", "减少21489", "新增1702", "新增43053".
            m = re.search(r"-?\d+", bh_raw.replace(",", ""))
            change_num = int(m.group(0)) if m else 0
            # 新增 / 减少 flips the sign of the magnitude.
            #
            # Live-network probe (scripts/probe_zhitu_holder_num.py, 2026-07-17)
            # verified across 105 records that the intuitive semantic is the
            # CORRECT one — "新增N" means holder_num went UP by N, "减少N" means
            # DOWN by N. The previous sign convention (新增→-, 减少→+) was
            # inverted across every single row. The docs example referenced in
            # the prior comment appears to have been misread; this fix aligns
            # the output with the actual upstream meaning.
            if "减少" in bh_raw and change_num > 0:
                change_num = -change_num
            elif "新增" in bh_raw and change_num > 0:
                pass  # already positive — 新增 means actual increase
            rows.append(
                {
                    "date": date_str,
                    "holder_num": holder_num,
                    "change_num": change_num,
                    "change_ratio": 0.0,
                    "avg_shares": 0.0,
                }
            )
        # Newest report date first — matches EastMoney / schema expectation.
        rows.sort(key=lambda r: r["date"], reverse=True)
        return rows[: max(1, page_size)]

    # ---------- financials backup chain (hs/fin/income) ----------

    _FIN_CUM_FIELDS = (
        # (contract key, upstream cumulative column, is_money)  money: 元→亿
        ("total_revenue_yi", "yyzsr", True),
        ("net_profit_yi", "jlr", True),
        ("net_profit_attr_yi", "gsmgsyzzdjlr", True),
        ("deduct_net_profit_attr_yi", "jlrhfcjcx", True),
        ("operating_profit_yi", "yylr", True),
        ("eps", "jbmgsy", False),
    )
    _FIN_QUARTER_OF_MONTH = {3: 1, 6: 2, 9: 3, 12: 4}

    @staticmethod
    def _fin_date(value: object) -> str | None:
        """Normalize a zhitu date ('2026-06-30' / '20260630' / with time part)
        to 'YYYY-MM-DD', else None. Local twin of the zzshare fetcher's
        helper — fetchers must not import each other's privates.

        Component-wise digit validation (review P2-3): a loose len+dash check
        would accept '2026-ab-30' and then ``int(d[5:7])`` would raise
        ValueError INSIDE the fetcher — violating the fetcher-only-
        DataFetchError contract (manager folds anything else into the
        failover chain)."""
        if value is None:
            return None
        s = str(value).strip().split(" ")[0]
        if len(s) == 8 and s.isdigit():
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
        if (
            len(s) == 10
            and s[4] == "-"
            and s[7] == "-"
            and s[:4].isdigit()
            and s[5:7].isdigit()
            and s[8:10].isdigit()
        ):
            return s
        return None

    @staticmethod
    def _fin_row_rank(row: dict) -> tuple:
        """Deterministic tie-break key for same-(jzrq,plrq) restatement pairs:
        value-based, so input order cannot flip which row survives (review
        P2-1). None values sort to -inf."""
        out = []
        for col in ("yyzsr", "jlr", "gsmgsyzzdjlr"):
            f = safe_float(row.get(col))
            out.append(f if f is not None else float("-inf"))
        return tuple(out)

    @classmethod
    def _build_single_quarter_series(cls, raw: object) -> list[dict]:
        """Derive SINGLE-QUARTER financial records from ``/hs/fin/income``
        CUMULATIVE rows (spec rev2 §2.2 — the backup chain's only algorithm).

        Pipeline: clean (``-``/``--`` → None via safe_float) → dedup by report
        period keeping the max ``plrq`` row (upstream emits restatement
        duplicates — measured ~20 on 600519's 122 rows) → order ASC (upstream
        ASC/DESC depends on whether st/et were passed, never trust it) →
        difference. Q1 single-quarter = its own cumulative. Non-Q1 without
        its same-year predecessor emits null absolutes (no extrapolation).

        Margins are re-derived from single-quarter deltas:
        ``gross = (Δyyzsr − Δyycb) / Δyyzsr``, ``net = Δjlr / Δyyzsr``.
        YoY compares against last year's same quarter; QoQ against the
        chronologically adjacent period (Q1's QoQ legitimately points at
        last year's Q4 — spec §3.2 keeps it). ``roe_pct`` is ALWAYS None:
        weighted ROE is not additive and we refuse fake conversions.
        """
        rows = raw if isinstance(raw, list) else []
        best: dict[tuple[int, int], dict] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            d = cls._fin_date(r.get("jzrq"))
            if not d:
                continue
            month = int(d[5:7])
            q = cls._FIN_QUARTER_OF_MONTH.get(month)
            if q is None:
                continue
            pub = cls._fin_date(r.get("plrq")) or ""
            key = (int(d[:4]), q)
            prev = best.get(key)
            # Dedup restatement pairs: latest plrq wins (spec §2.2). When
            # plrq TIES (real upstream emits same-jzrq same-plrq pairs with
            # different values), fall back to a value-based deterministic
            # pick so ASC vs DESC input order cannot change the output
            # (review P2-1).
            if prev is None:
                best[key] = {**r, "_date": d, "_pub": pub}
            else:
                prev_pub = prev.get("_pub") or ""
                if pub > prev_pub or (
                    pub == prev_pub and cls._fin_row_rank(r) >= cls._fin_row_rank(prev)
                ):
                    best[key] = {**r, "_date": d, "_pub": pub}

        ordered = sorted(best)
        sq_cum: dict[tuple[int, int], dict[str, float | None]] = {}
        for y, q in ordered:
            row = best[(y, q)]
            vals: dict[str, float | None] = {}
            base = best.get((y, q - 1)) if q > 1 else None
            for contract_key, col, is_money in cls._FIN_CUM_FIELDS:
                cur = safe_float(row.get(col))
                if cur is None:
                    vals[contract_key] = None
                elif q == 1:
                    vals[contract_key] = cur / 1e8 if is_money else cur
                else:
                    prev_cum = safe_float(base.get(col)) if base else None
                    if prev_cum is None:
                        vals[contract_key] = None
                    else:
                        delta = cur - prev_cum
                        vals[contract_key] = delta / 1e8 if is_money else delta
            # single-quarter cost for margins
            cost_sq: float | None = None
            if q == 1:
                cost_sq = safe_float(row.get("yycb"))
            else:
                cur_c = safe_float(row.get("yycb"))
                prev_c = safe_float(base.get("yycb")) if base else None
                cost_sq = None if (cur_c is None or prev_c is None) else cur_c - prev_c
            rev_sq = vals["total_revenue_yi"]
            if rev_sq is not None and rev_sq > 0:
                vals["_gross_pct"] = (
                    None if cost_sq is None else (rev_sq - cost_sq / 1e8) / rev_sq * 100
                )
                jp = vals["net_profit_yi"]
                vals["_net_pct"] = None if jp is None else jp / rev_sq * 100
            else:
                vals["_gross_pct"] = None
                vals["_net_pct"] = None
            sq_cum[(y, q)] = vals

        out: list[dict] = []
        for idx, (y, q) in enumerate(ordered):
            vals = sq_cum[(y, q)]
            rec: dict = {
                "report_date": best[(y, q)]["_date"],
                "pub_date": best[(y, q)]["_pub"] or None,
                "total_revenue_yi": vals["total_revenue_yi"],
                "net_profit_yi": vals["net_profit_yi"],
                "net_profit_attr_yi": vals["net_profit_attr_yi"],
                "deduct_net_profit_attr_yi": vals["deduct_net_profit_attr_yi"],
                "operating_profit_yi": vals["operating_profit_yi"],
                "eps": vals["eps"],
                "roe_pct": None,
                "gross_margin_pct": vals["_gross_pct"],
                "net_margin_pct": vals["_net_pct"],
            }

            def _ratio(cur: float | None, base_v: float | None) -> float | None:
                if cur is None or base_v is None or base_v == 0:
                    return None
                return (cur - base_v) / abs(base_v) * 100

            yoy_vals = sq_cum.get((y - 1, q), {})
            # QoQ base must be the LITERALLY previous quarter (y, q-1) or,
            # for Q1, (y-1, 4) — review P2-2. ordered[idx-1] alone would let
            # a gapped series (e.g. 2025-Q1 → 2026-Q1, 4 quarters apart)
            # pass a cross-year ratio off as 环比.
            expected_prev = (y, q - 1) if q > 1 else (y - 1, 4)
            prev_key = ordered[idx - 1] if idx > 0 else None
            qoq_vals = sq_cum.get(prev_key, {}) if prev_key == expected_prev else {}
            rec["revenue_yoy_pct"] = _ratio(
                vals["total_revenue_yi"], yoy_vals.get("total_revenue_yi")
            )
            rec["net_profit_yoy_pct"] = _ratio(
                vals["net_profit_attr_yi"], yoy_vals.get("net_profit_attr_yi")
            )
            rec["revenue_qoq_pct"] = _ratio(
                vals["total_revenue_yi"], qoq_vals.get("total_revenue_yi")
            )
            rec["net_profit_qoq_pct"] = _ratio(
                vals["net_profit_attr_yi"], qoq_vals.get("net_profit_attr_yi")
            )
            out.append(rec)
        return out

    _FINANCE_VALUATION_KEYS = (
        "trade_date",
        "pe_ttm",
        "pe_lyr",
        "pb",
        "ps",
        "pcf",
        "market_cap_yi",
        "float_market_cap_yi",
        "total_share_wan_shares",
        "float_share_wan_shares",
        "turnover_ratio_pct",
    )

    def get_financial_snapshot(self, code: str) -> dict | None:
        """Zhitu backup snapshot: last derived single-quarter record + valuation.

        Profit fields come from the §2.2 differencing pipeline. ``roe_pct``
        stays an honest ``None`` (weighted ROE is not additive, so the
        differencing pipeline cannot produce it). Returns ``None`` — never
        ``{}`` — when nothing is derivable (BJ codes 404 upstream, 新股无报告期),
        keeping the manager's empty-chain semantics intact.

        The valuation block is filled from ``/hs/real/ssjy/`` — the endpoint
        ``get_realtime_quote`` already calls. It costs one extra request, is
        best-effort (a dead quote leg leaves the block null and does NOT throw
        away the profit block), and is amortised by the route's
        ``CACHE_TTL_STOCK_FINANCIAL``.
        """
        recs = self._get_financial_series(code)
        if not recs:
            return None
        snap = dict(recs[-1])
        for k in self._FINANCE_VALUATION_KEYS:
            snap[k] = None
        self._apply_realtime_valuation(snap, recs, normalize_stock_code(code))
        return snap

    def _apply_realtime_valuation(self, snap: dict, recs: list[dict], code: str) -> None:
        """Fill the snapshot's valuation block from the realtime quote.

        ``pe`` from that endpoint is 动态市盈率 (总市值 ÷ 预估全年净利), which
        is neither TTM nor 静态 — mapping it into ``pe_ttm`` would mislabel it,
        so it is left unused and ``pe_ttm`` is derived exactly instead:
        市值 ÷ 最近 4 个单季归母合计, from this leg's own single-quarter series
        (600519 lands on 19.2775, the zzshare primary's published value).

        ``pe_lyr`` (静态) and ``pcf`` have no zhitu source → null.
        """
        try:
            quote = self._fetch_json(f"/hs/real/ssjy/{code}", op_label=f"quote {code}")
        except Exception as exc:  # best-effort leg, never fatal
            logger.warning(f"[ZhituFetcher] 估值腿失败, 置空: {exc}")
            return
        if not isinstance(quote, dict) or not quote:
            return

        stamp = str(quote.get("t") or "")
        price = safe_float(quote.get("p"))
        market_cap = safe_float(quote.get("sz"))
        float_cap = safe_float(quote.get("lt"))
        snap["pb"] = safe_float(quote.get("sjl"))
        snap["turnover_ratio_pct"] = safe_float(quote.get("hs"))
        snap["trade_date"] = stamp[:10] if len(stamp) >= 10 else None
        if market_cap is not None:
            snap["market_cap_yi"] = market_cap / 1e8
        if float_cap is not None:
            snap["float_market_cap_yi"] = float_cap / 1e8
        if price:
            if market_cap is not None:
                snap["total_share_wan_shares"] = market_cap / price / 1e4
            if float_cap is not None:
                snap["float_share_wan_shares"] = float_cap / price / 1e4

        market_cap_yi = snap["market_cap_yi"]
        if market_cap_yi is None:
            return
        for source_key, target_key in (
            ("net_profit_attr_yi", "pe_ttm"),
            ("total_revenue_yi", "ps"),
        ):
            tail = [r.get(source_key) for r in recs[-4:]]
            if len(tail) == 4 and all(v is not None for v in tail) and sum(tail):
                snap[target_key] = market_cap_yi / sum(tail)

    def get_financial_history(
        self,
        code: str,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict]:
        """Zhitu backup single-quarter series (same contract as the zzshare
        primary). Window filters on ``report_date``; no window → last 12
        periods (spec §3.2)."""
        recs = self._get_financial_series(code)
        s = self._fin_date(start_date)
        e = self._fin_date(end_date)
        if s or e:
            return [
                r
                for r in recs
                if (not s or r["report_date"] >= s) and (not e or r["report_date"] <= e)
            ]
        return recs[-12:] if len(recs) > 12 else recs

    def _get_financial_series(self, code: str) -> list[dict]:
        """One upstream call + §2.2 pipeline. ``_fetch_json`` already maps
        any failure (network / BJ 404 / token missing) to ``None`` → the
        series degrades to ``[]`` and the failover semantics stay honest."""
        code = normalize_stock_code(code)
        data = self._fetch_json(
            f"/hs/fin/income/{code}",
            op_label=f"financial income {code}",
        )
        return self._build_single_quarter_series(data)
