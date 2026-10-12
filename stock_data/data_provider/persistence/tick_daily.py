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
from datetime import date, datetime

from ..base import DataFetchError
from ..utils.normalize import normalize_stock_code
from . import db
from .db import get_connection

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


def get_ticks(stock_code: str, trade_date: str | None, manager) -> TickResult:
    """One day of normalized tick rows, with the date policy applied.

    Args:
        stock_code: any accepted variant; normalized internally (DB key
            and outbound calls always use the bare 6-digit form).
        trade_date: ``YYYY-MM-DD`` or None → resolved to the latest trade
            date ≤ today via the calendar.
        manager: DataFetcherManager for the ``get_tick_trades`` /
            ``get_trade_calendar`` legs.

    Raises:
        DataFetchError: upstream fetch failure, or the trade calendar not
            covering the queried date even after one warm-up (the calendar
            gate refuses to fake ``non_trading_day`` from either an empty
            or a stale calendar — D8 + review P1).
    """
    init_schema()
    from .trade_calendar import get_latest_trade_date_on_or_before, is_trade_date

    code = normalize_stock_code(stock_code)
    today = date.today().strftime("%Y-%m-%d")

    if trade_date is None:
        # 缺省解析要求日历覆盖到今天，否则会解析出过期日
        _ensure_calendar(manager, today)
        resolved = get_latest_trade_date_on_or_before(today)
        if resolved is None:  # defensive; _ensure_calendar already raised
            raise DataFetchError("trade calendar unavailable — cannot resolve default date")
        trade_date = resolved

    # ① 归档起点闸门：纯字符串比较，排在日历之前（空/陈旧日历也正确）。
    if trade_date < TICK_ARCHIVE_START:
        return TickResult(status="before_archive", date=trade_date)

    # ② 交易日闸门（日历须覆盖查询日）。
    _ensure_calendar(manager, trade_date)
    if not is_trade_date(trade_date):
        return TickResult(status="non_trading_day", date=trade_date)

    # ③ 当天 leg：永远实时，不读不写 DB（盘后定稿前是半成品，D5）。
    if trade_date == today:
        rows, tuple_source = manager.get_tick_trades(code, trade_date)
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
    rows, tuple_source = manager.get_tick_trades(code, trade_date)
    _write(code, trade_date, rows)
    return TickResult(
        status="ok",
        date=trade_date,
        ticks=rows,
        source=tuple_source or _TICK_FETCHER_NAME,
        finalized=True,
    )


def _ensure_calendar(manager, need_date: str) -> None:
    """Require the cached calendar to COVER ``need_date``; warm once if not.

    The calendar is a complete list of trade dates up to its latest row, so
    an absent day WITHIN coverage is a real non-trading fact — but an absent
    day beyond coverage (empty table, or a stale table from a long-running
    process past ``TRADE_CALENDAR_END_YEAR`` / an old backup restore) is
    UNKNOWN. Answering ``non_trading_day`` for the latter would publish
    "unknown" as a fact — the very thing spec D8 forbids, in its non-empty
    variant (review P1; staleness precedent: routes/calendar.py L58-60).

    Warm via ``manager.get_trade_calendar()`` (persists on success); if the
    table still doesn't cover ``need_date``, raise so the caller gets an
    honest 503 naming the calendar instead of a fake gate status.
    """
    from .trade_calendar import get_latest_cached_trade_date

    latest = get_latest_cached_trade_date()
    if latest is not None and latest >= need_date:
        return
    try:
        manager.get_trade_calendar()
    except Exception as e:
        logger.warning(f"[TickDaily] trade calendar warm-up failed (non-fatal here): {e}")
    latest = get_latest_cached_trade_date()
    if latest is None or latest < need_date:
        raise DataFetchError(
            f"trade calendar does not cover {need_date} (cached latest: {latest}) — "
            "cannot determine trading days; retry later or hit /api/v1/calendar to force a refresh"
        )


# Row shape persisted by _write; a blob that decodes cleanly but whose rows
# drifted (future fetcher-form change) is treated as a miss rather than
# blowing up TickTrade(**t) in the route forever (review P2-3).
_TICK_ROW_KEYS = frozenset({"time", "price", "volume", "side"})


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
    if not all(isinstance(r, dict) and r.keys() >= _TICK_ROW_KEYS for r in rows):
        logger.warning(
            f"[TickDaily] payload row-shape drift for {stock_code} {trade_date}, treating as miss"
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
