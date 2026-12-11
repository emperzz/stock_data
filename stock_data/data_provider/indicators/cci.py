"""
CCI — Commodity Channel Index.

    TP     = (high + low + close) / 3
    MA_TP  = SMA(TP, period)
    MD     = mean(|TP[i] - MA_TP|) for i in window  (mean deviation)
    CCI    = (TP - MA_TP) / (0.015 * MD)

Default period = 14. Needs OHLC.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from .types import OHLCV


def calcCCI(  # noqa: N802
    bars: list[OHLCV],
    options: dict[str, Any] | None = None,
) -> list[dict[str, float | None]]:
    options = options or {}
    period: int = int(options.get("period", 14))
    if period <= 0:
        raise ValueError(f"period must be > 0, got {period}")

    window: deque[float] = deque(maxlen=min(period, len(bars)))
    out: list[dict[str, float | None]] = []
    for bar in bars:
        h = bar.get("high")
        low = bar.get("low")
        c = bar.get("close")
        if h is None or low is None or c is None:
            window.clear()
        else:
            window.append((h + low + c) / 3.0)

        if len(window) < period:
            out.append({"cci": None})
            continue
        ma = sum(window) / period
        md = sum(abs(v - ma) for v in window) / period
        if md == 0:
            out.append({"cci": None})
            continue
        cci = (window[-1] - ma) / (0.015 * md)
        out.append({"cci": round(cci, 2)})

    return out


__all__ = ["calcCCI"]
