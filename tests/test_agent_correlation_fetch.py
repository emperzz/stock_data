"""Tests for stock/board fetch wrappers.

Post days-removal (Plan §3.1): the fetchers take explicit ``start_date`` /
``end_date`` — the route converts its calendar-day ``days`` into a date
window before calling them.
"""

from unittest.mock import MagicMock

import pandas as pd
import pytest

from stock_data.api.routes import agent_correlation as ac

START = "2026-01-01"
END = "2026-01-08"


@pytest.fixture
def mock_manager():
    mgr = MagicMock()
    return mgr


def _patch_manager(monkeypatch, mgr):
    # Patch the route module's `get_manager` symbol — the fetcher helpers
    # and the route handler both call it. Mirrors test_agent_endpoints.py:706-716.
    monkeypatch.setattr(ac, "get_manager", lambda: mgr)


def test_fetch_stock_series_returns_close_series(monkeypatch, mock_manager):
    df = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=5, freq="D"),
            "close": [100.0, 101.5, 102.0, 99.5, 100.5],
        }
    )
    mock_manager.get_kline_data.return_value = (df, "tushare")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_stock_series("SH600519", START, END, frequency="d")
    assert reason is None
    assert s is not None and len(s) == 5
    assert abs(s.iloc[0] - 100.0) < 1e-9
    # normalize_stock_code canonicalized to bare 6-digit
    called = mock_manager.get_kline_data.call_args.kwargs
    assert called["stock_code"] == "600519"
    assert called["start_date"] == START
    assert called["end_date"] == END
    assert called["frequency"] == "d"
    # asset="stock" must be passed to disambiguate from index codes
    assert called["asset"] == "stock"


def test_fetch_stock_series_reads_canonical_date_column(monkeypatch, mock_manager):
    # Real manager output standardizes on `date` (STANDARD_COLUMNS — Baostock
    # serves stock K-line here). A RangeIndex must never be misread as dates.
    df = pd.DataFrame(
        {
            "code": ["600519"] * 3,
            "date": ["2026-01-02", "2026-01-03", "2026-01-06"],
            "close": [100.0, 101.5, 102.0],
        }
    )
    mock_manager.get_kline_data.return_value = (df, "baostock")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_stock_series("600519", START, END, frequency="d")
    assert reason is None
    assert s is not None and len(s) == 3
    assert s.index[0] == pd.Timestamp("2026-01-02")  # real dates, not 1970
    assert s.index.is_unique


def test_fetch_stock_series_returns_none_on_data_fetch_error(monkeypatch, mock_manager):
    from stock_data.data_provider.base import DataFetchError

    mock_manager.get_kline_data.side_effect = DataFetchError("upstream down")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_stock_series("600519", START, END, frequency="d")
    assert s is None and name is None
    assert reason == "data_unavailable"


def test_fetch_stock_series_returns_none_on_empty_df(monkeypatch, mock_manager):
    mock_manager.get_kline_data.return_value = (pd.DataFrame(), "tushare")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_stock_series("600519", START, END, frequency="d")
    assert s is None and name is None
    assert reason == "empty"


def test_fetch_stock_series_returns_none_on_too_short(monkeypatch, mock_manager):
    # 1 bar → spec §3.4 "fewer than 2 rows" per-item failure
    df = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=1, freq="D"),
            "close": [100.0],
        }
    )
    mock_manager.get_kline_data.return_value = (df, "tushare")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_stock_series("600519", START, END, frequency="d")
    assert s is None and name is None
    assert reason == "too_short"


def test_fetch_board_series_returns_close_series(monkeypatch, mock_manager):
    rows = [
        {"date": "2026-01-01", "close": 1000.0},
        {"date": "2026-01-02", "close": 1010.0},
        {"date": "2026-01-03", "close": 1005.0},
    ]
    mock_manager.get_board_history.return_value = (rows, "ths")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_board_series("885595", "ths", START, END, frequency="d")
    assert reason is None
    assert s is not None and len(s) == 3
    called = mock_manager.get_board_history.call_args.kwargs
    assert called["board_code"] == "885595"
    assert called["source"] == "ths"
    assert called["start_date"] == START
    assert called["end_date"] == END
    assert called["frequency"] == "d"


def test_ths_minute_fetch_requests_enough_bars_for_the_date_window(monkeypatch, mock_manager):
    def board_history(**kwargs):
        rows = [
            {"date": "2026-01-06 14:55", "close": 1000.0},
            {"date": "2026-01-06 15:00", "close": 1010.0},
        ]
        rows += [
            {"date": str(t), "close": 1020.0}
            for t in pd.date_range("2026-01-07 09:35", periods=30, freq="5min")
        ]
        return rows[-kwargs["days"] :], "ths"

    mock_manager.get_board_history.side_effect = board_history
    _patch_manager(monkeypatch, mock_manager)

    bars, _, error = ac._fetch_board_series("885595", "ths", START, END, frequency="5m")

    assert error is None
    assert bars.index.min() == pd.Timestamp("2026-01-06 14:55")


def test_fetch_board_series_returns_empty_when_no_date_column(monkeypatch, mock_manager):
    # Rows missing the date column must not fall back to df.columns[0]
    # (e.g. "close" as index) — that would fabricate a garbage series.
    rows = [{"close": 1000.0}, {"close": 1010.0}]
    mock_manager.get_board_history.return_value = (rows, "ths")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_board_series("885595", "ths", START, END, frequency="d")
    assert s is None and name is None
    assert reason == "empty"


def test_fetch_board_series_returns_none_on_data_fetch_error(monkeypatch, mock_manager):
    from stock_data.data_provider.base import DataFetchError

    mock_manager.get_board_history.side_effect = DataFetchError("ths timeout")
    _patch_manager(monkeypatch, mock_manager)
    s, name, reason = ac._fetch_board_series("885595", "ths", START, END, frequency="d")
    assert s is None and name is None
    assert reason == "data_unavailable"
