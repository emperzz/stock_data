"""
In-memory TTLCache for API response caching.

Avoids repeated upstream API calls for identical requests within a short window.
"""

import logging
import os

from cachetools import TTLCache

logger = logging.getLogger(__name__)

_TTL_QUOTE = int(os.getenv("CACHE_TTL_QUOTE", 60))
_TTL_HISTORY_DAILY = int(os.getenv("CACHE_TTL_HISTORY_DAILY", 300))
_TTL_HISTORY_WEEKLY = int(os.getenv("CACHE_TTL_HISTORY_WEEKLY", 3600))
_TTL_HISTORY_MONTHLY = int(os.getenv("CACHE_TTL_HISTORY_MONTHLY", 7200))
_TTL_INDEX_QUOTE = int(os.getenv("CACHE_TTL_INDEX_QUOTE", 60))
_TTL_STOCK_INTRADAY = int(os.getenv("CACHE_TTL_STOCK_INTRADAY", 30))
_ENABLE_CACHE = os.getenv("ENABLE_API_CACHE", "true").lower() == "true"

# Global per-frequency history cache instances
_history_cache_d: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_DAILY)
_history_cache_w: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_WEEKLY)
_history_cache_m: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HISTORY_MONTHLY)

_quote_cache: TTLCache = TTLCache(maxsize=1024, ttl=_TTL_QUOTE)
_index_quote_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_INDEX_QUOTE)
_stock_intraday_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_INTRADAY)

# /api/v1/stocks caches (Task 2 — see docs/superpowers/plans/2026-07-29-stocks-list-include-quote.md)
_stock_list_cache: TTLCache = TTLCache(maxsize=64, ttl=300)  # metadata only
_stock_list_quote_cache: TTLCache = TTLCache(maxsize=8, ttl=60)  # full-market quote (intraday, 60s)
# Slow companion for /api/v1/stocks?include_quote=true outside trading hours.
# Holds the most recent "frozen" snapshot keyed by (close_date, close_session).
# 7d TTL is a safety cap; the real freshness gate is the (date, session) match
# done at the route layer — see _list_stocks_with_quote in api/routes/stocks.py.
_stock_list_quote_slow: TTLCache = TTLCache(maxsize=8, ttl=86400 * 7)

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
_dragontiger_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_DRAGON_TIGER)
_margin_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_MARGIN)
# 逐笔成交 (spec 2026-10-12). maxsize=64 is an OBJECT-cost cap (one slot is a
# live Python list of ~4400 dicts ≈ 1MB, not the 350KB serialized size) —
# only the today leg really needs the TTL (upstream refreshes ~60min; the
# history leg's real cache is SQLite), so a few hot codes fill a few slots.
_ticks_cache: TTLCache = TTLCache(maxsize=64, ttl=_TTL_STOCK_TICKS)
_block_trade_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_BLOCK_TRADE)
_holder_num_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_HOLDER_NUM)
_dividend_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_DIVIDEND)
_fund_flow_minute_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_FUND_FLOW)
_fund_flow_daily_cache: TTLCache = TTLCache(maxsize=256, ttl=_TTL_FUND_FLOW)
_hot_topics_cache: TTLCache = TTLCache(maxsize=128, ttl=_TTL_HOT_TOPICS)
_north_flow_cache: TTLCache = TTLCache(maxsize=64, ttl=_TTL_NORTH_FLOW)
_reports_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_REPORTS)
_announcements_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_ANNOUNCEMENTS)
_pools_cache: TTLCache = TTLCache(maxsize=128, ttl=_TTL_POOLS)
_reasons_cache: TTLCache = TTLCache(maxsize=128, ttl=_TTL_POOLS)
_financial_snapshot_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_FINANCIAL)
_financial_history_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_FINANCIAL)
_main_business_cache: TTLCache = TTLCache(maxsize=256, ttl=_TTL_STOCK_FINANCIAL)
_stock_info_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_STOCK_INFO)
_news_search_cache: TTLCache = TTLCache(maxsize=256, ttl=_TTL_NEWS_SEARCH)
_news_content_cache: TTLCache = TTLCache(maxsize=256, ttl=_TTL_NEWS_CONTENT)
_news_flash_cache: TTLCache = TTLCache(maxsize=64, ttl=_TTL_NEWS_FLASH)
_cls_feed_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_CLS_FEED)
_board_news_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_BOARD_NEWS)
_board_surges_cache: TTLCache = TTLCache(maxsize=256, ttl=_TTL_BOARD_SURGES)

# /stocks/{code}/boards live enrichment (THS quote envelope) — split out of
# ``_quote_cache`` (2026-08-30) to keep true quote keys
# (``"<code>"`` / ``"idx_quote:000300"``) from being evicted by the high
# fan-out of per-stock enrichment keys. Same 60s TTL as ``_quote_cache``
# — the enrichment TTL is bounded by THS upstream rate, not by data
# freshness requirement.
_stock_boards_quote_cache: TTLCache = TTLCache(maxsize=512, ttl=_TTL_QUOTE)


def get_quote_cache() -> TTLCache:
    return _quote_cache


def get_index_quote_cache() -> TTLCache:
    return _index_quote_cache


def get_stock_intraday_cache() -> TTLCache:
    return _stock_intraday_cache


def get_stock_list_cache() -> TTLCache:
    """Return the cache for /api/v1/stocks metadata-only responses.

    TTL 300s (5 min). Metadata changes slowly; this just dedupes dashboard
    refreshes. Path A only (no quote, no sort).
    """
    return _stock_list_cache


def get_stock_list_quote_cache() -> TTLCache:
    """Return the cache for /api/v1/stocks full-market quote responses.

    TTL 60s (1 min). One entry per market (csi). Multiple sort_by/limit
    requests within the window share the cached upstream fetch and
    re-sort/slice in-memory. Path B only (include_quote=true or sort_by).
    """
    return _stock_list_quote_cache


def get_stock_list_quote_slow() -> TTLCache:
    """Return the slow cache for /api/v1/stocks full-market quote responses.

    Used when the request arrives outside intraday hours (pre-market / lunch /
    post-market / closed). Stores ``(close_date, close_session, quotes, source)``
    so the route can verify the snapshot still represents the current "latest
    close" — if not, the entry is discarded and the upstream is re-queried.

    7d TTL is a safety cap; the route-level (date, session) match is the real
    freshness gate.
    """
    return _stock_list_quote_slow


def get_history_cache(frequency: str) -> TTLCache:
    """Return the cache instance matching the given frequency (d/w/m)."""
    if frequency == "w":
        return _history_cache_w
    if frequency == "m":
        return _history_cache_m
    return _history_cache_d


def get_dragontiger_cache() -> TTLCache:
    return _dragontiger_cache


def get_margin_cache() -> TTLCache:
    return _margin_cache


def get_block_trade_cache() -> TTLCache:
    return _block_trade_cache


def get_holder_num_cache() -> TTLCache:
    return _holder_num_cache


def get_dividend_cache() -> TTLCache:
    return _dividend_cache


def get_ticks_cache() -> TTLCache:
    return _ticks_cache


def get_financial_snapshot_cache() -> TTLCache:
    """Cache for /stocks/{code}/financials (财报按季披露, 24h TTL)."""
    return _financial_snapshot_cache


def get_financial_history_cache() -> TTLCache:
    """Cache for /stocks/{code}/financials/history."""
    return _financial_history_cache


def get_main_business_cache() -> TTLCache:
    """Cache for /stocks/{code}/business-composition."""
    return _main_business_cache


def get_fund_flow_cache() -> TTLCache:
    """Cache for minute-level fund flow (one entry per stock_code)."""
    return _fund_flow_minute_cache


def get_fund_flow_daily_cache() -> TTLCache:
    """Cache for 120-day daily fund flow (one entry per stock_code)."""
    return _fund_flow_daily_cache


def get_hot_topics_cache() -> TTLCache:
    return _hot_topics_cache


def get_north_flow_cache() -> TTLCache:
    return _north_flow_cache


def get_reports_cache() -> TTLCache:
    return _reports_cache


def get_announcements_cache() -> TTLCache:
    return _announcements_cache


def get_pools_cache() -> TTLCache:
    return _pools_cache


def get_reasons_cache() -> TTLCache:
    """In-process cache for ``GET /api/v1/zt-reasons`` (TTL mirrors pools)."""
    return _reasons_cache


def get_stock_info_cache() -> TTLCache:
    return _stock_info_cache


def get_news_search_cache() -> TTLCache:
    return _news_search_cache


def get_news_content_cache() -> TTLCache:
    return _news_content_cache


def get_news_flash_cache() -> TTLCache:
    return _news_flash_cache


def get_cls_feed_cache() -> TTLCache:
    """Return the CLS feed (早报/复盘) cache instance (TTL 3600s by default)."""
    return _cls_feed_cache


def get_board_news_cache() -> TTLCache:
    """Return the board news (THS F10 ``#news``) cache instance.

    TTL default 1800s (30min) — boards news feed is fire-and-forget
    (no historical archive), so a longer TTL than K-line is fine.
    """
    return _board_news_cache


def get_board_surges_cache() -> TTLCache:
    """Return the board surges (THS F10 ``#period``) cache instance.

    TTL default 3600s (1h) — surges aggregate per-month, so a longer
    TTL is safe (re-reading every day is plenty fresh).
    """
    return _board_surges_cache


def get_stock_boards_quote_cache() -> TTLCache:
    """Return the /stocks/{code}/boards live enrichment cache instance.

    TTL 60s — matches ``_quote_cache`` (the project's general quote TTL)
    and THS's per-IP rate envelope. The enrichment fan-out (one entry per
    stock_code per minute) is bounded by the agent / dashboard polling
    pattern; maxsize=512 covers ~500 polled stocks before LRU eviction.

    Key shape: ``"stock_boards_quote:{stock_code}"`` — see
    ``api/_helpers/stock_boards.py::fetch_stock_boards_quote_enrichment``.
    """
    return _stock_boards_quote_cache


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


def make_stock_list_quote_cache_key(market: str) -> str:
    """Cache key for /api/v1/stocks full-market quote responses (path B).

    Single key per market — the cached value is the unsorted, unsliced
    full-market upstream response. offset/limit/sort are applied in-memory
    on cache hit.
    """
    return f"stock_list_quote:{market}"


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


def make_ticks_cache_key(stock_code: str, date: str) -> str:
    """Key for GET /stocks/{code}/ticks. Never raises (key_builder runs
    before handler validation): SH600519 and 600519 share one slot, and
    20260101 / 2026-01-01 share one slot via _fin_key_date; garbage dates
    fall through verbatim and simply never get stored (the handler 400s)."""
    from stock_data.data_provider.utils.normalize import normalize_stock_code

    return f"ticks:{normalize_stock_code(stock_code)}:{_fin_key_date(date)}"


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
) -> str:
    """Stable cache key for /kline responses per spec §5.4.

    ``days`` was removed from the signature when the /kline endpoint
    dropped the parameter (Plan §3.1). Old keys (with `days` segment)
    are unreachable from the new contract and will TTL-expire naturally.
    """
    return (
        f"kline:{code}:{frequency}:{start_date or ''}:"
        f"{end_date or ''}:{adjust or ''}:{','.join(sorted(indicators))}"
    )


def get_kline_cache(frequency: str) -> TTLCache:
    """TTL split per spec §5.4. Minute -> 30s intraday TTL; daily+ -> history TTL."""
    if frequency in ("1", "5", "15", "30", "60"):
        return get_stock_intraday_cache()
    return get_history_cache(frequency)


def is_cache_enabled() -> bool:
    return _ENABLE_CACHE


def cached_lookup(cache_fn, key: str, hit_label: str) -> object | None:
    """Read-side helper: return cached value if present, else None.

    Centralises the is_cache_enabled + cache-in + logger pattern that the route
    handlers used to inline 13+ times. Use with ``cached_store()`` at write
    time to keep cache writes explicit and visible at the call site.
    """
    if not _ENABLE_CACHE:
        return None
    cache = cache_fn()
    if key in cache:
        logger.info(f"[APICache] {hit_label} hit: {key}")
        return cache[key]
    return None


def cached_store(cache_fn, key: str, value: object) -> None:
    """Write-side helper: store ``value`` at ``key`` in the cache returned by
    ``cache_fn``. No-op when caching is disabled, so callers don't have to
    wrap the call in ``is_cache_enabled()``.
    """
    if not _ENABLE_CACHE:
        return
    cache = cache_fn()
    cache[key] = value


def cache_endpoint(
    cache_fn,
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
        cache_fn: ``(*args, **kwargs) -> TTLCache``. Both fixed-cache
            endpoints (``cache_fn=lambda *a, **kw: get_quote_cache()``) and
            per-frequency endpoints
            (``cache_fn=lambda code, period, **kw: get_history_cache(_freq(period))``)
            share the same signature.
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
        @cache_endpoint(get_x_cache, make_x_key, 'label')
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
            cache = cache_fn(*args, **kwargs)
            cache_key = key_builder(*args, **kwargs)
            if cache_key in cache:
                logger.info(f"[APICache] {hit_label} hit: {cache_key}")
                return cache[cache_key]
            result = func(*args, **kwargs)
            cache[cache_key] = result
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
    get_quote_cache. ``include_pools`` and ``trade_date`` default for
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
    different pools). 60s TTL via get_quote_cache.
    """
    return f"agent_market_recap:{flash_limit}:{include_boards}:{include_pools}"
