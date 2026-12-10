"""SQLite persistence for 逐笔成交 (per-stock, per-day tick trades).

Date policy lives HERE and only here (the pool_daily precedent, spec
2026-10-12 §3): the ``before_archive`` string gate, the trade-calendar
gate (with one-shot warm-up and an explicit refusal to fake
``non_trading_day`` from an empty calendar — D8), the never-persisted
today leg, and the lazy write-once history leg.

Storage shape (spec D4): ONE row per (stock_code, trade_date) holding a
zlib-compressed JSON of the normalized tick list. The only access unit
is "a whole day" — aggregation (price histograms etc.) is client-side,
so SQL-level per-row slicing would have no consumer, and per-tick rows
would just multiply write/read/storage for nothing.

Immutability: historical trading days are final once the date rolls over
(the upstream 盘后任务 finalizes nightly; a next-day request reads the
ARCHIVED endpoint, never the live one). The today leg therefore reads
and writes NO db at all. Accepted residual risk (spec D5): a first-ever
request for "yesterday" arriving before upstream finalization (small
post-midnight window) persists an incomplete day; no time gate in v1.

Corrupted blobs self-heal: decode failure or ``row_count`` mismatch →
treated as a miss → refetched and overwritten (spec P2-5), so one bad
row can never poison (code, date) into a permanent 500.
"""

import json
import logging
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from sys import float_info

from ..base import DataFetchError
from ..utils.market_time import is_tick_time, shanghai_today
from ..utils.normalize import normalize_stock_code
from . import db
from .db import get_connection
from .trade_calendar import get_covered_trade_date_on_or_before

logger = logging.getLogger(__name__)

# First day covered by upstream's zbjy history archive (doc + 2026-10-12
# live probe: earlier dates answer HTTP 200 + {"error": "404:历史数据…"}).
# "No data exists upstream" — NOT "nobody traded"; keep it distinct from a
# non-trading day (spec §4.2 three-state rule).
TICK_ARCHIVE_START = "2026-08-13"

# 停牌空日时 manager tuple 的 source 是 ""（([], "") 成功路径），署名回退到
# 该常量。Casing 遵循 /stocks/* 家族的 CamelCase fetcher.name 惯例
# （docs/source-tracking.md 2026-10-08 注，test_routes.py 钉住）。
_TICK_FETCHER_NAME = "ZhituFetcher"

_schema_initialized_paths: set[str] = set()


@dataclass(frozen=True)
class TickResult:
    """Outcome of the date-policy decision + persistence read/write.

    ``status``: ``"ok"`` | ``"non_trading_day"`` | ``"before_archive"``.
    ``source``: fetcher name (CamelCase, stocks-family convention — the
    manager tuple's source when non-empty, ``_TICK_FETCHER_NAME`` fallback
    for a legitimate empty day whose tuple is ``([], "")``),
    ``"persistence"`` on a DB hit, ``None`` on gate statuses (no serving
    fetcher exists; spec D9).
    ``finalized``: True for a historical ``ok`` day, False for the today
    leg, None on gate statuses.
    ``date``: the RESOLVED ``YYYY-MM-DD`` the result describes (input
    None → latest trade date ≤ today); the route echoes it verbatim.
    """

    status: str
    date: str
    ticks: list[dict] = field(default_factory=list)
    source: str | None = None
    finalized: bool | None = None


def init_schema() -> None:
    """Initialize the tick_daily table (idempotent, per-DB-path guarded).

    Registered in BOTH ``persistence.init_schema()`` and the
    ``reset_all()`` guard-clear tuple — the latter is load-bearing:
    reset_all's sqlite_master scan drops this table, and without clearing
    our path guard the re-create would silently no-op, leaving every
    later read to 500 with "no such table".
    """
    # Call via `db.get_db_path` (module attribute) rather than the local
    # binding, so monkeypatching `db.get_db_path` in tests takes effect.
    path = str(db.get_db_path())
    if path in _schema_initialized_paths:
        return
    _schema_initialized_paths.add(path)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tick_daily (
            stock_code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            payload    BLOB    NOT NULL,
            row_count  INTEGER NOT NULL,
            updated_at TEXT    NOT NULL,
            PRIMARY KEY (stock_code, trade_date)
        )
    """)
    conn.commit()
    logger.info(f"[TickDaily] Database initialized at {db.get_db_path()}")


def get_ticks(
    stock_code: str, trade_date: str | None, manager, *, market_date: str | None = None
) -> TickResult:
    """One day of normalized tick rows, with the date policy applied.

    Args:
        stock_code: any accepted variant; normalized internally (DB key
            and outbound calls always use the bare 6-digit form).
        trade_date: ``YYYY-MM-DD`` or None → resolved to the latest trade
            date ≤ today via the calendar.
        manager: DataFetcherManager for the ``get_tick_trades`` /
            ``get_trade_calendar`` legs.
        market_date: Shanghai date at the start of the request, when supplied.

    Raises:
        DataFetchError: upstream fetch failure, or the trade calendar not
            covering the queried date even after one warm-up (the calendar
            gate refuses to fake ``non_trading_day`` from either an empty
            or a stale calendar — D8 + review P1).
    """
    code = normalize_stock_code(stock_code)
    today = market_date or shanghai_today()

    # ① 归档起点闸门：纯字符串比较，排在日历之前（空/陈旧日历也正确）。
    if trade_date is not None and trade_date < TICK_ARCHIVE_START:
        return TickResult(status="before_archive", date=trade_date)

    # ② 交易日闸门（日历须覆盖查询日）。
    resolved = _resolve_calendar_date(manager, trade_date or today)
    if trade_date is not None and trade_date != resolved:
        return TickResult(status="non_trading_day", date=trade_date)
    trade_date = resolved
    if trade_date < TICK_ARCHIVE_START:
        return TickResult(status="before_archive", date=trade_date)

    # ③ 当天 leg：永远实时，不读不写 DB（盘后定稿前是半成品，D5）。
    if trade_date == today:
        rows, tuple_source = manager.get_tick_trades(code, trade_date, today)
        return TickResult(
            status="ok",
            date=trade_date,
            ticks=rows,
            source=tuple_source or _TICK_FETCHER_NAME,
            finalized=False,
        )

    # ④ 历史 leg：DB 先行 → miss 拉上游 → 落盘。
    cached = _read(code, trade_date)
    if cached is not None:
        return TickResult(
            status="ok", date=trade_date, ticks=cached, source="persistence", finalized=True
        )
    rows, tuple_source = manager.get_tick_trades(code, trade_date, today)
    _write(code, trade_date, rows)
    return TickResult(
        status="ok",
        date=trade_date,
        ticks=rows,
        source=tuple_source or _TICK_FETCHER_NAME,
        finalized=True,
    )


def _resolve_calendar_date(manager, need_date: str) -> str:
    """Find the latest session within coverage, refreshing the calendar once."""
    resolved = get_covered_trade_date_on_or_before(need_date)
    if resolved is not None:
        return resolved
    try:
        manager.get_trade_calendar()
    except Exception as e:
        logger.warning(f"[TickDaily] trade calendar warm-up failed (non-fatal here): {e}")
    resolved = get_covered_trade_date_on_or_before(need_date)
    if resolved is None:
        raise DataFetchError(
            f"trade calendar does not cover {need_date} — "
            "cannot determine trading days; retry later or hit /api/v1/calendar to force a refresh"
        )
    return resolved


_TICK_ROW_KEYS = frozenset({"time", "price", "volume", "side"})


def _valid_tick(row: object) -> bool:
    if not isinstance(row, dict) or not _TICK_ROW_KEYS.issubset(row):
        return False
    price = row["price"]
    volume = row["volume"]
    return (
        is_tick_time(row["time"])
        and type(price) in (int, float)
        and 0 < price <= float_info.max
        and type(volume) is int
        and volume >= 0
        and row["side"] in ("buy", "sell", "neutral")
    )


def _read(stock_code: str, trade_date: str) -> list[dict] | None:
    """Whole-day normalized ticks, or None (miss / self-healable damage)."""
    init_schema()
    conn = get_connection()
    row = conn.execute(
        "SELECT payload, row_count FROM tick_daily WHERE stock_code = ? AND trade_date = ?",
        (stock_code, trade_date),
    ).fetchone()
    if row is None:
        return None
    try:
        rows = json.loads(zlib.decompress(bytes(row["payload"])).decode("utf-8"))
    except Exception as e:
        logger.warning(
            f"[TickDaily] corrupt payload for {stock_code} {trade_date}, treating as miss: {e}"
        )
        return None
    if not isinstance(rows, list) or len(rows) != row["row_count"]:
        logger.warning(
            f"[TickDaily] payload/row_count mismatch for {stock_code} {trade_date}, treating as miss"
        )
        return None
    if not all(_valid_tick(row) for row in rows):
        logger.warning(
            f"[TickDaily] invalid payload row for {stock_code} {trade_date}, treating as miss"
        )
        return None
    return rows


def _write(stock_code: str, trade_date: str, rows: list[dict]) -> None:
    """Persist one finalized day. INSERT OR REPLACE = idempotent under
    concurrent misses (both legs fetch the same finalized data)."""
    init_schema()
    payload = zlib.compress(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO tick_daily "
            "(stock_code, trade_date, payload, row_count, updated_at) VALUES (?, ?, ?, ?, ?)",
            (stock_code, trade_date, payload, len(rows), now),
        )
