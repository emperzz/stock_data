"""Shared, session-aware cache for the A-share full-market quote snapshot."""

import os
from datetime import date, datetime, time, timedelta
from threading import Lock

from cachetools import TTLCache

from .core.types import UnifiedRealtimeQuote
from .persistence import trade_calendar
from .utils.market_time import SHANGHAI_TZ

API_CACHE_ENABLED = os.getenv("ENABLE_API_CACHE", "true").lower() == "true"
_intraday_cache = TTLCache(maxsize=8, ttl=60)
_closed_session_cache = TTLCache(maxsize=8, ttl=7 * 86400)
_cache_lock = Lock()
_MORNING_OPEN, _MORNING_CLOSE = time(9, 15), time(11, 30)
_AFTERNOON_OPEN, _AFTERNOON_CLOSE = time(13), time(15)


def make_stock_list_quote_cache_key(market: str) -> str:
    return f"stock_list_quote:{market}"


def get_stock_list_quote_cache() -> TTLCache:
    return _intraday_cache


def get_stock_list_quote_slow() -> TTLCache:
    return _closed_session_cache


def _latest_past_close(now: datetime, is_trade_day: bool) -> tuple[date, str]:
    today = now.date()
    if not is_trade_day or now.time() < _MORNING_CLOSE:
        yesterday = today - timedelta(days=1)
        previous = trade_calendar.get_latest_trade_date_on_or_before(yesterday.isoformat())
        return (date.fromisoformat(previous) if previous else today), "afternoon"
    return today, "morning" if now.time() < _AFTERNOON_CLOSE else "afternoon"


def get_market_quotes(manager) -> tuple[list[UnifiedRealtimeQuote] | None, str]:
    """Fetch or reuse the raw snapshot for the current Shanghai trading session."""
    if not API_CACHE_ENABLED:
        return manager.get_realtime_quotes("csi")

    now = datetime.now(SHANGHAI_TZ)
    is_trade_day = trade_calendar.is_trade_date(now.date().isoformat())
    current_time = now.time()
    trading = is_trade_day and (
        _MORNING_OPEN <= current_time < _MORNING_CLOSE
        or _AFTERNOON_OPEN <= current_time < _AFTERNOON_CLOSE
    )
    cache = _intraday_cache if trading else _closed_session_cache
    session = () if trading else _latest_past_close(now, is_trade_day)
    key = make_stock_list_quote_cache_key("csi")
    with _cache_lock:
        entry = cache.get(key)
    if entry is not None and entry[:-2] == session:
        return entry[-2], entry[-1]

    quotes, source = manager.get_realtime_quotes("csi")
    if quotes:
        with _cache_lock:
            cache[key] = (*session, quotes, source)
    return quotes, source
