"""
SQLite persistence for stock lists.

Provides persistent storage for stock listing data to avoid repeated
upstream API calls which are slow and may fail.
"""

import logging
from datetime import datetime

from . import db
from ._refresh import DailyRefreshTracker
from .db import get_connection, get_db_path

logger = logging.getLogger(__name__)

_refresh_tracker = DailyRefreshTracker()
_schema_initialized_paths: set[str] = set()


def _normalize_exchange(value: str | None) -> str | None:
    """归一化各 fetcher 返回的交易所标识。

    Zhitu 返回 ``"sh"``/``"sz"``；Myquant 返回 ``"SHSE"``/``"SZSE"``；
    其它 fetcher 不返回该字段（入参 None）。

    Returns:
        归一化后的 2 字母大写代码 (``"SH"``/``"SZ"``/``"BJ"``)；
        空 / None 返回 None；未知值返回 strip + upper 后原样。
    """
    if not value:
        return None
    v = value.strip().upper()
    if v in ("SH", "SHSE", "SSE"):
        return "SH"
    if v in ("SZ", "SZSE"):
        return "SZ"
    if v in ("BJ", "BSE"):
        return "BJ"
    return v


def init_schema() -> None:
    """Initialize the database schema and normalize legacy A-share codes.

    Idempotent — DDL is skipped for DB paths we've already initialized
    in this process. Tests that swap the DB path via ``db.get_db_path``
    therefore trigger a fresh init against the new path (rather than
    hitting ``no such table: stock_list``). ``reset_all()`` clears the
    set so a full reset re-runs the DDL against the current path.
    """
    # Call via `db.get_db_path` (module attribute) rather than the local
    # `from .db import get_db_path` binding, so monkeypatching `db.get_db_path`
    # in tests actually takes effect here.
    path = str(db.get_db_path())
    if path in _schema_initialized_paths:
        return
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS stock_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            market TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            exchange TEXT,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(market, code)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_market ON stock_list(market)
    """)

    # Older Zhitu refreshes stored exchange suffixes in the A-share code.
    # Keep an existing canonical row if both forms are present.
    legacy_a_share = """
        market = 'csi'
        AND code GLOB '[0-9][0-9][0-9][0-9][0-9][0-9].??'
        AND upper(substr(code, 8)) IN ('SH', 'SZ', 'SS', 'BJ')
    """
    with conn:
        cursor.execute(
            f"UPDATE OR IGNORE stock_list SET code = substr(code, 1, 6) WHERE {legacy_a_share}"
        )
        cursor.execute(f"DELETE FROM stock_list WHERE {legacy_a_share}")

    _schema_initialized_paths.add(path)
    logger.info(f"[StockCache] Database initialized at {get_db_path()}")


def _fetch_from_upstream(public_market: str, manager) -> tuple[list, str]:
    """Fetch stock list from upstream fetchers via the manager wrapper.

    The public_market (``csi``/``hk``/``us``) is passed to
    ``manager.get_all_stocks`` as-is, since capability-based routing
    in the manager uses the fetcher's ``supported_markets`` (which
    declares ``"csi"`` for A-shares). The fetcher itself is
    responsible for translating to its own internal tag if its
    underlying API needs it (e.g. akshare's ``ak.stock_info_a_code_name``
    treats the call as A-share without a market param).

    Returns:
        Tuple of ``(stocks, fetcher_name)``. ``fetcher_name`` is the
        name of the fetcher that returned the data (e.g. ``"akshare"``),
        or ``""`` if every fetcher returned an empty list. ``stocks``
        is always a list (never ``None``) — the manager wrapper
        returns ``None`` to signal total failure, which we normalize
        to an empty list here for the persistence layer.
    """
    stocks, fetcher_source = manager.get_all_stocks(public_market)
    if stocks is None:
        stocks = []
    return stocks, fetcher_source


def get_stock_list(market: str, refresh: bool = False, *, manager) -> tuple[list, str]:
    """
    Get stock list with automatic refresh.

    - No local cache -> fetch from upstream and cache
    - First call of the day -> force refresh
    - refresh=True -> force refresh
    - Otherwise, or when the upstream returns no list -> return cached data

    Args:
        market: Public market tag (csi/hk/us). A-shares are ``csi`` —
            the legacy ``cn`` tag is an internal fetcher convention
            and is converted transparently at the fetcher call site.
        refresh: If True, force refresh from upstream
        manager: DataFetcherManager instance. Required keyword-only —
            every production caller already has one (routes/api routes
            fetch via ``get_manager()``). Making this required removes
            a persistence→manager layer-inversion anti-pattern.

    Returns:
        Tuple of ``(stocks, origin)`` where ``origin`` is:
          - the fetcher name (e.g. ``"akshare"``) when the data was
            freshly fetched from a fetcher,
          - ``"persistence"`` when the data was read from the SQLite
            cache.
        ``stocks`` is a list of stock dicts:
        ``[{"code": "600519", "name": "贵州茅台"}, ...]``
    """
    init_schema()

    # DB cache key uses the public tag (csi) for stable on-disk layout.
    public_market = market

    needs_refresh = refresh or _refresh_tracker.is_first_call(public_market)

    if not needs_refresh:
        cached = _read_from_db(public_market)
        if cached:
            return cached, "persistence"

    stocks, fetcher_source = _fetch_from_upstream(public_market, manager)
    if stocks:
        update_cached_stocks(public_market, stocks)
        logger.info(f"[StockCache] Refreshed {len(stocks)} stocks for market={public_market}")
        return stocks, fetcher_source

    cached = _read_from_db(public_market)
    return (cached, "persistence") if cached else (stocks, fetcher_source)


def get_stock_name(code: str, market: str | None = None, manager=None) -> str:
    """
    Get stock name from persistence by code.

    Args:
        code: Stock code (e.g., 600519, AAPL, HK00700)
        market: Market tag (csi/hk/us). If None, inferred from code.
        manager: DataFetcherManager instance. If provided and DB misses,
            triggers a stock-list refresh to auto-warm the DB, then retries.

    Returns:
        Stock name or empty string if not found.
    """
    from ..utils.normalize import market_tag, normalize_stock_code

    normalized = normalize_stock_code(code)
    if market is None:
        market = market_tag(normalized)

    name = _get_stock_name_from_db(normalized, market)
    if name:
        return name

    # DB miss — try auto-warming via manager if available. Delegate to the
    # persistence-level ``get_stock_list`` helper, which handles both the
    # upstream fetch and the ``update_cached_stocks`` write. (Previously this
    # called ``manager.get_stock_list(...)``, a method that does not exist on
    # ``DataFetcherManager``; the resulting ``AttributeError`` was silently
    # swallowed by ``except Exception: pass``, leaving the DB unwarmed and
    # turning every cold-DB request into a 400 with the misleading "Index {code}
    # is not supported" message.)
    if manager is not None:
        try:
            get_stock_list(market, manager=manager)  # auto-warm DB
            name = _get_stock_name_from_db(normalized, market)
        except Exception:
            pass

    return name or ""


def _get_stock_name_from_db(code: str, market: str) -> str:
    """Query single stock name from DB efficiently."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM stock_list WHERE market = ? AND code = ?",
        (market, code),
    )
    row = cursor.fetchone()
    return row["name"] if row else ""


def _read_from_db(market: str) -> list:
    """Read stock list from database."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT code, name, exchange, updated_at
           FROM stock_list WHERE market = ? ORDER BY code""",
        (market,),
    )
    rows = cursor.fetchall()
    return [
        {
            "code": row["code"],
            "name": row["name"],
            "exchange": row["exchange"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def get_cached_stocks(market: str) -> list:
    """
    Get cached stocks for a market (backward compatible).

    Returns cached data without daily-refresh logic.
    Use get_stock_list() for daily-refresh aware fetching.
    """
    init_schema()
    return _read_from_db(market)


def update_cached_stocks(market: str, stocks: list) -> int:
    """Update cached stocks for a market.

    Args:
        market: Market type (csi/hk/us)
        stocks: List of dicts. Required keys: ``code``, ``name``.
            Optional key ``exchange`` — passed through ``_normalize_exchange``
            before write (so callers can pass Zhitu ``"sh"`` / Myquant
            ``"SHSE"`` / etc. without pre-normalizing).

    Returns:
        Number of stocks inserted/updated.
    """
    if not stocks:
        return 0

    init_schema()

    conn = get_connection()
    try:
        with conn:
            cursor = conn.cursor()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Delete stale rows for this market before inserting fresh data
            cursor.execute("DELETE FROM stock_list WHERE market = ?", (market,))

            cursor.executemany(
                """INSERT OR REPLACE INTO stock_list
                   (market, code, name, exchange, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        market,
                        stock["code"],
                        stock["name"],
                        _normalize_exchange(stock.get("exchange")),
                        now,
                    )
                    for stock in stocks
                ],
            )

            logger.info(f"[StockCache] Updated {len(stocks)} stocks for market={market}")
            return len(stocks)
    except Exception as e:
        logger.error(f"[StockCache] Update failed: {e}")
        raise
