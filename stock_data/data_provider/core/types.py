"""
Realtime types and utilities for stock data providers.
"""

import logging
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import RLock
from typing import Any

logger = logging.getLogger(__name__)


def safe_float(val: Any, default: float | None = None) -> float | None:
    """Safely convert value to float, handling None, NaN, inf, and string cases."""
    if val is None:
        return default
    try:
        if isinstance(val, str):
            val = val.strip()
            if val in ("", "-", "--", "nan", "None"):
                return default
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (ValueError, TypeError):
        return default


def safe_int(val: Any, default: int | None = None) -> int | None:
    """Safely convert value to int via float."""
    f_val = safe_float(val, None)
    if f_val is not None:
        return int(f_val)
    return default


class RealtimeSource(Enum):
    """Data source identifiers for realtime quotes."""

    TUSHARE = "tushare"
    AKSHARE = "akshare"
    YFINANCE = "yfinance"
    STOOQ = "stooq"
    ZHITU = "zhitu"
    TENCENT = "tencent"
    ZZSHARE = "zzshare"
    MYQUANT = "myquant"
    FUYAO = "FuyaoFetcher"
    FALLBACK = "fallback"


@dataclass
class UnifiedRealtimeQuote:
    """
    Unified realtime quote dataclass.

    All fetchers return this structure for realtime quotes.
    Missing fields are None.
    """

    code: str
    name: str = ""
    source: RealtimeSource = RealtimeSource.FALLBACK

    # Core price data
    price: float | None = None
    change_pct: float | None = None
    change_amount: float | None = None

    # Volume indicators
    volume: int | None = None
    volume_unit: str = "share"  # 恒为"share"（股）— spec §3.4
    amount: float | None = None
    volume_ratio: float | None = None
    turnover_rate: float | None = None
    amplitude: float | None = None

    # Price range
    open_price: float | None = None
    high: float | None = None
    low: float | None = None
    pre_close: float | None = None
    # Limit prices (涨跌停价). Populated by:
    #   - ZzshareFetcher: maps rt_k ``high_limit`` / ``low_limit``
    #   - TencentFetcher: maps field 47 / 48
    # Other fetchers (Akshare, Zhitu, Yfinance, Tushare, Myquant) do
    # NOT surface limit prices — leave None. Clients that derive
    # ``is_limit_up`` from price vs limit_up must handle None.
    limit_up: float | None = None
    limit_down: float | None = None

    # Valuation
    pe_ratio: float | None = None
    pb_ratio: float | None = None
    total_mv: float | None = None
    circ_mv: float | None = None

    # Providers can exclude a prior-session or preopen quote from today's K-line.
    can_supply_today_bar: bool = True
    as_of: datetime | None = field(default=None, repr=False, compare=False)


class CircuitBreaker:
    """
    Circuit breaker for data source protection.

    States:
    - CLOSED: Normal operation
    - OPEN: Failing, skip requests
    - HALF_OPEN: Probe after cooldown, allow limited requests

    Configuration via environment variables:
    - CB_FAILURE_THRESHOLD: failures before opening (default: 5)
    - CB_COOLDOWN_SECONDS: time before probing (default: 300)
    - CB_HALF_OPEN_MAX_CALLS: max calls in half-open (default: 1)

    Default ``failure_threshold`` was 3 prior to 2026-07-30; bumped to 5
    because a single ``/agent/indices/batch-profile`` call (3 indices ×
    3 frequencies = 9 calls) could simultaneously trip every
    INDEX_KLINE fetcher's CB into OPEN state. See the constructor
    comment for the rationale.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int | None = None,
        cooldown_seconds: float | None = None,
        half_open_max_calls: int | None = None,
    ):
        self.failure_threshold = int(
            os.getenv(
                "CB_FAILURE_THRESHOLD",
                # Default bumped 3 → 5 (2026-07-30). Rationale: a single
                # /agent/indices/batch-profile call fans out to 3 indices
                # × 3 frequencies = 9 K-line calls. With threshold=3, one
                # such call could simultaneously trip every INDEX_KLINE
                # fetcher's CB into OPEN state, producing persistent
                # "all fetchers fail" log spam for the next 5 minutes.
                # Bumping to 5 keeps the protective behavior on sustained
                # failures while raising the noise floor above the
                # batch-profile fan-out footprint. Still env-overridable.
                str(failure_threshold if failure_threshold is not None else 5),
            )
        )
        self.cooldown_seconds = float(
            os.getenv(
                "CB_COOLDOWN_SECONDS",
                str(cooldown_seconds if cooldown_seconds is not None else 300.0),
            )
        )
        self.half_open_max_calls = int(
            os.getenv(
                "CB_HALF_OPEN_MAX_CALLS",
                str(half_open_max_calls if half_open_max_calls is not None else 1),
            )
        )
        self._states: dict = {}
        self._lock = RLock()

    def _get_state(self, source: str) -> dict:
        """Get or create state for a source."""
        if source not in self._states:
            self._states[source] = {
                "state": self.CLOSED,
                "failures": 0,
                "last_failure_time": 0.0,
                "last_success_time": 0.0,
                "half_open_calls": 0,
            }
        return self._states[source]

    def is_available(self, source: str) -> bool:
        """Check if source can be called. Has side effects — increments counters and may
        transition OPEN→HALF_OPEN. Use ``snapshot_state()`` for read-only inspection."""
        with self._lock:
            state = self._get_state(source)
            now = time.time()

            if state["state"] == self.CLOSED:
                return True

            if state["state"] == self.OPEN:
                elapsed = now - state["last_failure_time"]
                if elapsed >= self.cooldown_seconds:
                    state["state"] = self.HALF_OPEN
                    state["half_open_calls"] = 0
                    state["last_failure_time"] = now
                    logger.info(f"[CircuitBreaker] {source} cooling complete, probing")
                else:
                    return False

            if state["state"] == self.HALF_OPEN:
                if state["half_open_calls"] < self.half_open_max_calls:
                    state["half_open_calls"] += 1
                    return True
                elapsed = now - state["last_failure_time"]
                if elapsed >= self.cooldown_seconds:
                    state["half_open_calls"] = 1
                    state["last_failure_time"] = now
                    return True
                return False

            return True

    def snapshot_state(self, source: str) -> dict:
        """Read-only snapshot of a source's state. Safe to call from health probes —
        does NOT transition states or increment counters, unlike ``is_available()``.

        Returns a dict with keys: state, available, failures, last_success_time,
        last_failure_time. ``available`` reflects what ``is_available()`` would
        return WITHOUT applying its side effects.
        """
        with self._lock:
            state = self._get_state(source)
            now = time.time()
            current_state = state["state"]
            last_failure = state["last_failure_time"]

            # Mirror is_available()'s state-transition logic but DON'T mutate.
            if current_state == self.OPEN:
                elapsed = now - last_failure
                if elapsed >= self.cooldown_seconds:
                    current_state = self.HALF_OPEN
                    # Probe budget not consumed yet — would be available.
                    available = True
                else:
                    available = False
            elif current_state == self.HALF_OPEN:
                # If budget exhausted, would block (no transition here).
                if state["half_open_calls"] < self.half_open_max_calls:
                    available = True
                else:
                    elapsed = now - last_failure
                    available = elapsed >= self.cooldown_seconds
            else:  # CLOSED
                available = True

            return {
                "state": current_state,
                "available": available,
                "failures": state["failures"],
                "last_success_time": state["last_success_time"],
                "last_failure_time": last_failure,
            }

    def record_success(self, source: str) -> None:
        """Record successful call."""
        with self._lock:
            state = self._get_state(source)
            if state["state"] == self.HALF_OPEN:
                logger.info(f"[CircuitBreaker] {source} probe succeeded, recovering")
            state["state"] = self.CLOSED
            state["failures"] = 0
            state["half_open_calls"] = 0
            state["last_success_time"] = time.time()

    def record_failure(self, source: str) -> None:
        """Record failed call."""
        with self._lock:
            state = self._get_state(source)
            state["failures"] += 1
            state["last_failure_time"] = time.time()

            if state["state"] == self.HALF_OPEN:
                state["state"] = self.OPEN
                state["half_open_calls"] = 0
                logger.warning(f"[CircuitBreaker] {source} probe failed, staying open")
            elif state["failures"] >= self.failure_threshold:
                state["state"] = self.OPEN
                logger.warning(
                    f"[CircuitBreaker] {source} failed {state['failures']} times, opening circuit"
                )


# Global circuit breaker for realtime quotes. Imported directly by callers —
# the previous ``get_realtime_circuit_breaker()`` factory only added a
# no-op indirection over this module-level singleton.
# ``failure_threshold=5`` matches the new default (post-2026-07-30 bump).
REALTIME_CIRCUIT_BREAKER = CircuitBreaker(
    failure_threshold=5, cooldown_seconds=300.0, half_open_max_calls=1
)

# Dedicated CB for the all-market realtime quote path (Task 8).
# Separated from REALTIME_CIRCUIT_BREAKER (single-stock path) so that
# fetchers which legitimately don't support all-market quote
# (TencentFetcher / ZhituFetcher / TushareFetcher / MyquantFetcher —
# all per-code only, ABC default-raise) cannot trip the CB and break
# the single-stock /quote endpoint that depends on those fetchers'
# PE/PB enhancement fields. See plan §D1.
# ``failure_threshold=5`` matches the new default (post-2026-07-30 bump).
QUOTE_LIST_CIRCUIT_BREAKER = CircuitBreaker(
    failure_threshold=5, cooldown_seconds=300.0, half_open_max_calls=1
)

# Global circuit breaker for K-line data. ``failure_threshold=5``
# matches the new default (post-2026-07-30 bump); see the comment on
# ``CircuitBreaker.__init__`` for the rationale.
KLINE_CIRCUIT_BREAKER = CircuitBreaker(
    failure_threshold=5, cooldown_seconds=300.0, half_open_max_calls=1
)
