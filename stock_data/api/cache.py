"""
In-memory TTLCache for API response caching.

Avoids repeated upstream API calls for identical requests within a short window.
"""

import logging
import os
from collections.abc import Callable
from threading import Lock

from cachetools import TTLCache

from ..data_provider.market_quotes import (
    API_CACHE_ENABLED,
)
from ..data_provider.market_quotes import (
    get_stock_list_quote_cache as get_stock_list_quote_cache,
)
from ..data_provider.market_quotes import (
    get_stock_list_quote_slow as get_stock_list_quote_slow,
)
from ..data_provider.market_quotes import (
    make_stock_list_quote_cache_key as make_stock_list_quote_cache_key,
)

logger = logging.getLogger(__name__)
_CACHE_LOCK = Lock()
_CACHE_MISS = object()

_TTL_QUOTE = int(os.getenv("CACHE_TTL_QUOTE", 60))
_TTL_HISTORY_DAILY = int(os.getenv("CACHE_TTL_HISTORY_DAILY", 300))
_TTL_HISTORY_WEEKLY = int(os.getenv("CACHE_TTL_HISTORY_WEEKLY", 3600))
_TTL_HISTORY_MONTHLY = int(os.getenv("CACHE_TTL_HISTORY_MONTHLY", 7200))
_TTL_INDEX_QUOTE = int(os.getenv("CACHE_TTL_INDEX_QUOTE", 60))
_TTL_STOCK_INTRADAY = int(os.getenv("CACHE_TTL_STOCK_INTRADAY", 30))
_ENABLE_CACHE = API_CACHE_ENABLED

# Global per-frequency history cache instances
_history_cache_d: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_DAILY)
_history_cache_w: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_WEEKLY)
_history_cache_m: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_MONTHLY)

QUOTE_CACHE: TTLCache = TTLCache(maxsize=1024, ttl=_TTL_QUOTE)
INDEX_QUOTE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_INDEX_QUOTE)
ETF_CATALOG_CACHE: TTLCache = TTLCache(maxsize=3, ttl=300)
ETF_QUOTE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_QUOTE)
ETF_KLINE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_DAILY)
_stock_intraday_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_INTRADAY)

# /api/v1/stocks caches (Task 2 — see docs/superpowers/plans/2026-07-29-stocks-list-include-quote.md)
STOCK_LIST_CACHE: TTLCache = TTLCache(maxsize=64, ttl=300)  # metadata only
# TTL constants for uncached APIs
_TTL_DRAGON_TIGER = int(os.getenv("CACHE_TTL_DRAGON_TIGER", "300"))
_TTL_MARGIN = int(os.getenv("CACHE_TTL_MARGIN", "300"))
# 逐笔成交 today-leg TTL. Upstream zbjy 当天端点盘中约 60 分钟更新一批，
# 600s 足够新；历史 leg 的正确缓存是 SQLite tick_daily（spec §6）。
_TTL_STOCK_TICKS = int(os.getenv("CACHE_TTL_STOCK_TICKS", "600"))
_TTL_BLOCK_TRADE = int(os.getenv("CACHE_TTL_BLOCK_TRADE", "300"))
_TTL_HOLDER_NUM = int(os.getenv("CACHE_TTL_HOLDER_NUM", "300"))
_TTL_DIVIDEND = int(os.getenv("CACHE_TTL_DIVIDEND", "300"))
_TTL_FUND_FLOW = int(os.getenv("CACHE_TTL_FUND_FLOW", "60"))
_TTL_HOT_TOPICS = int(os.getenv("CACHE_TTL_HOT_TOPICS", "60"))
_TTL_NORTH_FLOW = int(os.getenv("CACHE_TTL_NORTH_FLOW", "60"))
_TTL_REPORTS = int(os.getenv("CACHE_TTL_REPORTS", "1800"))
_TTL_ANNOUNCEMENTS = int(os.getenv("CACHE_TTL_ANNOUNCEMENTS", "1800"))
_TTL_POOLS = int(os.getenv("CACHE_TTL_POOLS", "60"))
_TTL_STOCK_INFO = int(os.getenv("CACHE_TTL_STOCK_INFO", "3600"))  # 公司画像 (1h)
_TTL_NEWS_SEARCH = int(os.getenv("CACHE_TTL_NEWS_SEARCH", "300"))
_TTL_NEWS_CONTENT = int(os.getenv("CACHE_TTL_NEWS_CONTENT", "3600"))
_TTL_NEWS_FLASH = int(os.getenv("CACHE_TTL_NEWS_FLASH", "60"))  # 7x24 快讯 (60s)
_TTL_CLS_FEED = int(os.getenv("CACHE_TTL_CLS_FEED", "3600"))  # CLS 早报/复盘 (1h, immutable)
_TTL_BOARD_NEWS = int(os.getenv("CACHE_TTL_BOARD_NEWS", "1800"))  # 板块新闻 (30min, 半实时)
_TTL_BOARD_SURGES = int(
    os.getenv("CACHE_TTL_BOARD_SURGES", "3600")
)  # 板块炒作周期 (1h, 月度粒度变动慢)
_TTL_STOCK_FINANCIAL = int(os.getenv("CACHE_TTL_STOCK_FINANCIAL", "86400"))  # 财报表按季更新 (24h)

# Cache instances
DRAGONTIGER_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_DRAGON_TIGER)
MARGIN_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_MARGIN)
# 逐笔成交 (spec 2026-10-12). maxsize=64 is an OBJECT-cost cap (one slot is a
# live Python list of ~4400 dicts ≈ 1MB, not the 350KB serialized size) —
# only the today leg really needs the TTL (upstream refreshes ~60min; the
# history leg's real cache is SQLite), so a few hot codes fill a few slots.
TICKS_CACHE: TTLCache = TTLCache(maxsize=64, ttl=_TTL_STOCK_TICKS)
BLOCK_TRADE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_BLOCK_TRADE)
HOLDER_NUM_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HOLDER_NUM)
DIVIDEND_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_DIVIDEND)
FUND_FLOW_MINUTE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_FUND_FLOW)
FUND_FLOW_DAILY_CACHE: TTLCache = TTLCache(maxsize=256, ttl=_TTL_FUND_FLOW)
HOT_TOPICS_CACHE: TTLCache = TTLCache(maxsize=128, ttl=_TTL_HOT_TOPICS)
NORTH_FLOW_CACHE: TTLCache = TTLCache(maxsize=64, ttl=_TTL_NORTH_FLOW)
REPORTS_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_REPORTS)
ANNOUNCEMENTS_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_ANNOUNCEMENTS)
POOLS_CACHE: TTLCache = TTLCache(maxsize=128, ttl=_TTL_POOLS)
REASONS_CACHE: TTLCache = TTLCache(maxsize=128, ttl=_TTL_POOLS)
FINANCIAL_SNAPSHOT_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_FINANCIAL)
FINANCIAL_HISTORY_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_FINANCIAL)
MAIN_BUSINESS_CACHE: TTLCache = TTLCache(maxsize=256, ttl=_TTL_STOCK_FINANCIAL)
STOCK_INFO_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_INFO)
NEWS_SEARCH_CACHE: TTLCache = TTLCache(maxsize=256, ttl=_TTL_NEWS_SEARCH)
NEWS_CONTENT_CACHE: TTLCache = TTLCache(maxsize=256, ttl=_TTL_NEWS_CONTENT)
NEWS_FLASH_CACHE: TTLCache = TTLCache(maxsize=64, ttl=_TTL_NEWS_FLASH)
CLS_FEED_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_CLS_FEED)
BOARD_NEWS_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_BOARD_NEWS)
BOARD_SURGES_CACHE: TTLCache = TTLCache(maxsize=256, ttl=_TTL_BOARD_SURGES)

# /stocks/{code}/boards live enrichment (THS quote envelope) — split out of
# ``QUOTE_CACHE`` (2026-08-30) to keep true quote keys
# (``"<code>"`` / ``"idx_quote:000300"``) from being evicted by the high
# fan-out of per-stock enrichment keys. Same 60s TTL as ``QUOTE_CACHE``
# — the enrichment TTL is bounded by THS upstream rate, not by data
# freshness requirement.
STOCK_BOARDS_QUOTE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=_TTL_QUOTE)


def make_board_news_cache_key(board_code: str, limit: int, **_) -> str:
    return f"board_news:{board_code}:{limit}"


def make_board_surges_cache_key(board_code: str, limit: int, **_) -> str:
    return f"board_surges:{board_code}:{limit}"


def make_cls_feed_cache_key(subject: str, date: str) -> str:
    """Build the cache key for a CLS feed entry. Subject is the namespace
    ('morning_briefing' or 'market_review') so the two endpoints don't
    collide on the same date."""
    return f"cls:{subject}:{date}"


def make_news_stock_cache_key(stock_code: str, limit: int) -> str:
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    return f"news_stock:{normalize_stock_code(stock_code)}:{limit}"


def make_news_flash_cache_key(limit: int) -> tuple:
    """Cache key for /api/v1/news/flash?limit=N. Single-param, opaque tuple."""
    return ("news_flash", limit)


def make_quote_cache_key(stock_code: str) -> str:
    return stock_code


def make_index_quote_cache_key(index_code: str) -> str:
    return f"idx_quote:{index_code}"


def make_stock_list_cache_key(market: str, offset: int, limit: int) -> str:
    """Cache key for /api/v1/stocks metadata-only responses."""
    return f"stock_list:{market}:{offset}:{limit}"


def make_dragon_tiger_cache_key(stock_code: str, trade_date: str) -> str:
    return f"dt:{stock_code}:{trade_date}"


def make_daily_dragon_tiger_cache_key(trade_date: str, min_net_buy: float | None) -> str:
    mb = str(min_net_buy) if min_net_buy is not None else ""
    return f"dtdaily:{trade_date}:{mb}"


def make_margin_cache_key(stock_code: str, page_size: int) -> str:
    return f"margin:{stock_code}:{page_size}"


def make_block_trade_cache_key(stock_code: str, page_size: int) -> str:
    return f"block:{stock_code}:{page_size}"


def make_holder_num_cache_key(stock_code: str, page_size: int) -> str:
    return f"holder:{stock_code}:{page_size}"


def make_dividend_cache_key(stock_code: str, page_size: int) -> str:
    return f"div:{stock_code}:{page_size}"


def make_ticks_cache_key(stock_code: str, date: str | None, market_date: str = "") -> str:
    """Keep responses for different market days in separate cache entries."""
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    return f"ticks:{normalize_stock_code(stock_code)}:{market_date}:{_fin_key_date(date)}"


def make_fund_flow_cache_key(stock_code: str) -> str:
    return f"ff:{stock_code}"


def make_fund_flow_daily_cache_key(stock_code: str) -> str:
    return f"ffd:{stock_code}"


def make_hot_topics_cache_key(date: str) -> str:
    return f"hot:{date}"


def make_north_flow_cache_key() -> str:
    return "north:realtime"


def make_reports_cache_key(stock_code: str, max_pages: int) -> str:
    return f"rpt:{stock_code}:{max_pages}"


def make_announcements_cache_key(stock_code: str, page_size: int) -> str:
    return f"ann:{stock_code}:{page_size}"


def make_pools_cache_key(pool_type: str, date: str | None) -> str:
    d = date or ""
    return f"pool:{pool_type}:{d}"


def make_reasons_cache_key(date: str | None) -> str:
    """Cache key for ``GET /api/v1/zt-reasons``.

    Uses a ``reason:`` namespace prefix (vs ``pool:`` for /zt-pools) so
    the two routes' caches can't collide even when both hit the same
    date.
    """
    d = date or ""
    return f"reason:{d}"


def make_stock_info_cache_key(stock_code: str) -> str:
    return f"stock_info:{stock_code}"


# ---- financials (spec 2026-10-08 §5): normalize in keys — SH600519 and
# 600519 must share a slot (precedent: make_news_stock_cache_key).


def make_financial_snapshot_cache_key(stock_code: str) -> str:
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    return f"fin:{normalize_stock_code(stock_code)}"


def make_financial_history_cache_key(
    stock_code: str, start_date: str | None, end_date: str | None
) -> str:
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    # _fin_key_date keeps 20260101 and 2026-01-01 in ONE slot (review P2-4);
    # it never raises — key_builder runs before handler validation.
    return f"finhist:{normalize_stock_code(stock_code)}:{_fin_key_date(start_date)}:{_fin_key_date(end_date)}"


def _fin_key_date(value: str | None) -> str:
    """Best-effort dash-normalize a financial query date FOR CACHE KEYS ONLY.

    key_builder runs before the handler's validation, so this must NEVER
    raise — garbage dates fall through verbatim (the handler will 400 the
    request and that entry never gets stored). ``20260101`` and
    ``2026-01-01`` describe the same window and must share one slot
    (review P2-4).
    """
    if not value:
        return ""
    s = str(value).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def make_main_business_cache_key(
    stock_code: str, category: str | None, report_date: str | None
) -> str:
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    return (
        f"bizcomp:{normalize_stock_code(stock_code)}:"
        f"{category or 'all'}:{_fin_key_date(report_date) or 'latest'}"
    )


def make_news_search_cache_key(
    q: str, from_date: str | None, to_date: str | None, limit: int
) -> str:
    return f"news:search:{q}:{from_date or ''}:{to_date or ''}:{limit}"


def make_news_content_cache_key(url: str) -> str:
    import hashlib

    return f"news:content:{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}"


def make_kline_cache_key(
    code: str,
    frequency: str,
    start_date: str | None,
    end_date: str | None,
    adjust: str | None,
    indicators: list[str],
    *,
    asset: str = "stock",
) -> str:
    """Stable cache key for /kline responses per spec §5.4.

    ``days`` was removed from the signature when the /kline endpoint
    dropped the parameter (Plan §3.1). Old keys (with `days` segment)
    are unreachable from the new contract and will TTL-expire naturally.
    """
    return (
        f"kline:{asset}:{code}:{frequency}:{start_date or ''}:"
        f"{end_date or ''}:{adjust or ''}:{','.join(sorted(indicators))}"
    )


def get_kline_cache(frequency: str) -> TTLCache:
    """TTL split per spec §5.4. Minute -> 30s intraday TTL; daily+ -> history TTL."""
    if frequency in ("1", "5", "15", "30", "60"):
        return _stock_intraday_cache
    if frequency == "w":
        return _history_cache_w
    if frequency == "m":
        return _history_cache_m
    return _history_cache_d


def is_cache_enabled() -> bool:
    return _ENABLE_CACHE


def cached_lookup(cache: TTLCache, key: str, hit_label: str) -> object | None:
    """Read-side helper: return cached value if present, else None.

    Centralises the is_cache_enabled + cache-in + logger pattern that the route
    handlers used to inline 13+ times. Use with ``cached_store()`` at write
    time to keep cache writes explicit and visible at the call site.
    """
    if not _ENABLE_CACHE:
        return None
    value = _read_cache(cache, key, hit_label)
    return None if value is _CACHE_MISS else value


def _read_cache(cache: TTLCache, key: str | None, hit_label: str) -> object:
    with _CACHE_LOCK:
        try:
            value = cache[key]
        except KeyError:
            return _CACHE_MISS
    logger.info(f"[APICache] {hit_label} hit: {key}")
    return value


def cached_store(cache: TTLCache, key: str | None, value: object) -> None:
    """Store a value in the cache when caching is enabled."""
    if not _ENABLE_CACHE:
        return
    with _CACHE_LOCK:
        cache[key] = value


def cache_endpoint(
    cache: TTLCache | Callable[..., TTLCache],
    key_builder,
    hit_label: str,
):
    """Cache-only wrapper for routes where the cache key derives from raw args.

    Composes with :func:`stock_data.api.routes.errors.map_errors` for the
    uniform ``DataFetchError→503 / HTTPException passthrough / Exception→500``
    error contract. Without that decorator, exceptions raised by the wrapped
    function propagate unchanged.

    Honours the global ``ENABLE_API_CACHE`` toggle (default ``true``). When
    ``ENABLE_API_CACHE=false`` the wrapper short-circuits straight through
    to the wrapped function — neither reads from nor writes to the cache.
    This matches the contract of :func:`cached_lookup` / :func:`cached_store`
    so operators can disable the entire in-memory cache layer with one env
    var (added 2026-07-16 per architecture-review §H2).

    Args:
        cache: A fixed TTLCache, or a selector receiving the handler's args
            for routes with per-frequency caches.
        key_builder: ``(*args, **kwargs) -> str``. The same args are forwarded.
            May raise :class:`fastapi.HTTPException` for invalid input (e.g.
            a 400 for an unknown indicator name) — the exception propagates
            through ``@map_errors``.
        hit_label: short label used in the ``[APICache] <label> hit: <key>``
            log line on cache hits.

    Usage:
        @router.get('/path')
        @endpoint_meta(...)        # OUTER (above @map_errors / @cache_endpoint)
        @map_errors
        @cache_endpoint(X_CACHE, make_x_key, 'label')
        def handler(...): ...

    Note: ``@endpoint_meta`` is the outermost non-router decorator — the
    actual order used by every route file. (Documented 2026-07-16; the
    previous "INNER" wording in this Usage block was inverted relative to
    reality.)
    """
    from functools import wraps

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if not _ENABLE_CACHE:
                return func(*args, **kwargs)
            selected_cache = cache(*args, **kwargs) if callable(cache) else cache
            cache_key = key_builder(*args, **kwargs)
            cached = _read_cache(selected_cache, cache_key, hit_label)
            if cached is not _CACHE_MISS:
                return cached
            result = func(*args, **kwargs)
            cached_store(selected_cache, cache_key, result)
            return result

        return wrapper

    return decorator


def _make_code_set_cache_key(label: str, codes: list[str]) -> str:
    """Private helper for agent cache keys whose input is a sorted code set.

    Kept private plus the public one-liners below so a future typo or
    hash-input change here can't silently invalidate *all* agent caches
    (the project memory note: don't collapse these into a generic helper).
    """
    return f"agent_{label}:" + ",".join(sorted(codes))


def make_boards_overlap_cache_key(codes: list[str]) -> str:
    """Cache key for POST /agent/boards/stock-overlap. Sorted for order-perturbation immunity."""
    return _make_code_set_cache_key("boards_stock_overlap", codes)


def make_stocks_board_overlap_cache_key(codes: list[str]) -> str:
    """Cache key for POST /agent/stocks/board-overlap. Sorted."""
    return _make_code_set_cache_key("stocks_board_overlap", codes)


def make_filter_stocks_cache_key(
    board_code: str,
    source: str,
    filters: dict,
    limit: int | None,
) -> str:
    """Cache key for POST /agent/boards/filter-stocks."""
    import hashlib
    import json

    payload = {"filters": filters or {}, "limit": limit}
    # json.dumps with sort_keys + separators produces a deterministic compact repr.
    payload_repr = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return (
        "agent_filter_stocks:"
        + board_code
        + ":"
        + source
        + ":"
        + hashlib.sha256(payload_repr.encode("utf-8")).hexdigest()[:16]
    )


def make_market_context_cache_key(flash_limit: int, trade_date: str) -> str:
    """Cache key for GET /agent/market-context.

    Session dropped (post-2026-09-02): the response no longer varies
    by session — pools and dragon-tiger moved out, so pre/intra/post/
    closed produce identical bodies for a given (flash_limit,
    trade_date). Existing in-flight cache entries from before the
    change have shape ``agent_market_context:{flash_limit}:{date}:{session}``
    (3 segments) and will not match the new 2-segment shape; they
    orphan and self-expire in 60s. No manual flush required.
    """
    return f"agent_market_context:{flash_limit}:{trade_date}"


def make_market_stats_cache_key(
    include_boards: bool, include_pools: bool = True, trade_date: str = ""
) -> str:
    """Cache key for GET /api/v1/agent/market-stats.

    All three knobs participate (post-2026-09-02): changing any of them
    produces a materially different response (different blocks
    populated / zt pool for a different date). 60s TTL via
    QUOTE_CACHE. ``include_pools`` and ``trade_date`` default for
    Task-1 backwards compatibility; Task 2 will plumb them through
    the route handler.
    """
    return f"agent_market_stats:{include_boards}:{include_pools}:{trade_date}"


def make_market_recap_cache_key(
    flash_limit: int,
    include_boards: bool,
    include_pools: bool,
) -> str:
    """Cache key for GET /api/v1/agent/market-recap.

    3-segment colon-joined shape (no `trade_date` segment — recap
    always targets the server-resolved latest trade date; there is
    no user-facing date param). All three knobs participate:
    changing any produces a materially different response
    (different context flash count, different stats blocks,
    different pools). 60s TTL via QUOTE_CACHE.
    """
    return f"agent_market_recap:{flash_limit}:{include_boards}:{include_pools}"
