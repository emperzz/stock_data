"""manager.get_tick_trades — STOCK_TICK capability 路由契约。

spec 2026-10-12 §7: 单 provider (zhitu)、走 _with_failover、不开
empty_is_failure——停牌空日 ([], "") 是成功路径而非软失败。
"""

import pytest

from stock_data.data_provider.base import DataCapability, DataFetchError
from stock_data.data_provider.manager import DataFetcherManager


class _TickFetcher:
    name = "tick_fetcher"
    priority = 1
    supported_markets = {"csi"}
    supported_data_types = DataCapability.STOCK_TICK

    def __init__(self, rows=None, raises=None):
        self._rows = rows if rows is not None else [{"time": "09:30:00"}]
        self._raises = raises

    def get_tick_trades(self, code, trade_date):
        if self._raises:
            raise self._raises
        return self._rows


def _manager(fetcher):
    m = DataFetcherManager()
    m.add_fetcher(fetcher)
    return m


class TestManagerTickRouting:
    def test_returns_data_and_source(self):
        m = _manager(_TickFetcher())
        rows, source = m.get_tick_trades("600000", "2026-10-09")
        assert source == "tick_fetcher"
        assert rows == [{"time": "09:30:00"}]

    def test_empty_legitimate_day_is_success(self):
        """[] 是停牌真事实：走 ([], "") 成功路径，不抛错、不置 failure。

        source == "" 的断言是 persistence 回退署名（tick_daily
        _TICK_FETCHER_NAME）所依赖的另一半契约，必须钉住。
        """
        m = _manager(_TickFetcher(rows=[]))
        rows, source = m.get_tick_trades("600000", "2026-10-09")
        assert rows == []
        assert source == ""

    def test_fetcher_failure_raises_datafetcherror(self):
        m = _manager(_TickFetcher(raises=DataFetchError("upstream down")))
        with pytest.raises(DataFetchError):
            m.get_tick_trades("600000", "2026-10-09")

    def test_no_provider_raises(self):
        m = DataFetcherManager()
        with pytest.raises(DataFetchError):
            m.get_tick_trades("600000", "2026-10-09")
