"""ZhituFetcher.get_tick_trades — 逐笔成交 fetcher 单元测试。

Fixture payloads mirror the REAL upstream responses probed 2026-10-12
(see docs/superpowers/specs/2026-10-12-zhitu-tick-trades-design.md §2):
- success is a JSON list of {d,t,v,p,ts}; v in 股, p in 元;
- actual upstream order is ASCENDING (docs claim descending — untrusted);
- rows exist after 15:00 (盘后固定价格交易时段), kept verbatim;
- every error is HTTP 200 + JSON dict {"error": "404:..."} (GBK text).
"""

from unittest.mock import MagicMock, patch

import pytest
import requests

from stock_data.data_provider.base import DataCapability, DataFetchError
from stock_data.data_provider.fetchers import zhitu_fetcher as zf
from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher

# Fixed "today" for URL-branch tests.
TODAY = "2026-10-12"
HIST_DATE = "2026-10-09"

# Probe-realistic HS payload (600000, excerpt; ascending like the real API).
_HS_PROBE_ROWS = [
    {"d": "2026-10-09", "t": "09:15:03", "v": 18100, "p": 9.7, "ts": 0},
    {"d": "2026-10-09", "t": "09:15:06", "v": 19100, "p": 9.7, "ts": 1},
    {"d": "2026-10-09", "t": "14:57:00", "v": 3500, "p": 9.66, "ts": 1},
    {"d": "2026-10-09", "t": "15:00:00", "v": 668800, "p": 9.67, "ts": 2},
    {"d": "2026-10-09", "t": "15:28:46", "v": 4000, "p": 9.54, "ts": 2},
    {"d": "2026-10-09", "t": "15:29:28", "v": 2000, "p": 9.54, "ts": 2},
]


@pytest.fixture
def fetcher(monkeypatch):
    f = ZhituFetcher()
    monkeypatch.setattr(f, "_token", "test_token")
    return f


@pytest.fixture
def fixed_today(monkeypatch):
    monkeypatch.setattr(zf, "shanghai_today", lambda: TODAY)


def _mock_json(payload):
    """Patch utils.http.requests.get to return the given JSON payload.

    Returns the mock so tests can assert the requested URL.
    """
    mock_get = patch("stock_data.data_provider.utils.http.requests.get")
    started = mock_get.start()
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status = lambda: None
    resp.status_code = 200
    started.return_value = resp
    return started, mock_get


class TestCapabilityDeclaration:
    def test_declares_stock_tick(self):
        assert DataCapability.STOCK_TICK in ZhituFetcher.supported_data_types

    def test_capability_mapped_to_method(self):
        from stock_data.data_provider.base import CAPABILITY_TO_METHOD

        assert CAPABILITY_TO_METHOD[DataCapability.STOCK_TICK] == "get_tick_trades"


class TestUrlSelection:
    """4-quadrant URL matrix: (HS|BJ) × (today|history)."""

    def _url_of(self, started):
        args, kwargs = started.call_args
        return args[0] if args else kwargs.get("url", "")

    def test_hs_today(self, fetcher, fixed_today):
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("600000", TODAY)
            assert self._url_of(started).endswith("/hs/real/zbjy/600000")
        finally:
            mg.stop()

    def test_live_endpoint_rejects_rows_from_previous_session(self, fetcher, fixed_today):
        _, mg = _mock_json(_HS_PROBE_ROWS)
        try:
            with pytest.raises(DataFetchError, match="no valid rows"):
                fetcher.get_tick_trades("600000", TODAY)
        finally:
            mg.stop()

    def test_hs_history(self, fetcher, fixed_today):
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("600000", HIST_DATE)
            assert self._url_of(started).endswith("/hs/real/zbjy/20261009/600000")
        finally:
            mg.stop()

    def test_manager_passes_the_market_date_used_by_the_request(self, fetcher, fixed_today):
        from stock_data.data_provider.manager import DataFetcherManager

        manager = DataFetcherManager()
        manager.add_fetcher(fetcher)
        started, mg = _mock_json([])
        try:
            # The request captured the next market date, so Monday is already history.
            manager.get_tick_trades("600000", TODAY, "2026-10-13")
            assert self._url_of(started).endswith("/hs/real/zbjy/20261012/600000")
        finally:
            mg.stop()

    def test_bj_today(self, fetcher, fixed_today):
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("920000", TODAY)
            assert self._url_of(started).endswith("/bj/stock/real/zbjy/920000")
        finally:
            mg.stop()

    def test_bj_history(self, fetcher, fixed_today):
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("920000", HIST_DATE)
            assert self._url_of(started).endswith("/bj/stock/real/zbjy/20261009/920000")
        finally:
            mg.stop()

    def test_legacy_bj_prefixes_route_to_bj(self, fetcher, fixed_today):
        """8xxxxx / 43xxxx 旧京代码也走 /bj/ 前缀（code_to_exchange 的前缀表）."""
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("830799", TODAY)
            assert self._url_of(started).endswith("/bj/stock/real/zbjy/830799")
        finally:
            mg.stop()

    def test_input_code_normalized_before_url(self, fetcher, fixed_today):
        """上游Formatted 变体（600000.SH）必须先 normalize 再拼 URL（M10 先例）."""
        started, mg = _mock_json([])
        try:
            fetcher.get_tick_trades("600000.SH", HIST_DATE)
            url = self._url_of(started)
            assert url.endswith("/hs/real/zbjy/20261009/600000")
            assert ".SH" not in url
        finally:
            mg.stop()


class TestNormalization:
    def test_ascending_output_side_mapping_units(self, fetcher, fixed_today):
        started, mg = _mock_json(_HS_PROBE_ROWS)
        try:
            out = fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()
        assert [r["time"] for r in out] == sorted(r["time"] for r in out)
        assert out[0] == {
            "time": "09:15:03",
            "price": 9.7,
            "volume": 18100,
            "side": "neutral",
        }
        assert out[3]["side"] == "sell"
        assert out[2]["side"] == "buy"
        # 盘后 15:00+ 行原样保留（实测存在，见 spec §2.3）
        assert out[-1]["time"] == "15:29:28"
        assert isinstance(out[0]["volume"], int)
        assert isinstance(out[0]["price"], float)

    def test_descending_input_is_resorted(self, fetcher, fixed_today):
        """文档声称倒序、实测升序——fetcher 必须显式排序，不信上游顺序（D6）."""
        started, mg = _mock_json(list(reversed(_HS_PROBE_ROWS)))
        try:
            out = fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()
        assert [r["time"] for r in out] == sorted(r["time"] for r in out)

    def test_empty_list_is_legitimate(self, fetcher, fixed_today):
        """停牌空日：[] 是成功，不是失败（spec §9 行 1）."""
        started, mg = _mock_json([])
        try:
            assert fetcher.get_tick_trades("600000", HIST_DATE) == []
        finally:
            mg.stop()


class TestErrorClassification:
    def test_dict_error_envelope_raises(self, fetcher, fixed_today):
        """HTTP 200 + {"error": "404:..."} → DataFetchError（非 list 规则）."""
        started, mg = _mock_json({"error": "404:历史数据自2026-08-13起积累"})
        try:
            with pytest.raises(DataFetchError):
                fetcher.get_tick_trades("600000", "2026-01-05")
        finally:
            mg.stop()

    def test_network_error_raises(self, fetcher, fixed_today):
        """网络故障（_fetch_json 归一为 None）→ DataFetchError，绝不伪装成空日."""
        mg = patch(
            "stock_data.data_provider.utils.http.requests.get",
            side_effect=requests.ConnectionError("boom"),
        )
        mg.start()
        try:
            with pytest.raises(DataFetchError):
                fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()

    def test_token_missing_raises(self, fetcher, fixed_today, monkeypatch):
        """is_available()==False 时 _fetch_json 返回 None → DataFetchError."""
        monkeypatch.setattr(fetcher, "_token", "")
        with pytest.raises(DataFetchError):
            fetcher.get_tick_trades("600000", HIST_DATE)


class TestRowSanitising:
    def test_bad_rows_dropped_good_kept(self, fetcher, fixed_today):
        rows = [
            {"d": HIST_DATE, "t": "09:30:00", "v": 1000, "p": 9.9, "ts": 1},
            {"d": HIST_DATE, "t": "09:30:03"},  # 缺字段 → 丢
            {"d": HIST_DATE, "t": "09:30:06", "v": 500, "p": 9.9, "ts": 7},  # 未知 ts → 丢
            {"d": HIST_DATE, "t": "09:30:09", "v": 2000, "p": "abc", "ts": 2},  # 坏价格 → 丢
            {"not_a_row": True},
            "stringy",  # 非 dict → 丢
            {"d": HIST_DATE, "t": "09:30:12", "v": 300, "p": 9.8, "ts": 0},
        ]
        started, mg = _mock_json(rows)
        try:
            out = fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()
        assert [r["time"] for r in out] == ["09:30:00", "09:30:12"]

    def test_all_rows_bad_raises(self, fetcher, fixed_today):
        """全部坏行 → DataFetchError（区别于合法空 list，spec §4.1）."""
        started, mg = _mock_json([{"junk": 1}, {"junk": 2}])
        try:
            with pytest.raises(DataFetchError):
                fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()

    def test_nan_volume_rejected(self, fetcher, fixed_today):
        """v=NaN 必须走 safe_int 拒收（CLAUDE.md core/types 契约）."""
        rows = [
            {"d": HIST_DATE, "t": "09:30:00", "v": float("nan"), "p": 9.9, "ts": 1},
            {"d": HIST_DATE, "t": "09:30:03", "v": 100, "p": 9.9, "ts": 1},
        ]
        started, mg = _mock_json(rows)
        try:
            out = fetcher.get_tick_trades("600000", HIST_DATE)
        finally:
            mg.stop()
        assert len(out) == 1


@pytest.mark.live_network
def test_live_probe_hs_history():
    """真实上游一条历史逐笔（默认 pytest 不选 live_network；CI/手工 -m '' 跑）。

    非交易日/网络故障由 conftest 的 network-to-xfail hook 降级为 x。
    """
    from datetime import date, timedelta

    f = ZhituFetcher()
    if not f.is_available():
        pytest.skip("ZHITU_TOKEN not configured")
    yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    rows = f.get_tick_trades("600000", yesterday)
    assert all({"time", "price", "volume", "side"} <= set(r) for r in rows)
    assert [r["time"] for r in rows] == sorted(r["time"] for r in rows)
