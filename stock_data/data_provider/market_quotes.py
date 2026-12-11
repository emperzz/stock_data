"""Shared, session-aware cache for the A-share full-market quote snapshot."""

import os
from datetime import date, datetime, time, timedelta
from threading import Lock

from cachetools import TTLCache

from .core.types import RealtimeSource, UnifiedRealtimeQuote
from .persistence import trade_calendar
from .utils.market_time import A_SHARE_AUCTION_OPEN, SHANGHAI_TZ

API_CACHE_ENABLED = os.getenv("ENABLE_API_CACHE", "true").lower() == "true"
_INTRADAY_TTL = 60
_intraday_cache = TTLCache(maxsize=8, ttl=_INTRADAY_TTL)
_closed_session_cache = TTLCache(maxsize=8, ttl=7 * 86400)
_cache_lock = Lock()
_MORNING_CLOSE = time(11, 30)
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


def _intraday_open(current_time: time) -> time | None:
    if A_SHARE_AUCTION_OPEN <= current_time < _MORNING_CLOSE:
        return A_SHARE_AUCTION_OPEN
    if _AFTERNOON_OPEN <= current_time < _AFTERNOON_CLOSE:
        return _AFTERNOON_OPEN
    return None


def snapshot_readiness_floor(now: datetime) -> datetime:
    """Earliest page readiness for the current Shanghai cache session."""
    today = now.date()
    covered = trade_calendar.get_covered_trade_date_on_or_before(today.isoformat())
    is_trade_day = covered == today.isoformat() if covered is not None else today.weekday() < 5
    current_time = now.time()
    session_open = _intraday_open(current_time) if is_trade_day else None
    if session_open is not None:
        return max(
            datetime.combine(today, session_open, SHANGHAI_TZ),
            now - timedelta(seconds=_INTRADAY_TTL),
        )
    if is_trade_day and current_time >= _MORNING_CLOSE:
        close = _MORNING_CLOSE if current_time < _AFTERNOON_OPEN else _AFTERNOON_CLOSE
        return datetime.combine(today, close, SHANGHAI_TZ)

    prior = today - timedelta(days=1)
    previous = trade_calendar.get_covered_trade_date_on_or_before(prior.isoformat())
    if previous is not None:
        prior = date.fromisoformat(previous)
    else:
        while prior.weekday() >= 5:
            prior -= timedelta(days=1)
    return datetime.combine(prior, _AFTERNOON_CLOSE, SHANGHAI_TZ)


def get_market_quotes(manager) -> tuple[list[UnifiedRealtimeQuote] | None, str]:
    """Fetch or reuse the raw snapshot for the current Shanghai trading session."""
    if not API_CACHE_ENABLED:
        return manager.get_realtime_quotes("csi")

    now = datetime.now(SHANGHAI_TZ)
    is_trade_day = trade_calendar.is_trade_date(now.date().isoformat())
    trading = is_trade_day and _intraday_open(now.time()) is not None
    cache = _intraday_cache if trading else _closed_session_cache
    session = () if trading else _latest_past_close(now, is_trade_day)
    key = make_stock_list_quote_cache_key("csi")
    with _cache_lock:
        entry = cache.get(key)
    if entry is not None and entry[:-2] == session:
        return entry[-2], entry[-1]

    quotes, source = manager.get_realtime_quotes("csi")
    if quotes and (
        source != RealtimeSource.FUYAO.value
        or trade_calendar.get_covered_trade_date_on_or_before(now.date().isoformat()) is not None
    ):
        with _cache_lock:
            cache[key] = (*session, quotes, source)
    return quotes, source
