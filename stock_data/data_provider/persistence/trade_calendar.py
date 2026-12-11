"""
SQLite persistence for trade calendar.

Provides persistent storage for A-share trade calendar data.

NEW helpers (added during persistence refactor):
- is_trade_date(date_str) — boolean check, used by routes to determine "current trading day"
- get_latest_trade_date_on_or_before(date_str) — used as the default query_date fallback
  when the user does not pass an explicit date and today is not a trade day.
"""

import logging
from datetime import date, datetime, timedelta

from . import db
from .db import get_connection

logger = logging.getLogger(__name__)

_schema_initialized_paths: set[str] = set()

# Some calendars include weekdays before the first mainland exchange opened.
FIRST_A_SHARE_TRADE_DATE = date(1990, 12, 19)
# The legacy calendar starting before the exchange opened also included
# historical weekdays that are absent from both the Akshare and fuyao calendars.
_LEGACY_CALENDAR_RELIABLE_FROM = "2013-01-01"


def init_schema() -> None:
    """Initialize the trade calendar table.

    Idempotent — DDL is skipped for DB paths we've already initialized
    in this process. ``reset_all()`` clears the set so a full reset
    re-runs the DDL against the current path.
    """
    # Call via `db.get_db_path` (module attribute) rather than the local
    # `from .db import get_db_path` binding, so monkeypatching `db.get_db_path`
    # in tests actually takes effect here.
    path = str(db.get_db_path())
    if path in _schema_initialized_paths:
        return
    _schema_initialized_paths.add(path)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_calendar (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_date TEXT NOT NULL UNIQUE,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_trade_date ON trade_calendar(trade_date)")
    conn.commit()
    logger.info("[StockCache] Trade calendar table initialized")


def get_cached_calendar() -> tuple[list, str]:
    """
    Get all cached trade dates.

    Returns:
        Tuple of (dates, origin) where ``origin`` is ``"persistence"``
        when the cache has any rows, and ``""`` when the cache is empty.
    """
    init_schema()

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT trade_date FROM trade_calendar ORDER BY trade_date ASC")
    dates = [row["trade_date"] for row in cursor.fetchall()]
    origin = "persistence" if dates else ""
    return dates, origin


def update_cached_calendar(dates: list, *, preserve_coverage: bool = False) -> int:
    """Atomic full-replace of the trade calendar cache.

    Deletes all existing rows, then inserts the provided dates.
    This ensures stale dates (e.g. removed holidays) are cleaned up.

    Args:
        dates: List of trade dates as strings (YYYY-MM-DD)
        preserve_coverage: Reject a narrower fallback snapshot atomically.

    Returns:
        Number of dates inserted, or zero if no snapshot was accepted.
    """
    if not dates:
        return 0

    init_schema()

    conn = get_connection()
    try:
        with conn:
            cursor = conn.cursor()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if preserve_coverage:
                cursor.execute("BEGIN IMMEDIATE")
                existing = [
                    row[0]
                    for row in cursor.execute(
                        "SELECT trade_date FROM trade_calendar ORDER BY trade_date"
                    )
                ]
                if existing:
                    first_trade = FIRST_A_SHARE_TRADE_DATE.isoformat()
                    first = next((day for day in existing if day >= first_trade), None)
                    if first is not None and (min(dates) > first or max(dates) < existing[-1]):
                        return 0
                    trusted_from = (
                        _LEGACY_CALENDAR_RELIABLE_FROM if existing[0] < first_trade else first_trade
                    )
                    if {day for day in existing if day >= trusted_from}.difference(dates):
                        return 0
            cursor.execute("DELETE FROM trade_calendar")

            cursor.executemany(
                "INSERT INTO trade_calendar (trade_date, updated_at) VALUES (?, ?)",
                [(date, now) for date in dates],
            )

            logger.info(f"[StockCache] Replaced trade calendar with {len(dates)} dates")
            return len(dates)
    except Exception as e:
        logger.error(f"[StockCache] Calendar update failed: {e}")
        raise


def get_latest_cached_trade_date() -> str | None:
    """
    Get the latest trade date in the cache.

    Returns:
        Latest trade date as string (YYYY-MM-DD), or None if empty.
    """
    init_schema()

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT trade_date FROM trade_calendar ORDER BY trade_date DESC LIMIT 1")
    row = cursor.fetchone()
    return row["trade_date"] if row else None


# ---------------------------------------------------------------------------
# New helpers used by the /pools endpoint to support the
# "current trading day vs historical" routing decision.
# ---------------------------------------------------------------------------


def is_trade_date(date_str: str) -> bool:
    """True iff the given YYYY-MM-DD is in the cached A-share trade calendar.

    Returns False when the table is empty (no calendar data loaded yet).
    """
    init_schema()
    conn = get_connection()
    row = conn.execute(
        "SELECT 1 FROM trade_calendar WHERE trade_date = ? LIMIT 1",
        (date_str,),
    ).fetchone()
    return row is not None


def get_trade_date_before(date_str: str, sessions: int) -> str | None:
    """Find the Nth prior session when this calendar covers the requested date."""
    init_schema()
    row = get_connection().execute(
        """
        SELECT trade_date FROM trade_calendar
        WHERE trade_date < ? AND (SELECT MAX(trade_date) FROM trade_calendar) >= ?
        ORDER BY trade_date DESC LIMIT 1 OFFSET ?
        """,
        (date_str, date_str, sessions - 1),
    ).fetchone()
    return row[0] if row else None


def get_latest_trade_date_on_or_before(date_str: str) -> str | None:
    """Return the most recent cached trade_date <= date_str, or None.

    Used as the default query_date fallback when the user doesn't pass a date
    and today itself is not a trade day (e.g. weekend or holiday).
    """
    init_schema()
    conn = get_connection()
    row = conn.execute(
        "SELECT MAX(trade_date) FROM trade_calendar WHERE trade_date <= ?",
        (date_str,),
    ).fetchone()
    if row is None:
        return None
    return row[0] if row[0] else None


def get_covered_trade_date_on_or_before(date_str: str) -> str | None:
    """Resolve the last trade session only when the cache covers the query day.

    The oldest and newest rows bound the provider's published sessions. An
    immediately following Saturday or Sunday can also resolve to Friday.
    Read the bounds and the resolved date from the same SQLite snapshot.
    """
    init_schema()
    first, last, resolved = get_connection().execute(
        """
        SELECT (SELECT MIN(trade_date) FROM trade_calendar),
               (SELECT MAX(trade_date) FROM trade_calendar),
               (SELECT MAX(trade_date) FROM trade_calendar WHERE trade_date <= ?)
        """,
        (date_str,),
    ).fetchone()
    if first is None or date_str < first:
        return None
    if date_str <= last:
        return resolved

    last_date = date.fromisoformat(last)
    day = date.fromisoformat(date_str)
    if last_date.weekday() == 4 and day <= last_date + timedelta(days=2):
        return resolved
    return None


def cached_trade_dates_in_range(start: str, end: str) -> set[str]:
    """Known trading sessions in an inclusive ISO date range."""
    init_schema()
    rows = get_connection().execute(
        "SELECT trade_date FROM trade_calendar WHERE trade_date BETWEEN ? AND ?", (start, end)
    )
    return {row[0] for row in rows}
