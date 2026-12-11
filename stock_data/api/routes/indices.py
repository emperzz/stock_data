"""Index endpoints: list, realtime quote, unified K-line.

All three endpoints share the main ``router`` declared in ``routes/__init__.py``.
"""

from datetime import date as _date

from fastapi import HTTPException, Path, Query, Request

from ...data_provider.fetchers.index_symbols import get_all_indices
from ...data_provider.utils.market_time import shanghai_today
from ...data_provider.utils.normalize import index_market_tag, normalize_stock_code
from ..cache import (
    cache_endpoint,
    get_index_quote_cache,
    get_kline_cache,
    make_index_quote_cache_key,
    make_kline_cache_key,
)
from ..endpoint_meta import endpoint_meta
from ..schemas import (
    ErrorResponse,
    IndexHistoryResponse,
    IndexInfo,
    IndexQuote,
)

# This module relies on the main ``router`` from ``routes/__init__.py``.
# Importing the package (rather than a submodule) guarantees the router is
# constructed before our @router.get decorators run.
from ._router import router
from .errors import map_errors
from .helpers import (
    _build_kline_data,
    _expand_indicator_lookback,
    _finalize_kline,
    _forbid_quote_params,
    _format_date,
    _index_quote_from,
    _maybe_merge_today_bar,
    _parse_indicators_param,
    _period_to_freq,
    _reject_non_index_code,
    _resolve_index_name,
    _validate_kline_window,
    get_manager,
)


@router.get(
    "/indices",
    response_model=list[IndexInfo],
    tags=["indices"],
)
@endpoint_meta(
    summary="指数列表（A 股 + 港股 + 美股）",
    markets=["csi", "hk", "us"],
    capabilities=[],
)
def list_indices() -> list[IndexInfo]:
    """List all available indices with code, name, and market type."""
    indices = get_all_indices()
    return [IndexInfo(code=i["code"], name=i["name"], market=i["market"]) for i in indices]


@router.get(
    "/indices/{index_code}/quote",
    response_model=IndexQuote,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid index code"},
        404: {"model": ErrorResponse, "description": "Index not found"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["indices"],
)
@endpoint_meta(
    summary="指数实时行情",
    markets=["csi", "hk", "us"],
    capabilities=["INDEX_REALTIME_QUOTE"],
)
@map_errors
@cache_endpoint(
    cache_fn=lambda *args, **kwargs: get_index_quote_cache(),
    key_builder=lambda request, index_code: make_index_quote_cache_key(index_code),
    hit_label="index_quote",
)
def get_index_quote(
    request: Request,
    index_code: str = Path(max_length=20, description="Index code"),
) -> IndexQuote:
    """Get realtime quote for an index."""
    _forbid_quote_params(request)
    _reject_non_index_code(index_code, endpoint_kind="quote")

    manager = get_manager()
    quote = manager.get_index_realtime_quote(index_code)

    if quote is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": f"Quote not available for {index_code}"},
        )

    # 上游(Akshare/Yfinance/Zhitu 指数实时报价) 不一定返回 name; helper
    # 用 ``_resolve_index_name`` 从 index_symbols 静态映射补 — 与 /kline 端点
    # 的行为一致(fetcher 上游不返回 name 时用同一来源兜底)。
    return _index_quote_from(quote, index_code)


@router.get(
    "/indices/{index_code}/kline",
    response_model=IndexHistoryResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid index code"},
        422: {"model": ErrorResponse, "description": "Adjust not supported for indices"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["indices"],
)
@endpoint_meta(
    summary="指数 K 线（统一入口：d/w/m + 1m/5m/15m/30m/60m）",
    markets=["csi", "hk", "us"],
    capabilities=["INDEX_KLINE"],
)
@map_errors
@cache_endpoint(
    cache_fn=lambda index_code, period, start_date, end_date, adjust, indicators: get_kline_cache(
        _period_to_freq(period)
    ),
    key_builder=lambda index_code, period, start_date, end_date, adjust, indicators: (
        make_kline_cache_key(
            index_code,
            _period_to_freq(period),
            start_date,
            end_date,
            adjust or None,
            _parse_indicators_param(indicators),
            asset="index",
        )
    ),
    hit_label="index_kline",
)
def get_index_kline(
    index_code: str = Path(max_length=20, description="Index code"),
    period: str = Query(
        default="daily",
        pattern="^(daily|weekly|monthly|1m|5m|15m|30m|60m)$",
    ),
    start_date: str = Query(..., description="Start date (YYYY-MM-DD). Required."),
    end_date: str | None = Query(
        default=None, description="End date (YYYY-MM-DD); defaults to today."
    ),
    adjust: str = Query(default="", pattern="^(qfq|hfq)?$"),
    indicators: str | None = Query(default=None),
) -> IndexHistoryResponse:
    """Unified K-line endpoint for indices: daily/weekly/monthly + minute.

    Symmetric to /stocks/{code}/kline but with INDEX_KLINE capability.
    Indices have no qfq/hfq concept (no ex-dividend events) — adjust is
    rejected at the route layer with 422. ``start_date`` is REQUIRED;
    ``end_date`` defaults to today. ``?days`` was removed in the
    days-removal refactor (Plan §3.1).
    """
    _reject_non_index_code(index_code, endpoint_kind="kline")

    # Indices have no qfq/hfq — reject early (user input error).
    if adjust in ("qfq", "hfq"):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "adjust_not_supported",
                "message": "Indices have no qfq/hfq concept (no ex-dividend events).",
            },
        )

    freq = _period_to_freq(period)

    is_a_share = index_market_tag(index_code) == "csi"
    effective_end = end_date or (shanghai_today() if is_a_share else _date.today().isoformat())
    _validate_kline_window(start_date, effective_end)
    requested_indicators = _parse_indicators_param(indicators)
    effective_start = _expand_indicator_lookback(
        requested_indicators, start_date, freq, use_trade_calendar=is_a_share
    )

    manager = get_manager()
    df, source = manager.get_kline_data(
        index_code,
        start_date=effective_start,
        end_date=effective_end,
        frequency=freq,
        adjust=None,  # adjust already rejected above
        asset="index",
    )
    # Merge BEFORE computing indicators (see _finalize_kline docstring).
    # adjust is always None here — qfq/hfq are rejected above.
    df, _merged = _maybe_merge_today_bar(df, index_code, end_date, freq, manager, asset="index")
    df = _finalize_kline(df, requested_indicators, start_date=start_date)
    index_name = _resolve_index_name(index_code)

    records = df.to_dict("records")
    return IndexHistoryResponse(
        code=normalize_stock_code(index_code),
        name=index_name,
        period=period,
        data=[_build_kline_data(r, _format_date) for r in records],
        source=source,
    )
