"""GET /api/v1/stocks/{code}/ticks — 路由契约测试（spec 2026-10-12）。

覆盖：三态响应矩阵 / source / finalized / 缺省 date / 400 五例 / 503 /
P0-1 回归（capabilities 必须是字符串，否则 manifest fetchers 静默为空）。

today 固定 2026-10-12（周一，归档内）；2026-10-09 历史交易日；
2026-10-10 周六非交易日；2026-01-05 早于归档起点。
"""

from datetime import date as _real_date
from datetime import datetime, timezone

import pytest

from stock_data.api import cache as api_cache
from stock_data.api.cache import get_ticks_cache
from stock_data.api.routes import stocks as stocks_mod
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.persistence import stock_list, trade_calendar

TODAY = "2026-10-12"
HIST = "2026-10-09"
SAT = "2026-10-10"
BEFORE_ARCH = "2026-01-05"

_CAL_DAYS = ["2026-10-08", HIST, TODAY]

_TICKS = [
    {"time": "09:15:03", "price": 9.7, "volume": 18100, "side": "neutral"},
    {"time": "15:00:00", "price": 9.67, "volume": 668800, "side": "sell"},
]


class _FakeDate:
    @staticmethod
    def today():
        return _real_date(2026, 10, 12)


class _FakeDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 12, 5, tzinfo=timezone.utc).astimezone(tz)


class _StubManager:
    def __init__(self, rows=_TICKS, raises=False):
        self._rows = rows
        self._raises = raises
        self.tick_calls = []

    def get_tick_trades(self, code, trade_date, market_date):
        self.tick_calls.append((code, trade_date))
        if self._raises:
            raise DataFetchError("upstream down")
        rows = list(self._rows)
        return rows, ("ZhituFetcher" if rows else "")

    def get_all_stocks(self, market):
        # persistence._fetch_stock_list 按 (rows, source) 解包
        return [], "stub"

    def get_trade_calendar(self):
        return ([], "stub")


@pytest.fixture(autouse=True)
def wired(tmp_db, monkeypatch):
    """tmp db + seeded calendar/stock_list + frozen today + stub manager."""
    trade_calendar.update_cached_calendar(_CAL_DAYS)
    stock_list.update_cached_stocks(
        "csi",
        [
            {"code": "600519", "name": "浦发银行"},
            {"code": "920000", "name": "艾可蓝"},
        ],
    )
    monkeypatch.setattr(stocks_mod, "_date", _FakeDate)
    monkeypatch.setattr(stocks_mod, "datetime", _FakeDateTime)
    stub = _StubManager()
    monkeypatch.setattr(stocks_mod, "get_manager", lambda: stub)
    get_ticks_cache().clear()
    yield stub
    get_ticks_cache().clear()


def _url(code="600519", date=None):
    u = f"/api/v1/stocks/{code}/ticks"
    return f"{u}?date={date}" if date else u


def test_market_day_rolls_over_on_utc_host(client, wired, monkeypatch):
    next_session = "2026-10-13"
    trade_calendar.update_cached_calendar([*_CAL_DAYS, next_session])
    assert client.get(_url()).json()["date"] == TODAY
    assert client.get(_url(date=TODAY)).json()["finalized"] is False

    # The host date is still Monday. Shanghai has moved on to Tuesday.
    instant = datetime(2026, 10, 12, 16, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(_FakeDateTime, "now", lambda tz=None: instant.astimezone(tz))

    response = client.get(_url(date=next_session))
    assert response.status_code == 200, response.text
    assert response.json()["finalized"] is False
    assert client.get(_url()).json()["date"] == next_session
    history = client.get(_url(date=TODAY)).json()
    assert history["date"] == TODAY and history["finalized"] is True
    assert wired.tick_calls[-1] == ("600519", TODAY)


class TestOkStates:
    def test_history_fetch_then_persistence_hit(self, client, wired):
        r = client.get(_url(date=HIST))
        assert r.status_code == 200
        j = r.json()
        assert j["data_status"] == "ok"
        assert j["date"] == HIST
        assert j["source"] == "ZhituFetcher"
        assert j["finalized"] is True
        assert j["ticks"] == _TICKS
        assert j["volume_unit"] == "share"
        assert j["data_available_from"] is None
        assert j["stock_code"] == "600519" and j["name"] == "浦发银行"

        get_ticks_cache().clear()  # 绕过 TTL，验证 DB 命中
        r2 = client.get(_url(date=HIST))
        assert r2.json()["source"] == "persistence"
        assert len(wired.tick_calls) == 1

    def test_today_leg_live_not_finalized(self, client, wired):
        r = client.get(_url(date=TODAY))
        j = r.json()
        assert j["data_status"] == "ok"
        assert j["finalized"] is False
        assert j["source"] == "ZhituFetcher"
        assert wired.tick_calls == [("600519", TODAY)]

    def test_empty_day_is_ok_not_error(self, client, wired):
        wired._rows = []
        r = client.get(_url(date=HIST))
        assert r.status_code == 200
        j = r.json()
        assert j["data_status"] == "ok" and j["ticks"] == [] and j["source"] == "ZhituFetcher"

    def test_default_date_resolves(self, client, wired):
        r = client.get(_url())
        assert r.status_code == 200
        assert r.json()["date"] == TODAY  # today 是交易日 → 解析为今天（当天 leg）

    def test_compact_yyyymmdd_date_accepted(self, client, wired):
        """_fin_query_date 接受 YYYYMMDD 并回发 ISO；响应 date 恒 YYYY-MM-DD。"""
        get_ticks_cache().clear()
        r = client.get(_url(date="20261009"))
        assert r.status_code == 200
        assert r.json()["date"] == HIST


class TestGateStates:
    def test_before_archive(self, client, wired):
        r = client.get(_url(date=BEFORE_ARCH))
        assert r.status_code == 200
        j = r.json()
        assert j["data_status"] == "before_archive"
        assert j["ticks"] == []
        assert j["data_available_from"] == "2026-08-13"
        assert j["source"] is None
        assert j["finalized"] is None
        assert wired.tick_calls == []

    def test_non_trading_day(self, client, wired):
        r = client.get(_url(date=SAT))
        assert r.status_code == 200
        j = r.json()
        assert j["data_status"] == "non_trading_day"
        assert j["ticks"] == [] and j["source"] is None and j["finalized"] is None
        assert wired.tick_calls == []


class Test400And503:
    def _assert_400(self, resp, needle):
        assert resp.status_code == 400, resp.text
        msg = resp.json()["detail"]["message"]
        assert needle in msg, msg

    def test_future_date(self, client, wired):
        # 日期参数校验走 handler 内 ValueError → map_errors 统一 "bad_request"
        # （区别于 _reject_invalid_stock_code/_require_csi_stock_code 手抛的
        # HTTPException "invalid_request"）。
        r = client.get(_url(date="2027-01-01"))
        assert r.status_code == 400 and r.json()["detail"]["error"] == "bad_request"

    def test_bad_format(self, client, wired):
        r = client.get(_url(date="oct-9"))
        assert r.status_code == 400 and r.json()["detail"]["error"] == "bad_request"

    def test_hk_code_not_a_share(self, client, wired):
        r = client.get(_url(code="HK00700", date=HIST))
        assert r.status_code == 400
        assert "not an A-share" in r.json()["detail"]["message"]

    def test_index_code_generic_fallback(self, client, wired):
        """000300 是指数码：ticks 没有 /indices/…/ticks 可指，必须走
        fallback 文案（不是 quote/kline 的重定向模板，spec P1-3）。"""
        r = client.get(_url(code="000300", date=HIST))
        assert r.status_code == 400
        assert "does not serve index codes" in r.json()["detail"]["message"]

    def test_unknown_code_not_found(self, client, wired):
        r = client.get(_url(code="999999", date=HIST))
        assert r.status_code == 400
        assert "not found in the stock list" in r.json()["detail"]["message"]

    def test_upstream_failure_503(self, client, wired):
        wired._raises = True
        r = client.get(_url(date=HIST))
        assert r.status_code == 503


class TestBjCode:
    def test_bj_stock_served(self, client, wired):
        r = client.get(_url(code="920000", date=HIST))
        assert r.status_code == 200
        assert r.json()["stock_code"] == "920000"


class TestManifestP0Regression:
    """P0-1：capabilities 传字符串。传枚举成员会被 manifest 的
    DataCapability[cap_name] KeyError 吞掉 → fetchers 静默为空。"""

    def test_ticks_route_lists_zhitu_fetcher(self, client, wired):
        data = client.get("/control/api-manifest").json()
        eps = [ep for sec in data["sections"] for ep in sec["endpoints"]]
        # manifest 构建时归一路径参数名（{stock_code}→{code} 类），按后缀找
        ep = next(e for e in eps if e["path"].endswith("/ticks"))
        assert "STOCK_TICK" in ep["capabilities"]
        fetcher_names = [f["name"] for f in ep["fetchers"]]
        assert "ZhituFetcher" in fetcher_names


class TestCacheKey:
    def test_variants_share_slot(self):
        assert api_cache.make_ticks_cache_key("SH600519", HIST) == api_cache.make_ticks_cache_key(
            "600519", HIST
        )
        assert api_cache.make_ticks_cache_key(
            "600519", "20261009"
        ) == api_cache.make_ticks_cache_key("600519", HIST)
