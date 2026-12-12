"""Public catalog, latest snapshot and forward-adjusted daily bars for listed ETFs."""

from typing import Literal

from fastapi import HTTPException, Path, Query

from ...data_provider.base import DataFetchError
from ...data_provider.core.types import UnifiedRealtimeQuote
from ...data_provider.utils.etf_symbols import parse_etf_symbol
from ...data_provider.utils.market_time import shanghai_today
from ...data_provider.utils.normalize import code_to_exchange, source_slug
from ..cache import ETF_CATALOG_CACHE, ETF_KLINE_CACHE, ETF_QUOTE_CACHE, cache_endpoint
from ..endpoint_meta import endpoint_meta
from ..schemas import EtfCatalogEntry, EtfCatalogResponse, EtfHistoryResponse, KLineData, StockQuote
from ._router import router
from .errors import map_errors
from .helpers import _build_kline_data, _validate_kline_window, get_manager


@router.get("/etfs", tags=["etfs"], response_model=EtfCatalogResponse)
@endpoint_meta(summary="沪深场内 ETF 目录", markets=["csi"], capabilities=["ETF_LIST"])
@map_errors
def list_etfs() -> EtfCatalogResponse:
    """List Shanghai and Shenzhen ETFs with their canonical codes and exchanges."""
    return _load_etf_catalog()


@cache_endpoint(ETF_CATALOG_CACHE, lambda exclude_source=None: exclude_source, "etf_catalog")
def _load_etf_catalog(exclude_source: str | None = None) -> EtfCatalogResponse:
    rows, source = get_manager().get_all_etfs(exclude_source=exclude_source)
    rows = sorted(rows, key=lambda row: (row["code"], row["exchange"]))
    return EtfCatalogResponse(
        etfs=[EtfCatalogEntry(**row) for row in rows],
        source=source_slug(source),
    )


def _resolve_etf(symbol: str) -> EtfCatalogEntry:
    try:
        code, exchange = parse_etf_symbol(symbol)
    except ValueError as exc:
        raise _invalid_etf(str(exc)) from exc
    not_found = f"ETF code {symbol} was not found in the ETF catalog."
    if code_to_exchange(code) is not None:
        raise _invalid_etf(not_found)
    catalog = _load_etf_catalog()
    by_code = [entry for entry in catalog.etfs if entry.code == code]
    if not by_code:
        alternate = _load_etf_catalog(catalog.source)
        by_code = [entry for entry in alternate.etfs if entry.code == code]
    matches = [entry for entry in by_code if exchange is None or entry.exchange == exchange]
    if not matches:
        raise _invalid_etf(not_found)
    if len(matches) > 1:
        raise _invalid_etf(f"ETF code {symbol} requires an exchange suffix.")
    return matches[0]


def _invalid_etf(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"error": "invalid_request", "message": message})


@router.get("/etfs/{code}/quote", tags=["etfs"], response_model=StockQuote)
@endpoint_meta(summary="ETF 最新行情快照", markets=["csi"], capabilities=["ETF_REALTIME_QUOTE"])
@map_errors
def get_etf_quote(
    code: str = Path(max_length=20, description="ETF code, e.g. 510500.SH"),
) -> StockQuote:
    """Get the latest available exchange-traded ETF snapshot."""
    entry = _resolve_etf(code)
    quote, source = _load_etf_quote(f"{entry.code}.{entry.exchange}")
    return StockQuote.from_unified_quote(quote, name_fallback=entry.name).model_copy(
        update={"source": source}
    )


@cache_endpoint(ETF_QUOTE_CACHE, lambda symbol: symbol, "etf_quote")
def _load_etf_quote(symbol: str) -> tuple[UnifiedRealtimeQuote, str]:
    quote, source = get_manager().get_etf_quote(symbol)
    if quote is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": f"Quote not available for {symbol}"},
        )
    return quote, source_slug(source)


@router.get("/etfs/{code}/kline", tags=["etfs"], response_model=EtfHistoryResponse)
@endpoint_meta(summary="ETF 前复权日线", markets=["csi"], capabilities=["ETF_KLINE"])
@map_errors
def get_etf_kline(
    code: str = Path(max_length=20, description="ETF code, e.g. 510500.SH"),
    start_date: str = Query(..., description="Inclusive start date (YYYY-MM-DD)."),
    end_date: str | None = Query(
        None, description="Inclusive end date; defaults to Shanghai today."
    ),
    period: Literal["daily"] = Query("daily", description="Daily bars."),
    adjust: Literal["qfq"] = Query("qfq", description="Forward-adjusted prices."),
) -> EtfHistoryResponse:
    """Get daily forward-adjusted ETF bars in an inclusive Shanghai date window."""
    effective_end = end_date if end_date is not None else shanghai_today()
    _validate_kline_window(start_date, effective_end)
    entry = _resolve_etf(code)
    bars, source = _load_etf_kline(f"{entry.code}.{entry.exchange}", start_date, effective_end)
    return EtfHistoryResponse(
        code=entry.code, name=entry.name, period=period, adjust=adjust, data=bars, source=source
    )


@cache_endpoint(
    ETF_KLINE_CACHE,
    lambda symbol, start, end: f"{symbol}:{start}:{end}",
    "etf_kline",
)
def _load_etf_kline(symbol: str, start: str, end: str) -> tuple[list[KLineData], str]:
    frame, source = get_manager().get_kline_data(
        symbol, start_date=start, end_date=end, frequency="d", adjust="qfq", asset="etf"
    )
    if not source:
        raise DataFetchError("ETF K-line source was unavailable")
    bars = [
        _build_kline_data(row).model_copy(update={"frequency": "d"})
        for row in frame.to_dict("records")
    ]
    return bars, source_slug(source)
