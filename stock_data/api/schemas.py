"""
Pydantic schemas for API request/response models.
"""

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, model_serializer, model_validator


class _UpstreamSanitizedModel(BaseModel):
    """Mixin: pydantic v2 strict-input handling for upstream data.

    EastMoneyFetcher / CninfoFetcher sometimes emit ``None`` for fields
    that the schema declares as non-Optional ``str`` / ``float``, and
    ``""`` for fields declared as ``float | None``. Pydantic v2 raises
    ``ValidationError`` on these. The pre-validator below normalizes the
    raw dict before field validation runs, so the schema's stated
    defaults (``str = ""``, ``float = 0``, ``float | None = None``) are
    honored in JSON output. The API contract (non-null fields stay
    non-null; Optional fields may be null) is preserved.

    Only affects three response models whose upstream data is known to
    emit these quirks (DividendRecord, ReportRecord, AnnouncementRecord).
    Other models continue to validate strictly.
    """

    @model_validator(mode="before")
    @classmethod
    def _sanitize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for field_name, field_info in cls.model_fields.items():
            if field_name not in data:
                continue
            value = data[field_name]
            if value is None:
                # None for a field with a non-None default → use that default.
                # (Field with default None is Optional — leave as None.)
                if field_info.default is not None:
                    data[field_name] = field_info.default
            elif value == "" and field_info.default is None:
                # Empty string for an Optional field → None. (pydantic v2
                # cannot parse "" as float; cninfo also sometimes emits ""
                # where None was meant.)
                data[field_name] = None
        return data


class StockQuote(BaseModel):
    """Stock realtime quote response.

    Top-level response (``/stocks/{code}/quote``, agent batch profile)
    emits ``code`` / ``name`` / ``source`` as the response's only
    identifiers. Nested response (``/stocks?include_quote=true`` →
    ``StockInfo.quote``) drops them, since the outer ``StockInfo``
    envelope already carries the same values — see ``_nested`` below
    and the ``nested=`` param on ``from_unified_quote``.
    """

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    source: str = Field(default="", description="Data source")
    current_price: float = Field(default=0.0, description="Current price")
    change_amount: float | None = Field(default=None, description="Price change amount")
    change_pct: float | None = Field(default=None, description="Price change percent")
    open: float | None = Field(default=None, description="Opening price")
    high: float | None = Field(default=None, description="Highest price")
    low: float | None = Field(default=None, description="Lowest price")
    prev_close: float | None = Field(default=None, description="Previous close price")
    volume: int | None = Field(default=None, description="Trading volume (股/shares)")
    volume_unit: str = Field(
        default="share", description="Volume unit. Always 'share' (股) per spec §3.4."
    )
    amount: float | None = Field(default=None, description="Trading amount")
    # Valuation metrics (from Tencent财经)
    pe_ttm: float | None = Field(default=None, description="PE(TTM)")
    pe_static: float | None = Field(default=None, description="PE(静)")
    pb: float | None = Field(default=None, description="PB (市净率)")
    mcap_yi: float | None = Field(default=None, description="Total market cap (亿元)")
    float_mcap_yi: float | None = Field(default=None, description="Float market cap (亿元)")
    turnover_pct: float | None = Field(default=None, description="Turnover rate (%)")
    amplitude_pct: float | None = Field(default=None, description="Amplitude (%)")
    limit_up: float | None = Field(default=None, description="Limit up price (涨停价)")
    limit_down: float | None = Field(default=None, description="Limit down price (跌停价)")
    volume_ratio: float | None = Field(default=None, description="Volume ratio (量比)")

    # Internal flag — NOT serialized. When True, ``_serialize`` drops
    # ``code`` / ``name`` / ``source`` because the outer envelope already
    # carries them. Set via ``from_unified_quote(..., nested=True)`` or
    # directly on the instance when building nested quotes.
    _nested: bool = PrivateAttr(default=False)

    @model_serializer
    def _serialize(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "current_price": self.current_price,
            "change_amount": self.change_amount,
            "change_pct": self.change_pct,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "prev_close": self.prev_close,
            "volume": self.volume,
            "volume_unit": self.volume_unit,
            "amount": self.amount,
            "pe_ttm": self.pe_ttm,
            "pe_static": self.pe_static,
            "pb": self.pb,
            "mcap_yi": self.mcap_yi,
            "float_mcap_yi": self.float_mcap_yi,
            "turnover_pct": self.turnover_pct,
            "amplitude_pct": self.amplitude_pct,
            "limit_up": self.limit_up,
            "limit_down": self.limit_down,
            "volume_ratio": self.volume_ratio,
        }
        # Top-level responses must include the identifiers; nested
        # responses drop them (outer StockInfo already carries them).
        if not self._nested:
            data["code"] = self.code
            data["name"] = self.name
            data["source"] = self.source
        return data

    @classmethod
    def from_unified_quote(
        cls, q: Any, name_fallback: str = "", nested: bool = False
    ) -> "StockQuote":
        """Build a StockQuote from a UnifiedRealtimeQuote dataclass.

        Single source of truth for the manager-layer → API-layer field
        mapping. Reused by both ``/stocks/{code}/quote`` and the agent
        batch-profile ``quote`` aspect so the two endpoints cannot drift.

        ``name_fallback`` is used when ``q.name`` is empty — typically the
        stock_list lookup for ``/stocks/{code}/quote``. Agent callers pass
        no fallback (default ``""``) so a missing upstream name becomes
        empty rather than triggering a stock_list hit per quote.

        ``nested=True`` drops ``code`` / ``name`` / ``source`` from the
        serialized JSON (outer envelope carries them). Use this when the
        quote is embedded inside a parent response like ``StockInfo``.

        Unit conversions:
        - ``total_mv`` / ``circ_mv`` (元) → ``mcap_yi`` / ``float_mcap_yi`` (亿元) by /1e8.
        - Drops ``pe_static`` (UnifiedRealtimeQuote only carries the
          single ``pe_ratio``; v1 has always emitted ``pe_ttm`` only).
        - Forwards ``limit_up`` / ``limit_down`` verbatim (Z)
          (2026-07-30 — previously hardcoded None because the unified
          type did not carry the fields; ZzshareFetcher.rt_k and
          TencentFetcher field 47/48 are the upstream sources).

        ``amplitude_pct`` fallback: if upstream didn't carry
        ``amplitude`` but ``high`` / ``low`` / ``pre_close`` are all
        available, compute ``(high - low) / pre_close * 100`` (same
        formula YfinanceFetcher uses, ``yfinance_fetcher.py:251``).
        """
        src = q.source.value if hasattr(q.source, "value") else str(q.source or "")

        def _yi(v):
            return None if v is None else v / 1e8

        # amplitude fallback (only when upstream omitted it)
        amplitude = q.amplitude
        if amplitude is None and q.high is not None and q.low is not None and q.pre_close:
            amplitude = (q.high - q.low) / q.pre_close * 100

        obj = cls(
            code=q.code,
            name=q.name or name_fallback,
            source=src,
            current_price=q.price or 0.0,
            change_amount=q.change_amount,
            change_pct=q.change_pct,
            open=q.open_price,
            high=q.high,
            low=q.low,
            prev_close=q.pre_close,
            volume=q.volume,
            volume_unit=q.volume_unit or "share",
            amount=q.amount,
            pe_ttm=q.pe_ratio,
            pe_static=None,
            pb=q.pb_ratio,
            mcap_yi=_yi(q.total_mv),
            float_mcap_yi=_yi(q.circ_mv),
            turnover_pct=q.turnover_rate,
            amplitude_pct=amplitude,
            limit_up=q.limit_up,
            limit_down=q.limit_down,
            volume_ratio=q.volume_ratio,
        )
        obj._nested = nested
        return obj


class KLineData(BaseModel):
    """Single K-line data point.

    The ``indicators`` field is conditionally serialized: it is omitted
    from the JSON response entirely when its value is None / empty. This
    keeps the response clean when the caller did not pass
    ``?indicators=...``. The ``amount`` and ``change_pct`` fields
    keep their "null when missing" semantics (always present, possibly
    null).
    """

    date: str = Field(description="Date")
    # Per-bar frequency tag. Mirrors the request's `?frequency=` so each
    # row self-identifies its timeframe (the top-level `period` field
    # on the response is also a tag, but per-row tagging gives a
    # defense-in-depth check the bar's data matches the request's
    # intent — a mismatch means the fetcher hit the wrong upstream
    # segment, which would otherwise be invisible at the row level).
    # Populated by the route layer from `row.get("frequency")` (set
    # by the fetcher) or the request's `frequency` parameter (fallback
    # for fetchers that don't tag their rows yet).
    # Date format depends on frequency: YYYY-MM-DD for d/w/m,
    # YYYY-MM-DD HH:MM for 1m/5m/15m/30m/60m.
    frequency: Literal["d", "w", "m", "1m", "5m", "15m", "30m", "60m"] | None = Field(
        default=None,
        description="Per-bar frequency tag. Same as the request's `?frequency=`. "
        "Use this to verify each bar's timeframe matches the requested "
        "frequency (defense against wrong-upstream-segment bugs).",
    )
    open: float = Field(description="Opening price")
    high: float = Field(description="Highest price")
    low: float = Field(description="Lowest price")
    close: float = Field(description="Closing price")
    volume: int = Field(description="Volume (in shares / 股; invariant per spec §3.4)")
    volume_unit: Literal["share"] = Field(
        default="share",
        description="Volume unit. Always 'share' (股) — invariant enforced by fetcher "
        "normalization per spec §3.4.",
    )
    amount: float | None = Field(default=None, description="Amount")
    change_pct: float | None = Field(default=None, description="Change percent")
    # Per-bar indicator values. Populated only when the request
    # supplies `?indicators=...` (or a JSON body with `indicators`).
    # Keys are indicator-prefixed (e.g. ma5, macd_dif, kdj_k, boll_upper).
    # Each value is the float value at this bar or null if the
    # indicator is not yet defined at this bar. Default None so the
    # model_serializer below can drop the key entirely.
    indicators: dict[str, float | None] | None = Field(
        default=None,
        description="Per-bar technical indicator values keyed by `<indicator>_<field>`",
    )

    @model_serializer
    def _serialize(self) -> dict[str, Any]:
        # Always-present core + nullable-but-always-serialized fields.
        data: dict[str, Any] = {
            "date": self.date,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "volume_unit": self.volume_unit,
            "amount": self.amount,
            "change_pct": self.change_pct,
        }
        # Per-bar frequency tag: only emit when populated. The route
        # layer falls back to the request's `?frequency=` for fetchers
        # that don't tag their rows, so by the time we reach the
        # serializer this should always be set. We still guard with
        # `is not None` to keep the serializer's "drop optional
        # fields" contract consistent with `indicators` below —
        # clients that don't care about the per-bar tag won't see it.
        if self.frequency is not None:
            data["frequency"] = self.frequency
        # indicators: only emit when populated. None / empty means the
        # caller didn't ask for them — drop the key from the response.
        if self.indicators:
            data["indicators"] = self.indicators
        return data


class StockHistoryResponse(BaseModel):
    """Stock historical K-line response."""

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    period: str = Field(default="daily", description="K-line period")
    data: list[KLineData] = Field(default_factory=list, description="K-line data points")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. tushare, akshare) 或 'persistence'",
    )


class ErrorResponse(BaseModel):
    """Error response."""

    error: str = Field(description="Error code")
    message: str = Field(description="Error message")


class IndicatorCatalogEntry(BaseModel):
    """One entry in the /indicators/catalog response."""

    key: str = Field(description="Indicator identifier (e.g. macd, kdj)")
    input_shape: str = Field(description="Required input shape: 'closes' or 'ohlcv'")
    default_options: dict[str, Any] = Field(
        default_factory=dict,
        description="Default options for this indicator",
    )
    output_columns: list[str] = Field(
        default_factory=list,
        description="Dict keys this indicator produces (e.g. ['macd_dif', 'macd_dea', 'macd_hist'])",
    )
    default_lookback: int = Field(
        default=0,
        description="Number of historical bars required to fully warm up the indicator with defaults",
    )


class IndicatorCatalogResponse(BaseModel):
    """Response for /indicators/catalog."""

    indicators: list[IndicatorCatalogEntry] = Field(
        default_factory=list, description="Available technical indicators"
    )


class SourceHealth(BaseModel):
    """Individual source health status."""

    name: str = Field(description="Fetcher name")
    state: str = Field(description="Circuit breaker state: closed/open/half_open")
    available: bool = Field(description="Whether the source can be called")
    last_success_time: float | None = Field(
        default=None, description="Unix timestamp of last successful call"
    )
    last_failure_time: float | None = Field(
        default=None, description="Unix timestamp of last failure"
    )
    failure_count: int = Field(default=0, description="Consecutive failure count")
    # Set when the fetcher wasn't registered at startup (is_available()==False).
    # Logic-driven message from `fetcher.unavailable_reason()` — e.g.
    # "TUSHARE_TOKEN not set" or "ZHITU_TOKEN not set". Surfaces blind spots
    # so operators can tell missing-config from a runtime outage.
    unavailable_reason: str | None = Field(
        default=None,
        description="Why this fetcher is unavailable (env var / SDK missing). None when registered.",
    )


class HealthResponse(BaseModel):
    """Health check response."""

    status: str = Field(default="ok", description="Service status: ok/degraded/unhealthy")
    version: str = Field(default="0.1.0", description="Server version")
    sources: list[SourceHealth] | None = Field(
        default=None, description="Per-source health details (only when details=true)"
    )


class IndexInfo(BaseModel):
    """Index information response."""

    code: str = Field(description="Index code (e.g., 000300, SPX, HSI)")
    name: str = Field(description="Index name (e.g., 沪深300, S&P 500)")
    market: str = Field(description="Market type: csi/hk/us")


class StockInfo(BaseModel):
    """Stock list entry. `quote` populated when request includes
    ?include_quote=true; null otherwise. `source` identifies the origin
    fetcher (or "persistence" for DB hits)."""

    code: str = Field(description="Stock code (e.g., 600519, AAPL, HK00700)")
    name: str = Field(description="Stock name")
    market: str = Field(description="Market type: csi/hk/us")
    exchange: str | None = Field(
        default=None,
        description="Exchange code (SH/SZ/BJ) when known; null otherwise.",
    )
    quote: StockQuote | None = Field(
        default=None,
        description=(
            "Realtime quote snapshot. Populated only when ?include_quote=true; "
            "null otherwise. quote.source identifies which fetcher served it."
        ),
    )
    source: str = Field(
        default="",
        description=(
            "Origin of this list entry's data. For include_quote=true: the "
            "fetcher that served the realtime quote (akshare/zzshare). "
            "For include_quote=false: the source of the metadata "
            "(akshare/zzshare/persistence)."
        ),
    )


class TradeCalendarResponse(BaseModel):
    """Trade calendar response."""

    trade_dates: list[str] = Field(description="List of trade dates (YYYY-MM-DD), sorted ascending")
    latest_date: str | None = Field(description="Latest trade date in the calendar")
    total: int = Field(description="Total number of trade dates")


class IntradayData(BaseModel):
    """Single intraday minute-level data point."""

    time: str = Field(description="Time (HH:MM:SS)")
    open: float = Field(description="Opening price")
    high: float = Field(description="Highest price")
    low: float = Field(description="Lowest price")
    close: float = Field(description="Closing price")
    volume: int = Field(description="Volume (in shares / 股; invariant per spec §3.4)")
    volume_unit: Literal["share"] = Field(
        default="share",
        description="Volume unit. Always 'share' (股) — invariant enforced by fetcher "
        "normalization per spec §3.4.",
    )
    amount: float | None = Field(default=None, description="Amount")


class IntradayResponse(BaseModel):
    """Intraday minute-level data response."""

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    period: str = Field(description="Minute period (1m/5m/15m/30m/60m)")
    adjust: str = Field(default="", description="Adjustment type")
    date: str = Field(description="Trade date (YYYY-MM-DD)")
    data: list[IntradayData] = Field(default_factory=list, description="Minute-level data points")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. tushare, akshare) 或 'persistence'",
    )


class BoardInfo(BaseModel):
    """Board information."""

    code: str = Field(description="Board code (e.g., BK1048)")
    name: str = Field(description="Board name (e.g., 互联网服务)")
    type: str | None = Field(
        default=None,
        description=(
            "Board type (concept/industry/index/special). Always populated "
            "by the route layer (both fresh fetcher rows and cache-hit rows "
            "tag every board with its type). Required for the all-types "
            "response (``GET /boards?source=...`` without ``type=``) so "
            "callers can split the result by type."
        ),
    )
    price: float | None = Field(
        default=None, description="Latest price (requires include_quote=True)"
    )
    change_pct: float | None = Field(
        default=None, description="Change percent (requires include_quote=True)"
    )
    change_amount: float | None = Field(
        default=None, description="Change amount (requires include_quote=True)"
    )
    volume: int | None = Field(default=None, description="Volume (requires include_quote=True)")
    amount: float | None = Field(default=None, description="Amount (requires include_quote=True)")
    amount_unit: str | None = Field(
        default=None,
        description=(
            "Unit of `amount`. Always 'yi' (亿元) on the board-list path — "
            "zzshare's native 元 is converted at its fetcher boundary, THS's "
            "is 亿元 to begin with. `None` means the row carries no `amount` "
            "(include_quote=false). Mirrors KLineData.volume_unit; clients "
            "should read it rather than assume a scale."
        ),
    )
    turnover_pct: float | None = Field(
        default=None, description="Turnover rate (requires include_quote=True)"
    )
    total_mv: float | None = Field(
        default=None, description="Total market value (requires include_quote=True)"
    )
    net_inflow: float | None = Field(
        default=None,
        description=(
            "Net inflow (资金净流入) in 亿元 (CNY 100M units). "
            "Industry rank table only; None for sources/types that don't expose it."
        ),
    )
    up_count: int | None = Field(
        default=None, description="Number of rising stocks (requires include_quote=True)"
    )
    down_count: int | None = Field(
        default=None, description="Number of falling stocks (requires include_quote=True)"
    )
    leading_stock: str | None = Field(
        default=None, description="Leading stock name (requires include_quote=True)"
    )
    leading_stock_price: float | None = Field(
        default=None,
        description=(
            "Leading stock's latest price in CNY. "
            "Industry rank table only; None when upstream doesn't expose it."
        ),
    )
    leading_stock_pct: float | None = Field(
        default=None, description="Leading stock change percent (requires include_quote=True)"
    )


class BoardStockInfo(BaseModel):
    """Stock in a board, optionally with quote data."""

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    price: float | None = Field(default=None, description="Current price")
    # === 2026-07-30 新增 (4 fields, align with StockQuote; populated from
    # /stocks quote cache for suffix rows; THS top-50 rows stay None —
    # THS 14 columns don't include them) ===
    open: float | None = Field(default=None, description="Open price")
    high: float | None = Field(default=None, description="High price")
    low: float | None = Field(default=None, description="Low price")
    prev_close: float | None = Field(default=None, description="Previous close")
    change_pct: float | None = Field(default=None, description="Change percent")
    change_amount: float | None = Field(default=None, description="Change amount (元)")
    volume: int | None = Field(
        default=None, description="Volume (shares; only populated when upstream exposes it)"
    )
    amount: float | None = Field(default=None, description="Trading amount (元)")
    turnover_pct: float | None = Field(default=None, description="Turnover rate (%)")
    # === 2026-07-13 新增 (THS /field/<code> 14 列全部暴露) ===
    change_speed: float | None = Field(default=None, description="涨速(%) — THS upstream column 6")
    volume_ratio: float | None = Field(default=None, description="量比 — THS upstream column 8")
    # 2026-07-30: renamed from `amplitude` to `amplitude_pct` to align with
    # StockQuote.amplitude_pct. Route layer reads s.get("amplitude") from
    # fetcher dicts (THS upstream key, unchanged) and writes into
    # amplitude_pct. No Pydantic alias (breaking change is explicit).
    amplitude_pct: float | None = Field(
        default=None, description="振幅(%) — THS upstream column 9 / fallback (h-l)/prev_close*100"
    )
    free_float_shares: int | None = Field(
        default=None, description="流通股(股) — THS upstream column 11 parsed from 'N.NN亿'"
    )
    float_market_cap: float | None = Field(
        default=None, description="流通市值(元) — THS upstream column 12"
    )
    pe_ratio: float | None = Field(default=None, description="市盈率 — THS upstream column 13")


class BoardListResponse(BaseModel):
    """Response for board list endpoint."""

    data: list[BoardInfo] = Field(default_factory=list, description="List of boards")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 或 'persistence'",
    )


class BoardStocksResponse(BaseModel):
    """Response for board stocks endpoint."""

    board: BoardInfo = Field(description="Board info")
    stocks: list[BoardStockInfo] = Field(default_factory=list, description="Stocks in the board")
    query_source: str = Field(default="eastmoney", description="用户请求时传入的 source 参数")
    data_source: str = Field(default="", description="实际数据来源 fetcher 名 或 'persistence'")
    # 成分股实际 upstream (post-2026-07-10 optimization).
    # 总是填充 (P4): 主要 fetcher 链 = 'ths' / 'zzshare' / 'eastmoney' / 'zhitu'.
    # 当 query_source == effective_source 时未触发 fallback; 不同时表示
    # source='ths' + include_quote=False 路径内部 fallback 到 ZZSHARE.
    # 自 2026-07-21 起 F10 全量页胜出时也归一到 'ths' (不再单独暴露 ths-f10).
    effective_source: str | None = Field(
        default=None,
        description=(
            "实际服务本响应的 fetcher 名称 (ths / zzshare / eastmoney / zhitu). "
            "路由层总是填充——None 只在直构造 Pydantic 模型 (如 schema 测试) 不传参时出现. "
            "区别于 query_source 即可判 fallback: "
            "query_source='ths' 且 effective_source='zzshare' 表示走 ZZSHARE fallback; "
            "query_source='ths' 且 effective_source='ths' 表示 F10 全量或 THS AJAX 直胜出. "
            "缓存命中时该字段固定为 'ths' (因为 stock_board_membership 表不存 per-row origin 列); "
            "需要暴露真实 upstream 时传 ?refresh=true."
        ),
    )
    # Realtime quote block metadata (only meaningful when include_quote=true).
    # Pre-2026-07-10 the realtime failure path was silent (board.price=null
    # + debug log); post-2026-07-10 these fields give the client an explicit
    # signal so they can distinguish "no quote requested" / "quote succeeded"
    # / "source doesn't support quote" / "upstream failed".
    quote_source: str | None = Field(
        default=None,
        description=(
            "板块实时行情数据来源 (ths / null). 与 query_source 解耦: "
            "成分股走 query_source, 但实时行情目前仅 ths 实现. None 表示未请求或未拉到."
        ),
    )
    quote_error: str | None = Field(
        default=None,
        description=(
            "实时行情失败原因: 'unsupported' (source 不实现 get_board_realtime) / "
            "'board_type_unresolved' (持久化层无 board_type 数据) / "
            "'upstream_failed: <reason>' (上游异常) / null (成功或未请求)."
        ),
    )
    # === 2026-07-13 新增 (top_n / sort echo) ===
    # These five fields echo the request's sort/top_n parameters and the
    # helper's heuristic outcome back to the client, so callers can
    # distinguish "no sort applied" / "sort applied without truncation" /
    # "sort applied + truncated to top_n + remaining filled from zzshare".
    quote_truncated: bool | None = Field(
        default=None,
        description=(
            "True when the board's full member count exceeded top_n and "
            "the remaining stocks were filled in from ZZSHARE without "
            "quote fields. None when the caller did not request sorting."
        ),
    )
    quote_top_n: int | None = Field(
        default=None,
        description=(
            "Echo of the request's top_n value (1-50). None when the "
            "caller did not request sorting (defaults used)."
        ),
    )
    quote_sort_by: str | None = Field(
        default=None,
        description=(
            "Echo of the request's sort_by literal. None when the caller did not request sorting."
        ),
    )
    quote_sort_order: str | None = Field(
        default=None,
        description=(
            "Echo of the request's sort_order literal ('asc' or 'desc'). "
            "None when the caller did not request sorting."
        ),
    )
    quote_total_in_board: int | None = Field(
        default=None,
        description=(
            "Total number of stocks in the board. Always populated on "
            "include_quote=true (server does a ZZSHARE fill-in to discover "
            "the true board size). May be None on include_quote=false cold "
            "cache; populated with cached count when cache has rows."
        ),
    )


class BoardQuoteResponse(BaseModel):
    """Response for board realtime quote endpoint (`/boards/{board_code}/quote`)."""

    code: str = Field(description="Board platecode (e.g. 885595)")
    board_name: str = Field(default="", description="Board name")
    source: str = Field(
        default="",
        description=(
            "实际数据来源 fetcher 实现名 (当前仅 ths). 这是 fetcher 的实现身份, "
            "不是用户可选参数 — /boards/{code}/quote 路由不接受 ?source= 查询参数, "
            "因为只有 ThsFetcher 实现了 get_board_realtime. 当其他 fetcher "
            "实现该方法后, 此字段会反映实际被调用的 fetcher 名."
        ),
    )
    price: float | None = Field(default=None, description="板块指数/现价 (指数点)")
    change_pct: float | None = Field(default=None, description="涨跌幅 (%)")
    change_amount: float | None = Field(default=None, description="涨跌额 (指数点)")
    open: float | None = Field(default=None, description="今开 (指数点)")
    high: float | None = Field(default=None, description="最高 (指数点)")
    low: float | None = Field(default=None, description="最低 (指数点)")
    prev_close: float | None = Field(default=None, description="昨收 (指数点)")
    volume: int | None = Field(
        default=None,
        description=(
            "成交量 (万手, 整数). 上游 (q.10jqka 概念详情页) 返回的是浮点字符串 "
            "(如 '15343.80'), fetcher 用 safe_int 截断为 int — 精度损失约 0.005% "
            "(约 80,000 股 / 1.5 亿手). 下游消费者如需小数精度应直接调用 fetcher "
            "层 (Stage 2: /control/fetcher-test) 或在 route 层把字段类型升级为 float."
        ),
    )
    amount: float | None = Field(default=None, description="成交额 (元)")
    net_inflow: float | None = Field(default=None, description="资金净流入 (亿元)")
    up_count: int | None = Field(default=None, description="上涨家数")
    down_count: int | None = Field(default=None, description="下跌家数")
    rank: str | None = Field(default=None, description="涨幅排名 (e.g. '229/389')")


class BoardKlineResponse(BaseModel):
    """Response for board K-line endpoint (`/boards/{board_code}/history`)."""

    code: str = Field(description="Board code (source-specific; echoed verbatim)")
    board_name: str = Field(default="", description="Board name (best-effort lookup; may be empty)")
    period: str = Field(
        default="daily",
        description=(
            "K-line period: 'daily'/'weekly'/'monthly' or '5m'/'15m'/'30m'/'60m'. "
            "Source-dependent — zzshare and ths are daily-only."
        ),
    )
    data: list[KLineData] = Field(default_factory=list, description="K-line data points")
    source: str = Field(
        default="",
        description=(
            "Data source fetcher name — one of 'EastMoneyFetcher', 'ZzshareFetcher', 'ThsFetcher'"
        ),
    )


# ────────────────────────────────────────────────────────────────────────
# Board F10 page sections (added 2026-07-20 per spec §3.5.2 / §3.5.3).
# Both endpoints source-routed to ``source='ths'`` (THS-only v1).
# ────────────────────────────────────────────────────────────────────────


class BoardNewsItem(BaseModel):
    """A single news item from a board's THS timeline news feed."""

    title: str = Field(description="News title (Chinese)")
    url: str = Field(description="Absolute URL to the article on news.10jqka.com.cn")
    publish_date: str = Field(
        default="",
        description="Publish date in 'YYYY-MM-DD' format (from upstream publishTime epoch; '' when missing)",
    )
    publish_time: str = Field(
        default="",
        description=(
            "Full publish timestamp 'YYYY-MM-DD HH:MM:SS' (derived from the upstream "
            "publishTime epoch; '' when missing). Carries the same date as "
            "publish_date, which is its date prefix."
        ),
    )
    summary: str = Field(
        default="",
        description="Optional one-line preview text from the upstream card; '' when upstream has no preview",
    )
    source_domain: str = Field(
        default="news.10jqka.com.cn",
        description="Source domain of the news URL",
    )


class BoardNewsResponse(BaseModel):
    """Response for /boards/{board_code}/news (THS 板块新闻 timeline feed)."""

    code: str = Field(description="Board code echoed back")
    source: str = Field(default="ths", description="Source label (THS-only v1)")
    total: int = Field(description="Number of items in `data`")
    data: list[BoardNewsItem] = Field(default_factory=list, description="News items")


class BoardSurgeItem(BaseModel):
    """A single 炒作周期 entry from a board's THS F10 surges section."""

    date: str = Field(description="Date label (typically YYYY-MM-DD)")
    board_change_pct: float | None = Field(
        default=None,
        description="Board index change percent for the cycle (positive=up, negative=down)",
    )
    sh_change_pct: float | None = Field(
        default=None,
        description="Shanghai composite change percent for the same cycle",
    )
    limit_up_count: int = Field(
        default=0,
        description="Count of stocks that hit the 涨停 limit during this cycle",
    )
    limit_up_stocks: list[str] = Field(
        default_factory=list,
        description="Six-digit stock codes that hit the 涨停 limit during this cycle",
    )
    up_count: int | None = Field(
        default=None,
        description="Count of up-movers on the cycle day (F10 doesn't expose; reserved for future)",
    )
    down_count: int | None = Field(
        default=None,
        description="Count of down-movers on the cycle day (F10 doesn't expose; reserved for future)",
    )


class BoardSurgesResponse(BaseModel):
    """Response for /boards/{board_code}/surges (THS F10 板块炒作周期)."""

    code: str = Field(description="Board code echoed back")
    source: str = Field(default="ths", description="Source label (THS-only v1)")
    total: int = Field(description="Number of items in `data`")
    data: list[BoardSurgeItem] = Field(default_factory=list, description="Surge/cycle entries")


class StockBoardInfo(BaseModel):
    """A board that a stock belongs to."""

    code: str = Field(description="Board code (source-specific, e.g. 'sw_yx' for Zhitu)")
    name: str = Field(description="Board full name (e.g. 'A股-申万行业-银行')")
    type: str = Field(description="Board type: concept / industry / index / special")
    subtype: str = Field(
        default="",
        description="Source-specific subtype (e.g. '申万行业' for Zhitu, 'concept' for EastMoney)",
    )
    source: str = Field(
        description="eastmoney / zhitu / zzshare — which source provided this entry. "
        "Always present after endpoint merge (was implicit before).",
    )
    # Per-board quote / 解析 enrichment (added 2026-08-30).
    # Sourced live from THS upstream ``basic.10jqka.com.cn/fuyao/f10_stock_index/concept/v1/stock_concept_list``
    # via ``ThsFetcher.get_stock_boards`` (with ``simple`` omitted so the
    # upstream quote envelope is preserved). The live enrichment runs
    # whenever ``ths`` is in the requested source list; see
    # ``api/routes/boards.py::get_stock_boards``. Naming is aligned with
    # ``BoardQuoteResponse`` for the 3 shared quote fields, so consumers
    # reading both surfaces can use the same key names.
    # Non-THS sources (eastmoney / zhitu) do not populate these — the
    # route leaves them ``None`` instead of synthesising zeros.
    change_pct: float | None = Field(
        default=None,
        description="板块涨跌幅 (%). THS 上游字段 price_change_ratio_pct.",
    )
    up_count: int | None = Field(
        default=None,
        description="上涨家数. 对齐 BoardQuoteResponse.up_count. THS 上游字段 rise_cnt.",
    )
    down_count: int | None = Field(
        default=None,
        description="下跌家数. 对齐 BoardQuoteResponse.down_count. THS 上游字段 fall_cnt.",
    )
    limit_up_count: int | None = Field(
        default=None,
        description=(
            "涨停家数. THS 上游字段 up_down_limit_up_num; 上游对 0 有时写 null "
            '有时写 "0"，本字段统一归 0（null 行真值经当日涨停池交叉验证全为 0）. '
            "仅当该板块不在上游 payload 内（如行业板块）时才是 null = 无数据."
        ),
    )
    limit_down_count: int | None = Field(
        default=None,
        description=(
            "跌停家数. THS 上游字段 up_down_limit_down_num; 与 limit_up_count 同理，"
            "上游 null 归 0；不在 payload 内时才是 null = 无数据."
        ),
    )
    explain: str | None = Field(
        default=None,
        description='概念解析文本 (e.g. "2022年8月23日公司互动回复：..."). THS 上游字段 explain.',
    )
    relevance: int | None = Field(
        default=None,
        description=(
            "关联度标签. 2 = \"走势最相关\" (UI 上 '走势最相关' tag), 0 = 普通. "
            "THS 上游字段 weight."
        ),
    )


class StockBoardsResponse(BaseModel):
    """Unified response for /stocks/{stock_code}/boards endpoint."""

    code: str = Field(description="Stock code queried")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. 'zhitu'), 'persistence' on cache hit, "
        "'merged' when multiple sources were aggregated.",
    )
    data: list[StockBoardInfo] = Field(
        default_factory=list,
        description="Boards the stock belongs to. Each entry carries its source.",
    )
    cold_sources: list[str] = Field(
        default_factory=list,
        description="Sources with no membership data for this stock. "
        "Always present (empty list = all requested sources returned data).",
    )


class IndexQuote(BaseModel):
    """Index realtime quote response."""

    code: str = Field(description="Index code")
    name: str = Field(default="", description="Index name")
    source: str = Field(default="", description="Data source")
    current_price: float = Field(default=0.0, description="Current price")
    change_amount: float | None = Field(default=None, description="Price change amount")
    change_pct: float | None = Field(default=None, description="Price change percent")
    open: float | None = Field(default=None, description="Opening price")
    high: float | None = Field(default=None, description="Highest price")
    low: float | None = Field(default=None, description="Lowest price")
    prev_close: float | None = Field(default=None, description="Previous close price")
    volume: int | None = Field(default=None, description="Trading volume (股/shares)")
    volume_unit: str = Field(
        default="share", description="Volume unit. Always 'share' (股) per spec §3.4."
    )
    amount: float | None = Field(default=None, description="Trading amount")
    update_time: str | None = Field(default=None, description="Update timestamp")


class IndexHistoryResponse(BaseModel):
    """Index historical K-line response."""

    code: str = Field(description="Index code")
    name: str = Field(default="", description="Index name")
    period: str = Field(default="daily", description="K-line period: daily/weekly/monthly")
    data: list[KLineData] = Field(default_factory=list, description="K-line data points")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. tushare, akshare) 或 'persistence'",
    )


class IndexIntradayResponse(BaseModel):
    """Index intraday minute-level data response."""

    code: str = Field(description="Index code")
    name: str = Field(default="", description="Index name")
    period: str = Field(description="Minute period (1m/5m/15m/30m/60m)")
    date: str = Field(description="Trade date (YYYY-MM-DD)")
    data: list[IntradayData] = Field(default_factory=list, description="Minute-level data points")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. tushare, akshare) 或 'persistence'",
    )


class ZTPoolStock(BaseModel):
    """Single stock in a ZT (涨跌停) pool."""

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    price: float | None = Field(default=None, description="Latest price")
    change_pct: float | None = Field(default=None, description="Change percent (%)")
    amount: float | None = Field(default=None, description="Trading amount (元)")
    circ_mv: float | None = Field(default=None, description="Circulating market value (元)")
    total_mv: float | None = Field(default=None, description="Total market value (元)")
    turnover_pct: float | None = Field(default=None, description="Turnover rate (%)")
    lb_count: int | None = Field(
        default=None, description="Consecutive limit-up count (涨停连板数) / 连续跌停次数"
    )
    first_seal_time: str | None = Field(default=None, description="First seal time (HH:mm:ss)")
    last_seal_time: str | None = Field(default=None, description="Last seal time (HH:mm:ss)")
    seal_amount: float | None = Field(
        default=None, description="Seal amount (封板资金/封单资金, 元)"
    )
    seal_count: int | None = Field(default=None, description="Seal break count (炸板次数)")
    zt_count: str | None = Field(default=None, description="Limit-up statistics (x天/y板)")


class ZTPoolResponse(BaseModel):
    """ZT (涨跌停) pool response."""

    date: str = Field(description="Pool date (YYYY-MM-DD)")
    type: str = Field(description="Pool type: zt (涨停) / dt (跌停) / zbgc (炸板)")
    total: int = Field(description="Total number of stocks in the pool")
    stocks: list[ZTPoolStock] = Field(
        default_factory=list, description="List of stocks in the pool"
    )
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 或 'persistence' (历史日期的池数据从 SQLite 读取)",
    )
    warning: str | None = Field(
        default=None,
        description=(
            "非空表示数据涉及交易时段（今天 + 是交易日 + 当前时间早于 16:00），"
            "涨跌停股池可能仍在变化，建议收盘（16:00 后）重新查询以获取稳定快照。"
            "历史日期或收盘后的当日数据该字段为 null。"
        ),
    )


# ----------------------------------------------------------------------------
# ZT (涨停原因) — 2026-09-03 新增
#
# Distinct from /zt-pools: 这份数据来自 zzshare 的 review_uplimit_reason
# 上游,作为 ``DataCapability.STOCK_ZT_REASON`` 的唯一 provider。字段集
# 缩减到 zzshare 上游真实暴露的列 (无 amount / total_mv / first_seal_time /
# seal_count — 这些都是 /zt-pools 走 akshare+zhitu 时有的字段, zzshare 的
# 涨停原因行本身没有)。新增 ``reason`` 字段承载上游文本质因。
#
# 涨跌停时间语义: zzshare ``up_limit_time`` 是**最后一次**封板时刻, 不是
# 第一次. 故 ``first_seal_time`` 不存在 / ``last_seal_time`` 承载 upstream
# up_limit_time. (see 2026-09-03 refactor 笔记)
# ----------------------------------------------------------------------------


class ZTReasonStock(BaseModel):
    """涨停个股 + 上游涨停原因 (zzshare review_uplimit_reason).

    Distinct from ZTPoolStock in field set: dropped the upstream-absent
    columns (amount / total_mv / seal_count / first_seal_time) and
    added the upstream ``reason`` field.
    """

    code: str = Field(description="Stock code")
    name: str = Field(default="", description="Stock name")
    price: float | None = Field(default=None, description="Current price")
    change_pct: float | None = Field(default=None, description="Change percent")
    circ_mv: float | None = Field(default=None, description="Float market cap (元)")
    turnover_rate: float | None = Field(
        default=None, description="Real turnover rate (%; upstream turnover_ration_real)"
    )
    lb_count: int | None = Field(default=None, description="Consecutive limit-up count (连板数)")
    last_seal_time: str | None = Field(
        default=None,
        description=(
            "Last seal time HH:MM:SS (from upstream up_limit_time — per 2026-09-03 "
            "refactor note, up_limit_time represents the LAST seal, not the first). "
            "first_seal_time is intentionally absent for this capability."
        ),
    )
    seal_amount: float | None = Field(
        default=None, description="Seal (封板) amount (元; fengdan_money)"
    )
    zt_count: str | None = Field(default=None, description="Limit-up stats (e.g. '首板' / '3连板')")
    reason: str | None = Field(
        default=None,
        description=(
            "涨停原因文本 (upstream ``reason`` field on review_uplimit_reason). "
            "Non-null iff zzshare exposed a reason row upstream."
        ),
    )


class ZTReasonResponse(BaseModel):
    """涨停原因响应 — ``GET /api/v1/zt-reasons``."""

    date: str = Field(description="Query date (YYYY-MM-DD)")
    type: str = Field(
        default="reason",
        description="Pool type discriminator: 'reason' for /zt-reasons (vs zt/dt/zbgc on /zt-pools)",
    )
    total: int = Field(description="Total number of stocks with a reason row")
    stocks: list[ZTReasonStock] = Field(
        default_factory=list, description="List of stocks with their reason"
    )
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (此端点固定为 'zzshare' — 是 STOCK_ZT_REASON 唯一 provider)",
    )


class DragonTigerSeat(BaseModel):
    """龙虎榜席位"""

    name: str = Field(default="", description="营业部名称")
    buy_wan: float = Field(default=0, description="买入金额(万元)")
    sell_wan: float = Field(default=0, description="卖出金额(万元)")
    net_wan: float = Field(default=0, description="净买入(万元)")


class DragonTigerInstitution(BaseModel):
    """机构买卖统计"""

    buy_wan: float = Field(default=0, description="机构买入(万元)")
    sell_wan: float = Field(default=0, description="机构卖出(万元)")
    net_wan: float = Field(default=0, description="机构净买入(万元)")


class DragonTigerRecord(BaseModel):
    """上榜记录"""

    date: str = Field(default="", description="上榜日期")
    reason: str = Field(default="", description="上榜原因")
    net_buy_wan: float = Field(default=0, description="净买入(万元)")
    turnover_pct: float = Field(default=0, description="换手率(%)")


class DragonTigerResponse(BaseModel):
    """个股龙虎榜响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    records: list[DragonTigerRecord] = Field(default_factory=list)
    seats: dict[str, list[DragonTigerSeat]] = Field(default_factory=dict)
    institution: DragonTigerInstitution = Field(default_factory=DragonTigerInstitution)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class DailyDragonTigerStock(BaseModel):
    """全市场龙虎榜个股"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    reason: str = Field(default="", description="上榜原因")
    close: float | None = Field(
        default=None,
        description="收盘价(元);上游无此字段时为 null (e.g. zzshare lhb_list)",
    )
    change_pct: float = Field(default=0, description="涨跌幅(%)")
    net_buy_wan: float = Field(default=0, description="净买入(万元)")
    buy_wan: float | None = Field(
        default=None,
        description="买入金额(万元);上游未拆分 buy/sell 时为 null (e.g. zzshare lhb_list 仅返回净买入 buy_in)",
    )
    sell_wan: float | None = Field(
        default=None,
        description="卖出金额(万元);上游未拆分 buy/sell 时为 null (e.g. zzshare lhb_list 仅返回净买入 buy_in)",
    )
    turnover_pct: float = Field(default=0, description="换手率(%)")


class DailyDragonTigerResponse(BaseModel):
    """全市场龙虎榜响应"""

    date: str = Field(description="交易日期")
    total: int = Field(default=0, description="上榜总数")
    stocks: list[DailyDragonTigerStock] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class MarginTradingRecord(BaseModel):
    """融资融券记录"""

    date: str = Field(default="", description="日期")
    rzye: float = Field(default=0, description="融资余额(元)")
    rzmre: float = Field(default=0, description="融资买入额(元)")
    rzche: float = Field(default=0, description="融资偿还额(元)")
    rqye: float = Field(default=0, description="融券余额(元)")
    rqmcl: float = Field(default=0, description="融券卖出量")
    rqchl: float = Field(default=0, description="融券偿还量")
    rzrqye: float = Field(default=0, description="融资融券余额合计(元)")


class MarginTradingResponse(BaseModel):
    """融资融券响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    records: list[MarginTradingRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class TickTrade(BaseModel):
    """一笔（3 秒快照聚合）逐笔成交（spec 2026-10-12）。"""

    time: str = Field(description="HH:MM:SS；全日升序；存在 15:00 后行（盘后固定价格交易）")
    price: float = Field(description="成交价（元）")
    volume: int = Field(description="成交量（股），与 KLineData.volume_unit=share 同口径")
    side: str = Field(description="成交方向: buy / sell / neutral（快照级外内盘归责，非委托级）")


class TickTradesResponse(BaseModel):
    """个股某交易日全日逐笔成交。

    三态语义不可混（spec §4.2）：``ok``+空 ticks 是停牌真事实；
    ``non_trading_day`` 是该日未开盘；``before_archive`` 是上游没存
    （unknown），绝非零成交。
    """

    stock_code: str = Field(description="裸 6 位代码")
    name: str | None = Field(default=None, description="股票名；stock_list 查不到时 null")
    date: str = Field(description="实际归属交易日 YYYY-MM-DD（缺省参数时为解析结果）")
    data_status: str = Field(description="ok | non_trading_day | before_archive")
    data_available_from: str | None = Field(
        default=None,
        description="仅 before_archive 时为上游归档起点 '2026-08-13'，否则 null",
    )
    finalized: bool | None = Field(
        default=None,
        description="ok 时: 历史日 true / 当天 leg false；闸门态 null",
    )
    volume_unit: str = Field(default="share")
    ticks: list[TickTrade] = Field(default_factory=list)
    source: str | None = Field(
        default=None,
        description="'ZhituFetcher'（实时拉取，含停牌空日）/ 'persistence'（历史 DB 命中）/ null（闸门态）",
    )


class BlockTradeRecord(BaseModel):
    """大宗交易记录"""

    date: str = Field(default="", description="交易日期")
    price: float = Field(default=0, description="成交价")
    close: float = Field(default=0, description="收盘价")
    premium_pct: float = Field(default=0, description="溢价率(%)")
    volume: float = Field(default=0, description="成交量(股)")
    amount: float = Field(default=0, description="成交额(元)")
    buyer: str = Field(default="", description="买方营业部")
    seller: str = Field(default="", description="卖方营业部")


class BlockTradeResponse(BaseModel):
    """大宗交易响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    records: list[BlockTradeRecord] = Field(default_factory=list)
    total: int = Field(default=0, description="记录总数")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class HolderNumRecord(BaseModel):
    """股东户数记录"""

    date: str = Field(default="", description="报告期")
    holder_num: int = Field(default=0, description="股东户数")
    change_num: int = Field(default=0, description="户数变化")
    change_ratio: float = Field(default=0, description="环比变化(%)")
    avg_shares: float = Field(default=0, description="户均持股")


class HolderNumResponse(BaseModel):
    """股东户数变化响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    records: list[HolderNumRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class DividendRecord(_UpstreamSanitizedModel):
    """分红送转记录"""

    date: str = Field(default="", description="除权除息日")
    bonus_rmb: float = Field(default=0, description="每股派息(税前)")
    transfer_ratio: float = Field(default=0, description="每10股转增")
    bonus_ratio: float = Field(default=0, description="每10股送股")
    plan: str = Field(default="", description="进度")


class DividendResponse(BaseModel):
    """分红送转响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    records: list[DividendRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


# ---------------------------------------------------------------------------
# 财务三端点 (spec docs/superpowers/specs/2026-10-08-stock-financial-data-design.md)
# 单位契约: *_yi=亿元, *_pct=百分数(89.48 即 89.48%), *_wan_shares=万股,
# EPS/每股=元, PE/PB/PS/PCF=倍数。null = 该源不提供或上游缺失, 永不 0 填充。
# 北交所(BJ)股票: financials / financials/history 全字段 null/空 (上游零覆盖);
# business-composition 覆盖 BJ。
# ---------------------------------------------------------------------------


class FinancialSnapshotResponse(BaseModel):
    """财务快照 — 最新报告期单季盈利 + 最新交易日估值"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    # 盈利块 (单季口径)
    report_date: str | None = Field(default=None, description="盈利数据基准报告期 YYYY-MM-DD")
    pub_date: str | None = Field(default=None, description="财报披露日 (防未来函数)")
    eps: float | None = Field(default=None, description="每股收益(元, 单季)")
    roe_pct: float | None = Field(
        default=None, description="净资产收益率(%, 单季; zhitu 备源为 null)"
    )
    gross_margin_pct: float | None = Field(default=None, description="毛利率(%)")
    net_margin_pct: float | None = Field(default=None, description="净利率(%)")
    total_revenue_yi: float | None = Field(default=None, description="营业总收入(亿元, 单季)")
    net_profit_attr_yi: float | None = Field(default=None, description="归母净利润(亿元, 单季)")
    deduct_net_profit_attr_yi: float | None = Field(
        default=None, description="扣非归母净利润(亿元, 单季)"
    )
    revenue_yoy_pct: float | None = Field(default=None, description="营收单季同比(%)")
    net_profit_yoy_pct: float | None = Field(default=None, description="归母净利单季同比(%)")
    revenue_qoq_pct: float | None = Field(default=None, description="营收单季环比(%)")
    net_profit_qoq_pct: float | None = Field(default=None, description="归母净利单季环比(%)")
    # 估值块 (日频快照; zhitu 备源整块 null)
    trade_date: str | None = Field(default=None, description="估值数据基准交易日 YYYY-MM-DD")
    pe_ttm: float | None = Field(default=None, description="市盈率 TTM")
    pe_lyr: float | None = Field(default=None, description="静态市盈率(上年报)")
    pb: float | None = Field(default=None, description="市净率")
    ps: float | None = Field(default=None, description="市销率")
    pcf: float | None = Field(default=None, description="市现率")
    market_cap_yi: float | None = Field(default=None, description="总市值(亿元)")
    float_market_cap_yi: float | None = Field(default=None, description="流通市值(亿元)")
    total_share_wan_shares: float | None = Field(default=None, description="总股本(万股)")
    float_share_wan_shares: float | None = Field(default=None, description="流通股本(万股)")
    turnover_ratio_pct: float | None = Field(default=None, description="换手率(%)")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名; '' = 空链(如北交所代码无财务覆盖)",
    )


class FinancialHistoryRecord(BaseModel):
    """单季财务记录 (basis=single_quarter)"""

    report_date: str = Field(default="", description="报告期 YYYY-MM-DD")
    pub_date: str | None = Field(default=None, description="财报披露日")
    total_revenue_yi: float | None = Field(default=None, description="营业总收入(亿元, 单季)")
    net_profit_yi: float | None = Field(default=None, description="净利润(亿元, 单季, 含少数股东)")
    net_profit_attr_yi: float | None = Field(default=None, description="归母净利润(亿元, 单季)")
    operating_profit_yi: float | None = Field(default=None, description="营业利润(亿元, 单季)")
    deduct_net_profit_attr_yi: float | None = Field(
        default=None, description="扣非归母净利润(亿元, 单季)"
    )
    eps: float | None = Field(default=None, description="每股收益(元, 单季)")
    roe_pct: float | None = Field(
        default=None, description="净资产收益率(%, 单季; zhitu 备源为 null)"
    )
    gross_margin_pct: float | None = Field(default=None, description="毛利率(%)")
    net_margin_pct: float | None = Field(default=None, description="净利率(%)")
    revenue_yoy_pct: float | None = Field(default=None, description="营收单季同比(%)")
    net_profit_yoy_pct: float | None = Field(default=None, description="归母净利单季同比(%)")
    revenue_qoq_pct: float | None = Field(default=None, description="营收单季环比(%)")
    net_profit_qoq_pct: float | None = Field(default=None, description="归母净利单季环比(%)")


class FinancialHistoryResponse(BaseModel):
    """财务历史序列响应 — 报告期升序"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    basis: str = Field(default="single_quarter", description="口径承诺: 两源均单季值")
    total: int = Field(default=0, description="记录条数")
    records: list[FinancialHistoryRecord] = Field(default_factory=list)
    source: str = Field(default="", description="数据来源 fetcher 名; '' = 空链")


class BusinessCompositionRecord(BaseModel):
    """主营构成单项 (category: product|region|industry)"""

    category: str = Field(description="分类维度: product|region|industry")
    item: str = Field(default="", description="分项名称")
    rank: int | None = Field(default=None, description="分项收入排名")
    revenue_yi: float | None = Field(default=None, description="主营收入(亿元)")
    revenue_share_pct: float | None = Field(default=None, description="收入占比(%)")
    cost_yi: float | None = Field(default=None, description="主营成本(亿元)")
    cost_share_pct: float | None = Field(default=None, description="成本占比(%)")
    profit_yi: float | None = Field(default=None, description="主营利润(亿元)")
    profit_share_pct: float | None = Field(default=None, description="利润占比(%)")
    gross_margin_pct: float | None = Field(default=None, description="毛利率(%)")


class BusinessCompositionResponse(BaseModel):
    """主营构成响应 — EastMoney F10 单源"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    report_date: str | None = Field(
        default=None, description="返回数据所属报告期; null=上游无任何拆分"
    )
    total: int = Field(default=0, description="条目数")
    records: list[BusinessCompositionRecord] = Field(default_factory=list)
    source: str = Field(default="", description="数据来源 fetcher 名")


class FundFlowMinuteRecord(BaseModel):
    """资金流分钟级记录"""

    time: str = Field(default="", description="时间 (HH:mm)")
    main_net: float = Field(default=0, description="主力净流入(元)")
    small_net: float = Field(default=0, description="小单净流入(元)")
    mid_net: float = Field(default=0, description="中单净流入(元)")
    large_net: float = Field(default=0, description="大单净流入(元)")
    super_net: float = Field(default=0, description="超大单净流入(元)")


class FundFlowDailyRecord(BaseModel):
    """资金流日级记录"""

    date: str = Field(default="", description="日期")
    main_net: float = Field(default=0, description="主力净流入(元)")
    small_net: float = Field(default=0, description="小单净流入(元)")
    mid_net: float = Field(default=0, description="中单净流入(元)")
    large_net: float = Field(default=0, description="大单净流入(元)")
    super_net: float = Field(default=0, description="超大单净流入(元)")


class FundFlowResponse(BaseModel):
    """资金流响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    type: str = Field(default="minute", description="类型: minute/daily")
    records: list[FundFlowMinuteRecord | FundFlowDailyRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class HotTopicRecord(BaseModel):
    """热点题材记录"""

    code: str = Field(default="", description="股票代码")
    name: str = Field(default="", description="股票名称")
    reason: str = Field(default="", description="题材归因")
    change_pct: float = Field(default=0, description="涨幅(%)")
    turnover_pct: float = Field(default=0, description="换手率(%)")
    volume: float = Field(default=0, description="成交量")
    amount: float = Field(default=0, description="成交额")
    dde_net: float = Field(default=0, description="大单净量")


class HotTopicResponse(BaseModel):
    """热点题材响应"""

    date: str = Field(description="交易日期")
    total: int = Field(default=0)
    topics: list[HotTopicRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class NorthFlowRecord(BaseModel):
    """北向资金记录"""

    time: str = Field(default="", description="时间")
    hgt_yi: float | None = Field(default=None, description="沪股通累计净买入(亿元)")
    sgt_yi: float | None = Field(default=None, description="深股通累计净买入(亿元)")


class NorthFlowResponse(BaseModel):
    """北向资金响应"""

    records: list[NorthFlowRecord] = Field(default_factory=list)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class ReportRecord(_UpstreamSanitizedModel):
    """研报记录"""

    title: str = Field(default="", description="标题")
    publish_date: str = Field(default="", description="发布日期")
    org: str = Field(default="", description="研究机构")
    info_code: str = Field(default="", description="PDF编号")
    rating: str = Field(default="", description="评级")
    predict_eps_this: float | None = Field(default=None, description="今年EPS预测")
    predict_eps_next: float | None = Field(default=None, description="明年EPS预测")
    predict_eps_next2: float | None = Field(default=None, description="后年EPS预测")
    target_price: float | None = Field(default=None, description="目标价(元;研报未给出时为 null)")
    target_price_low: float | None = Field(
        default=None, description="目标价下限(元;单值目标价时与 target_price 相等)"
    )
    broker_rating: str = Field(default="", description="券商评级(与 rating=东财评级 是两套口径)")


class ReportResponse(BaseModel):
    """研报列表响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    reports: list[ReportRecord] = Field(default_factory=list)
    total: int = Field(default=0)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class ReportPDFResponse(BaseModel):
    """研报PDF响应"""

    report_id: str = Field(description="info_code")
    download_path: str | None = Field(default=None, description="本地文件路径")
    url: str | None = Field(default=None, description="PDF URL")


class AnnouncementRecord(_UpstreamSanitizedModel):
    """公告记录"""

    title: str = Field(default="", description="标题")
    type: str = Field(default="", description="公告类型")
    date: str = Field(default="", description="发布日期")
    url: str = Field(default="", description="公告链接")
    # raw_url 上游仅 ThsFetcher (basic.10jqka.com.cn) 携带; 其他 fetcher 留空.
    # Pydantic v2 默认 extra='ignore': 老 fetcher dict 缺 raw_url → 用 "" 默认.
    raw_url: str = Field(default="", description="巨潮原文 PDF 直链 (ThsFetcher only)")


class AnnouncementResponse(BaseModel):
    """公告列表响应"""

    code: str = Field(description="股票代码")
    name: str = Field(default="", description="股票名称")
    announcements: list[AnnouncementRecord] = Field(default_factory=list)
    total: int = Field(default=0)
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. eastmoney) 或 'persistence'",
    )


class StockInfoResponse(BaseModel):
    """公司画像 (A 股) — 来自 Zhitu (主) / Myquant (备) 的归一化结果."""

    # 基础识别
    code: str = Field(description="股票代码 (e.g., 600519)")
    name: str = Field(default="", description="中文名")
    ename: str = Field(default="", description="英文名 (Zhitu only)")
    market: str = Field(default="csi", description="市场: csi (本次仅 csi)")

    # 上市与股本
    listed_date: str = Field(default="", description="上市日期 YYYY-MM-DD")
    delisted_date: str = Field(default="", description="退市日期 YYYY-MM-DD (Myquant only)")
    total_shares: float | None = Field(default=None, description="总股本 (万股)")
    float_shares: float | None = Field(default=None, description="流通股本 (万股)")

    # 公司画像
    registered_address: str = Field(default="", description="注册地址 (Zhitu)")
    registered_capital: str = Field(
        default="", description="注册资本 (Zhitu, 字符串格式如 '9.82亿')"
    )
    legal_representative: str = Field(default="", description="法人代表 (Zhitu)")
    business_scope: str = Field(default="", description="经营范围 (Zhitu)")
    established_date: str = Field(default="", description="成立日期 YYYY-MM-DD (Zhitu)")

    # 董秘联系
    secretary: str = Field(default="", description="董秘姓名 (Zhitu)")
    secretary_phone: str = Field(default="", description="董秘电话 (Zhitu)")
    secretary_email: str = Field(default="", description="董秘邮箱 (Zhitu)")

    # 交易所
    exchange: str | None = Field(
        default=None,
        description="交易所 (SH/SZ/BJ), 由 code prefix 推断, 适用于 A 股; HK/US 返 null",
    )

    # 源
    source: str = Field(default="", description="数据源: 'zhitu' | 'myquant'")


class NewsItem(BaseModel):
    """Single news search result."""

    title: str = Field(default="", description="新闻标题 (已 strip <em>)")
    url: str = Field(description="新闻详情页 URL")
    source_domain: str = Field(default="", description="URL 的域名")
    publish_date: str = Field(default="", description="发布日期 YYYY-MM-DD")
    publish_time: str = Field(
        default="",
        description=(
            "发布时间 — 上游能给出的最精确形式, 通常 'YYYY-MM-DD HH:MM:SS'"
            " (源无秒时退化为 'YYYY-MM-DD HH:MM' 或 'YYYY-MM-DD'); 上游缺失时为 ''"
        ),
    )
    snippet: str = Field(default="", description="摘要 (已 strip <em>)")
    media_name: str = Field(default="", description="来源媒体名 (e.g. 证券时报网)")


class NewsSearchResponse(BaseModel):
    """News search response."""

    data: list[NewsItem] = Field(default_factory=list)
    total: int = Field(default=0, description="上游 API 报告的命中总数")
    limit: int = Field(default=20, description="请求的 limit")
    query: str = Field(default="", description="请求的搜索词")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. EastMoneyFetcher)",
    )


NewsContentStatus = Literal[
    "ok",
    "empty",
    "unsupported",
    "javascript_required",
    "blocked",
    "fetch_error",
]


class NewsContentResponse(BaseModel):
    """News content extraction response."""

    url: str = Field(description="被提取的 URL")
    title: str | None = Field(default=None)
    body: str = Field(default="", description="已清洗的正文纯文本")
    publish_date: str | None = Field(default=None)
    publish_time: str | None = Field(
        default=None,
        description=(
            "发布时间 — 页面元数据能给出的最精确形式, 通常 'YYYY-MM-DD HH:MM:SS'; "
            "页面只给到日时为 'YYYY-MM-DD'; 无任何日期元数据时为 null"
        ),
    )
    author: str | None = Field(default=None)
    source_domain: str = Field(default="")
    extractor: str = Field(default="default", description="使用的 handler 名")
    byte_size: int = Field(default=0)
    content_status: NewsContentStatus = Field(default="ok", description="正文提取状态")
    reason: str | None = Field(default=None, description="失败原因（仅供诊断）")
    canonical_url: str | None = Field(default=None, description="页面规范 URL")
    http_status: int | None = Field(default=None, description="最终上游 HTTP 状态码")


class FlashNewsItem(BaseModel):
    """单条全球财经快讯。

    字段命名刻意和 ``NewsItem`` 保持风格一致(英文 snake_case),
    区别:
    - 只有 ``publish_time`` 没有 ``publish_date``: 快讯天生是时分秒级,
      日粒度字段对它没有意义(``NewsItem`` / ``StockNewsItem`` 两者都有)
    - ``snippet`` (摘要) vs ``NewsItem.snippet`` (同名)
    - 没有 ``media_name``: 快讯本身不区分发布媒体
    """

    title: str = Field(default="", description="标题 (原文)")
    url: str = Field(description="详情页 URL (https://finance.eastmoney.com/a/{code}.html)")
    source_domain: str = Field(default="finance.eastmoney.com", description="URL 域名")
    publish_time: str = Field(default="", description="发布时间 YYYY-MM-DD HH:MM:SS")
    snippet: str = Field(default="", description="摘要")


class FlashNewsResponse(BaseModel):
    """全球财经快讯响应。"""

    data: list[FlashNewsItem] = Field(default_factory=list, description="快讯列表")
    total: int = Field(default=0, description="实际返回条数 (= len(data))")
    limit: int = Field(default=50, description="请求的 limit (1..200)")
    source: str = Field(
        default="",
        description="数据来源 fetcher 名 (e.g. EastMoneyFetcher)",
    )


class StockNewsItem(BaseModel):
    """Single news item for the per-stock news feed."""

    title: str = Field(default="")
    url: str = Field(default="")
    source_domain: str = Field(default="")
    publish_date: str = Field(default="", description="YYYY-MM-DD")
    publish_time: str = Field(
        default="",
        description=(
            "发布时间 — 上游能给出的最精确形式, 通常 'YYYY-MM-DD HH:MM:SS'; "
            "THS 备源上游只到日, 此时等于 publish_date; 上游缺失时为 ''"
        ),
    )
    media_name: str = Field(default="")


class StockNewsResponse(BaseModel):
    """Stock-specific news feed response."""

    code: str = Field(description="股票代码")
    data: list[StockNewsItem] = Field(default_factory=list)
    total: int = Field(default=0)
    limit: int = Field(default=20)
    source: str = Field(default="", description="数据来源 fetcher 名")


class ClsArticle(BaseModel):
    """Single CLS article (早报 / 复盘) — body_text is the BS4-extracted plain text."""

    article_id: int
    title: str
    brief: str
    author: str
    date: str  # YYYY-MM-DD
    ctime: int  # unix timestamp
    read_num: int
    comments_num: int
    share_num: int
    images: list[str] = []
    body_text: str  # BS4 抽出的纯文本，保留段落分隔（get_text("\n", strip=True) + 折叠空行）


class ClsFeedResponse(BaseModel):
    """Response shape for /api/v1/news/morning-briefing and /api/v1/news/market-recap."""

    subject: str  # "morning_briefing" | "market_review"
    subject_id: int
    date: str  # 入参 date
    article: ClsArticle | None  # None → 404
    source: str = Field(default="", description="数据来源 fetcher 名")


# ============================================================================
# Agent batch / aggregation endpoints (Phase 1 of agent-batch-api-proposal)
# ============================================================================


class BoardsOverlapSet(BaseModel):
    """One input board + its membership count for /agent/boards/stock-overlap."""

    code: str = Field(description="Board code (e.g. ths platecode 885xxx)")
    count: int = Field(description="Number of constituent stocks")
    source: str = Field(description="Fetcher that served the membership list (ths/eastmoney/zhitu)")


class BoardsOverlapPair(BaseModel):
    """Intersection of two boards in /agent/boards/stock-overlap."""

    a: str = Field(description="First board code")
    b: str = Field(description="Second board code")
    intersection: list[str] = Field(
        default_factory=list,
        description="Sorted list of stock codes present in BOTH boards",
    )
    intersection_count: int = Field(description="Length of intersection")
    jaccard: float = Field(
        description="|A ∩ B| / |A ∪ B|. 0.0 when both boards are empty (union=0).",
    )


class BoardsOverlapRequest(BaseModel):
    """POST body for /agent/boards/stock-overlap."""

    codes: list[str] = Field(
        ...,
        min_length=2,
        max_length=10,
        description="Board codes to compare (2-10). Each is fetched via source='ths'.",
    )


class BoardsOverlapResponse(BaseModel):
    """POST response for /agent/boards/stock-overlap."""

    sets: list[BoardsOverlapSet] = Field(
        default_factory=list,
        description="Per-input-board metadata (code, count, fetcher served)",
    )
    pairs: list[BoardsOverlapPair] = Field(
        default_factory=list,
        description="Pairwise intersection results (C(n, 2) entries)",
    )
    errors: list[dict] = Field(
        default_factory=list,
        description="Per-code upstream failures (does not abort the response)",
    )


class StocksBoardOverlapStockSet(BaseModel):
    """One input stock + the boards it belongs to."""

    code: str = Field(description="Stock code")
    boards: list[dict] = Field(
        default_factory=list,
        description="[{code, name, type, subtype, source}] from stock_board_membership",
    )
    source: str = Field(
        default="persistence",
        description=(
            "Where this set came from. 'persistence' = warm ths reverse index; "
            "'ths' = cold index served by the live THS reverse lookup; "
            "'unavailable' = neither could answer, so `boards` is empty because "
            "the membership is UNKNOWN — not because it is empty (see errors[] "
            "and the null pair fields)."
        ),
    )


class StocksBoardOverlapPair(BaseModel):
    """Common boards between a leader and a candidate."""

    a: str = Field(description="First stock code")
    b: str = Field(description="Second stock code")
    common_boards: list[dict] = Field(
        default_factory=list,
        description="Boards that BOTH stocks belong to (deduped by (code, name))",
    )
    intersection_count: int | None = Field(
        default=None,
        description=(
            "Number of common boards. null when either set is unknown "
            "(source='unavailable') — deliberately NOT 0, which would claim "
            "there are no common boards."
        ),
    )
    jaccard: float | None = Field(
        default=None,
        description=(
            "|A ∩ B| / |A ∪ B|. 0.0 when both sets are known and the union is "
            "empty; null when either set is unknown."
        ),
    )


class StocksBoardOverlapRequest(BaseModel):
    """POST body for /agent/stocks/board-overlap."""

    codes: list[str] = Field(
        ...,
        min_length=2,
        max_length=10,
        description="Stock codes to compare (2-10). Each is reverse-looked-up via source='ths'.",
    )


class StocksBoardOverlapResponse(BaseModel):
    """POST response for /agent/stocks/board-overlap."""

    sets: list[StocksBoardOverlapStockSet] = Field(default_factory=list)
    pairs: list[StocksBoardOverlapPair] = Field(default_factory=list)
    errors: list[dict] = Field(default_factory=list)


# ────────────────────────────────────────────────────────────────────────
# Agent board filter endpoint (Phase 1 §3.2.6 — numerical filter on
# a board's constituents). Optional everywhere so that an empty
# ``filters`` object means "return every stock, subject to ``limit``".
# ────────────────────────────────────────────────────────────────────────


class FilterStocksTurnoverRange(BaseModel):
    min: float | None = Field(default=None, description="min turnover % (inclusive)")
    max: float | None = Field(default=None, description="max turnover % (inclusive)")


class FilterStocksChangePctRange(BaseModel):
    min: float | None = Field(default=None)
    max: float | None = Field(default=None)


class FilterStocksAmountRange(BaseModel):
    min: float | None = Field(default=None, description="min 成交额 亿元")
    max: float | None = Field(default=None, description="max 成交额 亿元")


class FilterStocksMcapRange(BaseModel):
    min: float | None = Field(default=None, description="min 总市值 亿元")
    max: float | None = Field(default=None, description="max 总市值 亿元")


class FilterStocksMaxGainRange(BaseModel):
    min: float | None = Field(default=None, description="min 最高涨幅 % ((high-open)/open*100)")
    max: float | None = Field(default=None)


class FilterStocksFilters(BaseModel):
    """All-optional filter set. Empty = return all stocks (subject to ``limit``)."""

    turnover_pct: FilterStocksTurnoverRange | None = None
    change_pct: FilterStocksChangePctRange | None = None
    amount_yi: FilterStocksAmountRange | None = None
    mcap_yi: FilterStocksMcapRange | None = None
    max_gain_pct: FilterStocksMaxGainRange | None = None


class FilterStocksRequest(BaseModel):
    """POST body for /agent/boards/filter-stocks."""

    board_code: str = Field(..., description="Board code (e.g. ths platecode 885xxx)")
    source: str = Field(
        default="ths",
        description="Fetcher slug (ths/eastmoney/zhitu). Quote fields require include_quote=True upstream.",
    )
    filters: FilterStocksFilters = Field(default_factory=FilterStocksFilters)
    limit: int | None = Field(
        default=None,
        ge=1,
        description="Truncate to first N after sorting; None = no truncation.",
    )


class FilterStocksMatchedStock(BaseModel):
    code: str
    name: str
    price: float | None = None
    change_pct: float | None = None
    max_gain_pct: float | None = Field(
        default=None,
        description="(high - open) / open * 100, None when either is missing.",
    )
    turnover_pct: float | None = None
    amount_yi: float | None = Field(
        default=None,
        description="成交额 亿元 (= amount / 1e8 when amount is in 元).",
    )
    mcap_yi: float | None = Field(
        default=None,
        description="总市值 亿元 (= total_mv / 1e8 when total_mv is in 元).",
    )
    # 2026-07-30: v2 union fillup exposes full quote on every row; flat-dump
    # the 9 additional fields so agents can read open/high/low/prev_close
    # (gap calc), volume/volume_ratio (量比), pe_ratio (估值), change_amount
    # (涨跌额), amplitude_pct (振幅) without re-fetching /stocks/{code}/quote.
    change_amount: float | None = None
    volume: float | None = None
    volume_ratio: float | None = None
    pe_ratio: float | None = None
    open: float | None = Field(default=None, description="Today's open (yuan).")
    high: float | None = Field(default=None, description="Today's high (yuan).")
    low: float | None = Field(default=None, description="Today's low (yuan).")
    prev_close: float | None = Field(default=None, description="Previous close (yuan).")
    amplitude_pct: float | None = Field(
        default=None, description="振幅(%) — THS upstream column 9, fallback (h-l)/prev_close*100."
    )


class FilterStocksResponse(BaseModel):
    code: str
    board_name: str | None = None
    filters_applied: FilterStocksFilters
    matched_stocks: list[FilterStocksMatchedStock] = Field(default_factory=list)
    summary: dict = Field(
        default_factory=dict,
        description="{total_in_board, matched, limit_applied}",
    )


# ---------------------------------------------------------------------------
# Agent batch-profile computed features (replaces raw K-line bars).
# Spec: docs/superpowers/specs/2026-08-27-agent-batch-profile-features-design.md
# ---------------------------------------------------------------------------


class MinimalQuote(BaseModel):
    """Extended realtime quote block for the three batch-profile endpoints.

    One schema across stock / index / board. Fields not exposed by the
    serving fetcher are None — this matches the existing StockQuote /
    BoardQuoteResponse precedent where "field present in schema, None
    upstream" is the documented contract.

    Units:
    - ``volume`` raw; disambiguate via ``volume_unit``
      (``"share"`` for stock/index, ``"wan_shou"`` for board).
    - ``amount`` unified to 元 (CNY); stock/index upstream passes
      through; board upstream (亿元) is multiplied by 1e8 — same
      conversion `/boards/{code}/quote` already applies at
      `routes/boards.py:857`.
    """

    # ── core ──
    price: float | None = None
    change_pct: float | None = None
    change_amount: float | None = None

    # ── OHLC ──
    open: float | None = None
    high: float | None = None
    low: float | None = None
    prev_close: float | None = None

    # ── 量价 ──
    volume: int | None = None
    volume_unit: str = Field(
        default="share",
        description='"share" (股) for stock/index; "wan_shou" (万手) for board.',
    )
    amount: float | None = Field(
        default=None,
        description="成交额 元. Unified to 元 across all three endpoints; board upstream (亿元) is ×1e8.",
    )
    turnover_pct: float | None = None
    amplitude_pct: float | None = None
    volume_ratio: float | None = None

    # ── 估值 (stock only) ──
    pe_ratio: float | None = None
    pb_ratio: float | None = None
    mcap_yi: float | None = None
    float_mcap_yi: float | None = None

    # ── 涨跌停 (stock only) ──
    limit_up: float | None = None
    limit_down: float | None = None

    # ── 板块统计 (board only) ──
    up_count: int | None = None
    down_count: int | None = None
    net_inflow: float | None = None
    rank: str | None = None


class TrendFeatures(BaseModel):
    """Trend block — MA latest + 1-bar change + DMI/RSI/BOLL latest."""

    ma: dict[str, float | None] = Field(default_factory=dict)
    ma_change: dict[str, float | None] = Field(default_factory=dict)
    adx: float | None = None
    pdi: float | None = None
    mdi: float | None = None
    rsi: dict[str, float | None] = Field(default_factory=dict)
    boll: dict[str, float | None] = Field(default_factory=dict)


class SwingPoint(BaseModel):
    """One confirmed pivot (a chart-visible top or bottom)."""

    date: str
    type: Literal["high", "low"]
    price: float
    confirmed: bool = True


class PendingSwing(BaseModel):
    """The in-flight (not yet confirmed) extreme."""

    side: Literal["high", "low"]
    bars: int
    price: float
    date: str


class PivotFeatures(BaseModel):
    """Top/bottom block — window stats + ZigZag swings + pending."""

    window_high: dict | None = None
    window_low: dict | None = None
    max_vol_bar: dict | None = None
    swings: list[SwingPoint] = Field(default_factory=list)
    pending: PendingSwing | None = None
    params: dict = Field(default_factory=dict)


class ZAnomalyBar(BaseModel):
    """One volume Z-score anomaly bar (z > 2 in the requested window)."""

    date: str
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None
    z_score: float
    direction: Literal["up", "down"]
    change_pct: float | None = None


class VolumeFeatures(BaseModel):
    """Volume block — latest volume + 5-bar ratio + Z anomalies."""

    latest_volume: float | None = None
    vol_ratio_5: float | None = None
    z_anomalies: list[ZAnomalyBar] = Field(default_factory=list)


class BatchFeatures(BaseModel):
    """The three feature blocks for one code at one frequency."""

    trend: TrendFeatures = Field(default_factory=TrendFeatures)
    pivots: PivotFeatures = Field(default_factory=PivotFeatures)
    volume: VolumeFeatures = Field(default_factory=VolumeFeatures)


# --- indices /batch-profile ------------------------------------------------


class IndexProfile(BaseModel):
    """One index in /agent/indices/batch-profile."""

    code: str
    name: str = Field(default="", description="Index name (from index_symbols map or upstream)")
    quote: MinimalQuote | None = Field(
        default=None, description="极简实时价锚点; null when upstream failed."
    )
    features: BatchFeatures | None = Field(
        default=None, description="Computed trend/pivots/volume."
    )
    errors: dict[str, str | None] = Field(
        default_factory=dict,
        description="Quote / features error map; null = ok.",
    )


class IndicesBatchProfileResponse(BaseModel):
    """GET response for /agent/indices/batch-profile."""

    frequency: str = "d"
    days: int = 0
    indices: list[IndexProfile] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)


# ────────────────────────────────────────────────────────────────────────
# Agent market-context — POST-2026-09-02 messages-only snapshot.
# ZT/DT pools moved to /agent/market-stats; dragon-tiger removed entirely
# (callers use GET /api/v1/dragon-tiger).
# ────────────────────────────────────────────────────────────────────────


MarketSession = Literal["pre-market", "intraday", "post-market", "closed"]


class MarketContextMessages(BaseModel):
    """News block of /agent/market-context. Each field null on per-source failure."""

    morning_briefing: dict | None = Field(
        default=None,
        description="CLS 早报 article dict (ClsArticle fields); null when no article / fetch failed.",
    )
    market_recap: dict | None = Field(
        default=None,
        description="CLS 复盘 article dict; null when no article / fetch failed.",
    )
    flash_news: list[dict] = Field(
        default_factory=list,
        description="Flash news list (FlashNewsItem-shaped dicts). Empty on upstream failure.",
    )


class MarketContextResponse(BaseModel):
    """GET response for /agent/market-context.

    Post-2026-09-02: messages-only snapshot. ZT/DT pools moved to
    /agent/market-stats; dragon-tiger removed entirely (callers use
    GET /api/v1/dragon-tiger directly).
    """

    trade_date: str = Field(description="The trade date this snapshot represents (YYYY-MM-DD).")
    is_trade_day: bool = Field(description="Whether today (server local) is a trade day.")
    market_session: MarketSession = Field(
        description="Server-local time + trade-calendar derived session label.",
    )
    messages: MarketContextMessages = Field(default_factory=MarketContextMessages)
    summary: dict = Field(
        default_factory=dict,
        description="{requested, ok, failed, elapsed_ms}",
    )


# --- stocks /batch-profile -------------------------------------------------


class StockBatchAspectError(BaseModel):
    """Per-aspect failure in /agent/stocks/batch-profile."""

    aspect: str = Field(description="Aspect name (quote/features/info/boards)")
    error: str = Field(description="Error class name (e.g. DataFetchError)")
    message: str = Field(default="", description="Underlying error message")


class StockBatchProfileEntry(BaseModel):
    """One stock in /agent/stocks/batch-profile."""

    code: str
    name: str = Field(default="", description="Stock name (from quote when available).")
    ok: bool = Field(default=True, description="True unless the whole entry is irrecoverable.")
    quote: MinimalQuote | None = Field(default=None)
    features: BatchFeatures | None = Field(default=None)
    info: dict | None = Field(default=None, description="{source, data} company profile.")
    boards: dict | None = Field(default=None, description="{source, data} board memberships.")
    errors: list[StockBatchAspectError] = Field(default_factory=list)


class StockBatchProfileRequest(BaseModel):
    """POST body for /agent/stocks/batch-profile."""

    codes: list[str] = Field(
        ...,
        min_length=1,
        max_length=5,
        description="Stock codes (1-5). Hard cap matches the stock-picking funnel.",
    )
    frequency: Literal["d", "w", "m", "1m", "5m", "15m", "30m", "60m"] = "d"
    days: int | None = Field(
        default=None, ge=2, description="Calendar days; per-frequency max validated in the route."
    )


class StockBatchProfileResponse(BaseModel):
    """POST response for /agent/stocks/batch-profile."""

    frequency: str = "d"
    days: int = 0
    results: list[StockBatchProfileEntry] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)


class LeadStockEntry(StockBatchProfileEntry):
    """涨停池内股票按 score → seal_time → seal_amount 排名后的 entry。

    Inherits StockBatchProfileEntry's quote/info/boards/errors. The
    inherited `features` field is explicitly excluded from serialization
    (see below) — lead-stocks intentionally omits computed technical
    indicators (per 2026-09-06 spec amendment: the user surface is
    quote / info / boards only; features computation was dropped to keep
    N+1 latency under the top_n=20 cap).

    Adds ranking-specific fields (lb_count / change_pct / last_seal_time /
    seal_amount are duplicated from the upstream ZT-pool payload to surface
    the ranking rationale without requiring a second round-trip; reason is
    joined in from /api/v1/zt-reasons).

    Spec: docs/superpowers/specs/2026-09-06-agent-lead-stocks-design.md §2.4
    """

    # Inherited from StockBatchProfileEntry — explicitly excluded from the
    # JSON response. Pydantic v2 supports re-declaring a parent field with
    # `exclude=True` to drop it from serialization.
    features: BatchFeatures | None = Field(default=None, exclude=True)

    rank: int = Field(..., description="1-indexed ranking within this lead-stocks response.")
    score: float = Field(..., description="lb_count × change_pct (composite ranking metric).")
    change_pct: float | None = Field(default=None, description="When-from-open change percent.")
    lb_count: int | None = Field(default=None, description="Consecutive limit-up count.")
    zt_count: str | None = Field(
        default=None, description="Limit-up statistics like '首板' / '3连板'."
    )
    last_seal_time: str | None = Field(default=None, description="HH:MM:SS — last seal time.")
    seal_amount: float | None = Field(default=None, description="Seal amount (元).")
    reason: str | None = Field(
        default=None, description="涨停原因 (joined from /api/v1/zt-reasons)."
    )


class LeadStocksResponse(BaseModel):
    """GET response for /api/v1/agent/lead-stocks."""

    date: str = Field(..., description="YYYY-MM-DD — resolved date.")
    board_code: str | None = Field(
        default=None, description="User-supplied board filter (null = no filter)."
    )
    top_n: int = Field(..., description="Echo of the user-supplied cap.")
    leads: list[LeadStockEntry] = Field(default_factory=list)
    errors: list[dict] = Field(
        default_factory=list,
        description="Top-level errors; entries are {block: str, error: str, message: str}.",
    )
    warning: str | None = Field(
        default=None,
        description="Non-null on volatile date (today + is_trade_date + time < 16:00).",
    )
    summary: dict = Field(
        default_factory=dict,
        description="{requested, matched, elapsed_ms, excluded: {below_9pct, above_22pct}}.",
    )


# ---------------------------------------------------------------------------
# POST /api/v1/agent/correlation/matrix
# ---------------------------------------------------------------------------


class CorrelationFrequency(str, Enum):
    """K-line frequency for the correlation window."""

    d = "d"
    w = "w"
    m = "m"
    m1 = "1m"
    m5 = "5m"
    m15 = "15m"
    m30 = "30m"
    m60 = "60m"


class CorrelationMethod(str, Enum):
    pearson = "pearson"
    spearman = "spearman"


class CorrelationLabel(BaseModel):
    """One asset in the correlation matrix (stock or board)."""

    type: Literal["stock", "board"]
    code: str
    name: str | None = None
    # only set when type == "board"
    source: Literal["ths", "eastmoney"] | None = None


class CorrelationErrorItem(BaseModel):
    """Per-item fetch failure (does not abort the response)."""

    type: Literal["stock", "board"]
    code: str
    source: Literal["ths", "eastmoney"] | None = None
    reason: Literal["data_unavailable", "empty", "too_short"]


class CorrelationAlignment(BaseModel):
    """How many bars actually aligned after inner-join."""

    requested_days: int
    common_bars: int
    missing_after_join: int


class CorrelationMatrices(BaseModel):
    """Pairwise correlation matrices; method-keyed; missing method → None."""

    pearson: list[list[float]] | None = None
    spearman: list[list[float]] | None = None


class CorrelationMatrixRequest(BaseModel):
    stocks: list[str] = Field(default_factory=list)  # 0..10 bare 6-digit
    boards: list[str | dict] = Field(
        default_factory=list
    )  # 0..10 board codes as plain strings, or {"code", "source"}; source defaults to "ths"
    frequency: CorrelationFrequency = CorrelationFrequency.d
    days: int = 90  # bounds-checked later
    methods: list[CorrelationMethod] = Field(
        default_factory=lambda: [
            CorrelationMethod.pearson,
            CorrelationMethod.spearman,
        ]
    )


class CorrelationMatrixResponse(BaseModel):
    labels: list[CorrelationLabel]
    frequency: CorrelationFrequency
    days: int
    alignment: CorrelationAlignment
    matrices: CorrelationMatrices
    errors: list[CorrelationErrorItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# GET /api/v1/agent/market-stats
# ---------------------------------------------------------------------------


class DistributionBucket(BaseModel):
    """One percentage bucket in the distribution (see stats.py).

    Convention: left-open right-closed `[lower, upper]` for interior
    buckets. ±∞ boundary buckets have one of {lower, upper} = None.
    Flat bucket has lower == upper == 0.
    """

    label: str
    lower: float | None
    upper: float | None
    count: int = Field(ge=0)


class StockStats(BaseModel):
    """Full-market A-share statistics."""

    sample_size: int = Field(ge=0)
    mean_pct: float | None
    median_pct: float | None
    max_pct: float | None
    min_pct: float | None
    up_count: int = Field(ge=0)
    down_count: int = Field(ge=0)
    flat_count: int = Field(ge=0)
    bin_width: float = 3.0
    buckets: list[DistributionBucket]


class BoardMoverEntry(BaseModel):
    """One board in /agent/market-stats top_gainers / top_losers.

    Post-2026-09-09 amendment: **flattened** — no nested MinimalQuote.
    The old shape nested a 23-field quote of which most were None for
    the sparse get_board_list rows; this carries the fields that are
    actually populated, flat, alongside the identity fields.

    Each field maps 1:1 from a
    ``stock_board_cache.get_board_list(source='ths', include_quote=True)``
    row. **Unit semantics = the THS board-list surface, NOT the quote
    endpoints' 元 convention**: ``amount`` is 亿元 for every source —
    zzshare's native 元 is converted in its own fetcher (D7/B,
    2026-09-11) and declared via ``amount_unit``; ``volume`` is 万手,
    ``net_inflow`` is 亿元.

    Sparse board types leave fields None: THS concept (gnSection) rows
    carry only ``change_pct`` + ``net_inflow``; zzshare rows carry only
    ``change_pct`` + ``amount``. THS industry-rank rows carry the full
    set.
    """

    code: str
    name: str
    type: str
    change_pct: float | None = None
    amount: float | None = None  # 亿元 (THS board-list native)
    volume: int | None = None  # 万手
    up_count: int | None = None
    down_count: int | None = None
    net_inflow: float | None = None  # 亿元 (pass-through, NOT ×1e8)


class BoardStats(BaseModel):
    """Full-market board statistics (THS source)."""

    sample_size: int = Field(ge=0)
    mean_pct: float | None
    median_pct: float | None
    max_pct: float | None
    min_pct: float | None
    up_count: int = Field(ge=0)
    down_count: int = Field(ge=0)
    flat_count: int = Field(ge=0)
    bin_width: float = 1.0
    source: str = ""
    buckets: list[DistributionBucket]
    # Added 2026-09-09: top movers for client dashboards. Always list
    # (never None) so consumers can iterate without null checks; list
    # may be empty when upstream returned 0 rows with non-None change_pct.
    top_gainers: list[BoardMoverEntry] = Field(default_factory=list)
    top_losers: list[BoardMoverEntry] = Field(default_factory=list)


class MarketStatsErrorEntry(BaseModel):
    """One per-block failure surfaced in errors[]."""

    block: Literal["stocks", "boards", "zt_pool", "dt_pool"]
    error: str
    message: str


class MarketStatsLimitPools(BaseModel):
    """涨跌停 block of /agent/market-stats.

    Each pool is independently nullable: zt may be null while dt has
    data (per-pool error isolation). An empty list (`[]`) means
    "upstream returned no data for this date" — distinct from null,
    which means "upstream failed OR pools were not queried
    (`include_pools=false`)".
    """

    zt: list[dict] | None = Field(
        default=None,
        description="涨停池 list. null on per-pool upstream failure or include_pools=false.",
    )
    dt: list[dict] | None = Field(
        default=None,
        description="跌停池 list. null on per-pool upstream failure or include_pools=false.",
    )


class MarketStatsResponse(BaseModel):
    """Top-level response for /agent/market-stats.

    Either block may be `null` (the upstream call failed); the failure
    is captured in `errors[]`. `summary` mirrors the contract used by
    IndicesBatchProfileResponse / MarketContextResponse:
    `{requested, ok, failed, elapsed_ms}`.
    """

    stocks: StockStats | None
    boards: BoardStats | None
    # The handler ALWAYS populates `limit_pools` (with `MarketStatsLimitPools
    # (zt=None, dt=None)` when `include_pools=false`), so the field is
    # present in every response. Default `None` exists only as a
    # defensive fallback for non-handler construction.
    limit_pools: MarketStatsLimitPools | None = None
    errors: list[MarketStatsErrorEntry]
    summary: dict


# ---------------------------------------------------------------------------
# POST /api/v1/agent/boards/batch-profile
# ---------------------------------------------------------------------------


class BoardProfile(BaseModel):
    """One board in /agent/boards/batch-profile.

    Mirrors ``IndexProfile`` (same shape — ``quote`` + ``features`` +
    ``errors{}`` dict). No ``info`` / ``boards`` sub-aspects (boards have no
    company-profile equivalent).
    """

    code: str
    name: str = Field(
        default="",
        description="Board name (resolved via stock_board_cache.get_board_name_with_fallback; '' on cache miss).",
    )
    quote: MinimalQuote | None = Field(
        default=None,
        description="Realtime anchor from manager.get_board_realtime; null when upstream failed.",
    )
    features: BatchFeatures | None = Field(
        default=None,
        description="Computed trend/pivots/volume; null when K-line fetch failed.",
    )
    errors: dict[str, str | None] = Field(
        default_factory=dict,
        description="Quote/features error map; null = ok.",
    )


class BoardsBatchProfileRequest(BaseModel):
    """POST body for /agent/boards/batch-profile.

    THS platecodes (885xxx concept / 881xxx industry). No ``source`` param —
    the route is fixed to ``source='ths'`` because THS is the only fetcher
    implementing ``get_board_realtime``.
    """

    codes: list[str] = Field(
        ...,
        min_length=1,
        max_length=5,
        description="THS board platecodes (1-5). Hard cap matches the stock-picking funnel.",
    )
    frequency: Literal["d", "w", "m", "1m", "5m", "15m", "30m", "60m"] = "d"
    days: int | None = Field(
        default=None, ge=2, description="Calendar days; per-frequency max validated in the route."
    )


class BoardsBatchProfileResponse(BaseModel):
    """POST response for /agent/boards/batch-profile."""

    frequency: str = "d"
    days: int = 0
    boards: list[BoardProfile] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)


class MarketRecapErrorEntry(BaseModel):
    """Per-block error for the market-recap aggregation endpoint."""

    block: Literal[
        "context",
        "stats",
        "indices.sh",
        "indices.shenzhen_composite",
        "indices.chinext",
    ] = Field(description="Which recap sub-block failed")
    error: str = Field(description="Exception class name")
    message: str = Field(description="Human-readable failure detail")


class MarketRecapIndicesBlock(BaseModel):
    """3-index snapshot for the market-recap endpoint.

    Each field is IndexQuote on success, None on per-index failure.
    Indices are fixed at v1: 上证 (000001) / 深成指 (399001) / 创业板 (399006).
    """

    sh: IndexQuote | None = Field(default=None, description="上证综指 quote")
    shenzhen_composite: IndexQuote | None = Field(default=None, description="深证成指 quote")
    chinext: IndexQuote | None = Field(default=None, description="创业板指 quote")


class MarketRecapResponse(BaseModel):
    """Aggregated recap: messages + quantitative + 3-index snapshot."""

    context: MarketContextResponse = Field(description="Verbatim /agent/market-context response")
    stats: MarketStatsResponse = Field(description="Verbatim /agent/market-stats response")
    indices: MarketRecapIndicesBlock = Field(
        description="3-index quote block (上证 / 深成指 / 创业板)"
    )
    errors: list[MarketRecapErrorEntry] = Field(
        default_factory=list,
        description="Per-block failures across the recap aggregation",
    )
    summary: dict[str, int | float] = Field(
        description="requested / ok / failed / elapsed_ms — mirrors context/stats"
    )


# ----------------------------------------------------------------------------
# Bulk board-stock relationships endpoint (2026-09-18 spec).
# Reads stock_board_membership directly; no fetcher calls.
# ----------------------------------------------------------------------------


class BoardRelationshipRow(BaseModel):
    """One row in /api/v1/boards/relationships response.

    Slim shape: 6 fields per row. Deliberately omits ``subtype`` and the
    per-row ``source`` (the top-level ``source`` echo is sufficient).
    """

    board_code: str = Field(description="板块 code")
    board_name: str = Field(description="板块名")
    board_type: str = Field(description="板块类型 concept/industry/index/special")
    stock_code: str = Field(description="股票 code")
    stock_name: str = Field(description="股票名")
    refreshed_at: str = Field(
        description=(
            "Membership row last-refresh timestamp from SQLite (UTC). "
            "Verbatim SQLite CURRENT_TIMESTAMP string; no timezone applied."
        )
    )


class BoardRelationshipsRequest(BaseModel):
    """POST body for /api/v1/boards/relationships.

    Both ``board_codes`` and ``stock_codes`` are optional; both empty
    returns the full snapshot for the chosen ``source``. FastAPI's
    Literal / max_length validators return 422 on violation; @map_errors
    does not catch that — clients see the FastAPI default 422 shape.
    """

    source: Literal["ths", "zzshare", "eastmoney", "zhitu"] = Field(
        ..., description="单 source (必填, Literal)"
    )
    board_codes: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="板块 code 列表; 空 = 该轴不过滤; max_length=100",
    )
    stock_codes: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="股票 列表; 空 = 该轴不过滤; max_length=100",
    )


class BoardRelationshipsResponse(BaseModel):
    """Response for /api/v1/boards/relationships.

    ``count`` always equals ``len(rows)`` — there is no ceiling, no
    truncation. The endpoint is a pure persistence read; callers can
    iterate ``rows`` directly or aggregate client-side.
    """

    source: str = Field(description="回显查询源")
    count: int = Field(ge=0, description="rows 行数 (= len(rows))")
    rows: list[BoardRelationshipRow] = Field(
        default_factory=list,
        description="flat row list, ORDER BY (board_code, stock_code)",
    )
