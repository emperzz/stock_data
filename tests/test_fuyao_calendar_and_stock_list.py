import json
import sys
from datetime import date, datetime, time, timedelta
from types import ModuleType
from unittest.mock import Mock

import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

from stock_data.api import cache
from stock_data.api.routes import calendar, stocks
from stock_data.data_provider import manager as routing
from stock_data.data_provider.base import DataCapability
from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao
from stock_data.data_provider.fetchers.akshare import AkshareFetcher
from stock_data.data_provider.fetchers.baostock_fetcher import BaostockFetcher
from stock_data.data_provider.fetchers.myquant_fetcher import MyquantFetcher
from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher
from stock_data.data_provider.fetchers.zzshare_fetcher import ZzshareFetcher
from stock_data.data_provider.persistence import stock_list, trade_calendar
from stock_data.data_provider.persistence._refresh import DailyRefreshTracker
from stock_data.data_provider.utils.market_time import SHANGHAI_TZ

CALENDAR_PATH = "/api/v1/calendar"
STOCK_PATH = "/api/v1/stocks"
FUYAO_CALENDAR = "/api/a-share/calendar/trading-days"
FUYAO_STOCK_LIST = "/api/meta/tickers/list"
CALENDAR_PROVIDERS = [ZzshareFetcher, AkshareFetcher, MyquantFetcher]
STOCK_PROVIDERS = [
    ZzshareFetcher,
    AkshareFetcher,
    ZhituFetcher,
    MyquantFetcher,
]


def day(value):
    dt = datetime.combine(date.fromisoformat(value), time.min, SHANGHAI_TZ)
    return {"date_ms": int(dt.timestamp()) * 1000, "date": dt.strftime("%Y%m%d")}


def weekdays(start, end, omit=frozenset()):
    current, last = date.fromisoformat(start), date.fromisoformat(end)
    while current <= last:
        key = current.isoformat()
        if current.weekday() < 5 and key not in omit:
            yield day(key)
        current += timedelta(days=1)


def ticker(code, exchange, **changes):
    return {
        "thscode": f"{code}.{exchange}",
        "ticker": code,
        "name": f"测试 {code}",
        "exchange": exchange,
        "asset_type": "a-share",
        "currency": "CNY",
        "list_date": "2020-08-27",
        "end_date": None,
        "last_trade_date": None,
        "last_delivery_date": None,
        **changes,
    }


def page(*items, stamp=1796961600000):
    return {"code": 0, "data": {"timestamp": stamp, "item": list(items)}}


@pytest.fixture
def upstream(monkeypatch):
    replies = {}

    def request(url, *, params, headers, timeout, allow_redirects):
        assert headers == {"X-api-key": "test-token"}
        assert timeout == 10 and not allow_redirects
        endpoint = url.removeprefix("https://fuyao.aicubes.cn")
        response = replies.pop((endpoint, tuple(sorted(params.items()))))
        if isinstance(response, Exception):
            raise response
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(response).encode()
        return result

    monkeypatch.setattr(requests, "get", request)
    return replies


def calendar_response(upstream, start, end, response):
    upstream[FUYAO_CALENDAR, (("end_date", end), ("start_date", start))] = response


def stocks_response(upstream, offset, response, *, limit=10000):
    upstream[
        FUYAO_STOCK_LIST, (("asset_type", "a-share"), ("limit", limit), ("offset", offset))
    ] = response


@pytest.fixture
def routed(app, tmp_db, monkeypatch):
    calls = []
    classes = [BaostockFetcher, *STOCK_PROVIDERS, fuyao.FuyaoFetcher]
    priorities = (1, 2, 3, 5, 9, 7)
    monkeypatch.setattr(routing, "get_builtin_fetcher_classes", lambda: classes)
    monkeypatch.setenv("FUYAO_TOKEN", "test-token")
    monkeypatch.setenv("TRADE_CALENDAR_START_YEAR", "2026")
    monkeypatch.delenv("TRADE_CALENDAR_END_YEAR", raising=False)
    monkeypatch.setattr(fuyao, "shanghai_today", lambda: "2026-12-11")
    monkeypatch.setattr(calendar, "shanghai_today", lambda: "2026-12-11")
    monkeypatch.setenv("ENABLE_API_CACHE", "false")
    cache.get_stock_list_cache().clear()
    monkeypatch.setattr(stock_list, "_refresh_tracker", DailyRefreshTracker())

    def empty(cls, endpoint):
        def call(self, *args):
            calls.append((cls.name, endpoint, *args))
            return []

        return call

    for cls, priority in zip(classes, priorities, strict=True):
        monkeypatch.setenv(cls.enabled_env_var(), "true")
        monkeypatch.setattr(cls, "priority", priority)
    for cls in STOCK_PROVIDERS:
        monkeypatch.setattr(cls, "is_available", lambda self: True)
        monkeypatch.setattr(cls, "get_all_stocks", empty(cls, "stocks"))
    for cls in CALENDAR_PROVIDERS:
        monkeypatch.setattr(cls, "get_trade_calendar", empty(cls, "calendar"))

    def connect():
        manager = routing.create_default_manager()
        monkeypatch.setattr(calendar, "get_manager", lambda: manager)
        monkeypatch.setattr(stocks, "get_manager", lambda: manager)
        monkeypatch.setattr(app.state, "manager", manager, raising=False)
        return manager

    return TestClient(app), connect, calls


def test_cold_calendar_uses_all_segments_and_keeps_published_future(routed, upstream, monkeypatch):
    client, connect, calls = routed
    manager = connect()
    monkeypatch.setenv("TRADE_CALENDAR_START_YEAR", "2016")
    monkeypatch.setenv("TRADE_CALENDAR_END_YEAR", "2027")
    first = list(weekdays("2016-01-01", "2025-12-31"))
    second = list(weekdays("2026-01-01", "2027-01-05", {"2027-01-01"}))
    calendar_response(upstream, "20160101", "20251231", page(*first, first[0]))
    calendar_response(upstream, "20260101", "20271231", page(*reversed(second)))
    result = client.get(CALENDAR_PATH)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["trade_dates"][0] == "2016-01-01"
    assert body["trade_dates"] == sorted(set(body["trade_dates"]))
    assert body["latest_date"] == "2027-01-05"
    assert body["total"] == len(first) + len(second)
    assert not upstream
    assert calls == [(cls.name, "calendar") for cls in CALENDAR_PROVIDERS]
    assert trade_calendar.is_trade_date("2026-12-11")
    assert not trade_calendar.is_trade_date("2026-12-12")
    assert not trade_calendar.is_trade_date("2027-01-06")
    assert trade_calendar.get_trade_date_before("2027-01-04", 2) == "2026-12-30"
    assert trade_calendar.get_latest_trade_date_on_or_before("2027-01-03") == "2026-12-31"
    assert manager.get_fetcher("fuyao").priority == 7
    assert client.get(CALENDAR_PATH).json() == body
    assert len(calls) == 3


@pytest.mark.parametrize(
    "problem",
    [
        "timeout",
        "empty",
        "truncated",
        "invalid",
        "future",
        "history",
        "missing_future",
        "missing_history",
    ],
)
def test_calendar_refresh_preserves_wider_cache(routed, upstream, monkeypatch, problem):
    client, connect, calls = routed
    connect()
    monkeypatch.setenv("TRADE_CALENDAR_START_YEAR", "2016")
    complete = page(*weekdays("2026-01-01", "2026-12-31"))
    cached = ["2016-01-04", "2025-12-31", "2026-12-11", "2026-12-31"]
    if problem == "future":
        cached.append("2027-01-04")
    if problem == "history":
        cached.insert(0, "2015-12-31")
    if problem == "missing_history":
        cached.insert(2, "2026-12-10")
    trade_calendar.update_cached_calendar(cached)
    calendar_response(upstream, "20160101", "20251231", page(*weekdays("2016-01-01", "2025-12-31")))
    response = {
        "timeout": requests.Timeout(),
        "empty": page(),
        "truncated": page(*weekdays("2026-09-01", "2026-12-31")),
        "invalid": page({"date": "20261211", "date_ms": day("2026-12-10")["date_ms"]}),
        "missing_future": page(*weekdays("2026-01-01", "2026-12-31", {"2026-12-11"})),
        "missing_history": page(*weekdays("2026-01-01", "2026-12-31", {"2026-12-10"})),
    }.get(problem, complete)
    calendar_response(upstream, "20260101", "20261231", response)
    assert client.get(CALENDAR_PATH).json()["trade_dates"] == cached
    assert calls == []
    assert client.get(CALENDAR_PATH, params={"refresh": "true"}).json()["trade_dates"] == cached
    assert trade_calendar.get_cached_calendar() == (cached, "persistence")
    assert not upstream


def test_healthy_myquant_short_circuits_both_fuyao_fallbacks(routed, monkeypatch):
    client, connect, calls = routed
    stock = {"code": "600519", "name": "primary", "exchange": "SH"}
    monkeypatch.setattr(MyquantFetcher, "get_all_stocks", Mock(return_value=[stock]))
    monkeypatch.setattr(MyquantFetcher, "get_trade_calendar", Mock(return_value=["2026-12-31"]))
    http = Mock(side_effect=AssertionError("healthy legacy source should short-circuit fuyao"))
    monkeypatch.setattr(requests, "get", http)
    connect()
    assert client.get(CALENDAR_PATH, params={"refresh": True}).json()["total"] == 1
    assert client.get(STOCK_PATH, params={"market": "csi"}).json()[0]["source"] == "MyquantFetcher"
    MyquantFetcher.get_all_stocks.assert_called_once_with("cn")
    http.assert_not_called()
    assert calls == [
        *[(cls.name, "calendar") for cls in CALENDAR_PROVIDERS[:-1]],
        *[(cls.name, "stocks", "cn") for cls in STOCK_PROVIDERS[:-1]],
    ]


def test_fuyao_can_refresh_legacy_calendar_with_preopening_dates(routed, upstream, monkeypatch):
    client, connect, _ = routed
    connect()
    monkeypatch.delenv("TRADE_CALENDAR_START_YEAR")
    monkeypatch.delenv("MYQUANT_CALENDAR_START_YEAR", raising=False)
    trade_calendar.update_cached_calendar(
        ["1990-01-01", "1990-12-19", "2012-10-05", "2026-12-10", "2026-12-11"]
    )
    for start, end in ((1990, 1999), (2000, 2009), (2010, 2019), (2020, 2026)):
        first = "1990-12-19" if start == 1990 else f"{start}-01-01"
        items = weekdays(first, f"{end}-12-31", {"2012-10-05"})
        calendar_response(upstream, f"{start}0101", f"{end}1231", page(*items))

    dates = client.get(CALENDAR_PATH, params={"refresh": True}).json()["trade_dates"]
    assert dates[0] == "1990-12-19"
    assert "2012-10-05" not in dates
    assert dates[-1] == "2026-12-31"
    assert trade_calendar.get_trade_date_before("2026-12-11", 1) == "2026-12-10"
    assert not upstream


def test_new_year_holiday_can_start_a_configured_calendar(routed, upstream, monkeypatch):
    client, connect, _ = routed
    connect()
    monkeypatch.setenv("TRADE_CALENDAR_START_YEAR", "2027")
    monkeypatch.setattr(fuyao, "shanghai_today", lambda: "2027-01-01")
    monkeypatch.setattr(calendar, "shanghai_today", lambda: "2027-01-01")
    calendar_response(upstream, "20270101", "20271231", page(day("2027-01-04"), day("2027-01-05")))

    result = client.get(CALENDAR_PATH)
    assert result.status_code == 200
    assert result.json()["trade_dates"] == ["2027-01-04", "2027-01-05"]
    assert not trade_calendar.is_trade_date("2027-01-01")


def test_public_a_share_list_paginates_normalizes_and_warms_validation(
    routed, upstream, monkeypatch
):
    client, connect, calls = routed
    manager = connect()
    monkeypatch.setattr(fuyao, "_TICKER_PAGE_SIZE", 4, raising=False)
    stocks_response(
        upstream,
        0,
        page(
            ticker("600519", "SH"),
            ticker("000001", "sz", name=" 平安银行 "),
            ticker("300750", "SZ", list_date=None),
            ticker("920001", "BJ"),
        ),
        limit=4,
    )
    stocks_response(
        upstream,
        3,
        page(
            ticker("920001", "BJ"),
            ticker("830799", "BJ"),
            ticker("600086", "SH", end_date="2026-12-10"),
            ticker("600087", "SH", last_trade_date="2026-12-10"),
            stamp=1796961600001,
        ),
        limit=4,
    )
    stocks_response(
        upstream,
        6,
        page(
            ticker("600087", "SH", last_trade_date="2026-12-10"),
            ticker("603932", "SH", list_date="2026-12-14"),
        ),
        limit=4,
    )
    quote = Mock(side_effect=lambda code, **kw: (None, ""))
    monkeypatch.setattr(manager, "get_realtime_quote", quote)
    stock_list.update_cached_stocks("hk", [{"code": "HK00700", "name": "腾讯"}])
    result = client.get(STOCK_PATH, params={"market": "csi", "limit": 10})
    assert result.status_code == 200, result.text
    rows = result.json()
    assert {s["code"]: s["exchange"] for s in rows} == {
        "000001": "SZ",
        "300750": "SZ",
        "600519": "SH",
        "830799": "BJ",
        "920001": "BJ",
    }
    assert {s["source"] for s in rows} == {"FuyaoFetcher"}
    assert calls == [(cls.name, "stocks", "cn") for cls in STOCK_PROVIDERS]
    assert not upstream
    assert stock_list.get_cached_stocks("hk")[0]["code"] == "HK00700"
    assert stock_list.get_stock_name("SZ000001") == "平安银行"
    client.get(STOCK_PATH + "/000001/quote")
    quote.assert_called_once_with("000001")
    assert (
        client.get(STOCK_PATH + "/000300/quote")
        .json()["detail"]["message"]
        .startswith("Index 000300 ")
    )
    assert "was not found" in client.get(STOCK_PATH + "/600087/quote").json()["detail"]["message"]
    next_read = client.get(STOCK_PATH, params={"market": "csi", "limit": 20}).json()
    assert {s["source"] for s in next_read} == {"persistence"}


@pytest.mark.parametrize(
    "failure", ["timeout", "wrong_asset", "duplicate", "offset", "missing_bj", "index", "bad_date"]
)
def test_incomplete_stock_refresh_returns_persisted_list(routed, upstream, monkeypatch, failure):
    client, connect, _ = routed
    manager = connect()
    monkeypatch.setattr(fuyao, "_TICKER_PAGE_SIZE", 3, raising=False)
    cached = [{"code": "600519", "name": "贵州茅台", "exchange": "SH"}]
    stock_list.update_cached_stocks("csi", cached)
    stocks_response(
        upstream,
        0,
        page(ticker("600519", "SH"), ticker("000001", "SZ"), ticker("300750", "SZ")),
        limit=3,
    )
    seam = ticker("300750", "SZ")
    next_page = {
        "timeout": requests.Timeout(),
        "wrong_asset": page(seam, ticker("920001", "BJ", asset_type="a-share-index")),
        "duplicate": page(seam, ticker("600519", "SH")),
        "offset": page(ticker("920001", "BJ")),
        "missing_bj": page(seam, ticker("601988", "SH")),
        "index": page(seam, ticker("000001", "SH")),
        "bad_date": page(seam, ticker("920001", "BJ", list_date="2026-02-30")),
    }[failure]
    stocks_response(upstream, 2, next_page, limit=3)
    rows, origin = stock_list.get_stock_list("csi", refresh=True, manager=manager)
    assert origin == "persistence"
    assert [r["code"] for r in rows] == ["600519"]
    assert not upstream
    assert client.get(STOCK_PATH, params={"market": "csi"}).json()[0]["source"] == "persistence"


@pytest.mark.parametrize("enabled, token", [("false", "test-token"), ("true", "  ")])
def test_fuyao_is_skipped_without_registration(routed, upstream, monkeypatch, enabled, token):
    client, connect, _ = routed
    monkeypatch.setenv("FUYAO_ENABLED", enabled)
    monkeypatch.setenv("FUYAO_TOKEN", token)
    manager = connect()
    for capability in (DataCapability.STOCK_LIST, DataCapability.TRADE_CALENDAR):
        assert all(
            f.name != "FuyaoFetcher" for f in manager._filter_by_capability("csi", capability)
        )
    trade_calendar.update_cached_calendar(["2026-12-11"])
    stock_list.update_cached_stocks("csi", [{"code": "600519", "name": "cached"}])
    assert client.get(CALENDAR_PATH, params={"refresh": True}).json()["total"] == 1
    assert client.get(STOCK_PATH, params={"market": "csi"}).json()[0]["source"] == "persistence"


def test_fuyao_stock_list_is_isolated_from_other_markets(routed, upstream):
    client, connect, _ = routed
    manager = connect()
    for market in ("hk", "us"):
        assert all(
            f.name != "FuyaoFetcher"
            for f in manager._filter_by_capability(market, DataCapability.STOCK_LIST)
        )
        assert client.get(STOCK_PATH, params={"market": market}).json() == []
    assert manager.get_fetcher("fuyao").get_all_stocks("hk") == []
    assert client.get(STOCK_PATH, params={"market": "csi", "refresh": True}).status_code == 422


def test_preexisting_stock_adapters_accept_manager_market_alias(monkeypatch):
    monkeypatch.setenv("ZHITU_TOKEN", "test-token")
    zhitu = ZhituFetcher()
    monkeypatch.setattr(
        zhitu, "_fetch_json", lambda *args, **kw: [{"dm": "600519", "mc": "sample", "jys": "sh"}]
    )
    monkeypatch.setattr(MyquantFetcher, "is_available", lambda self: True)
    gm = ModuleType("gm")
    gm_api = ModuleType("gm.api")
    gm_api.get_symbols = lambda **kw: pd.DataFrame(
        [
            {"symbol": "SZSE.002415", "sec_name": "sample", "exchange": "SZSE"},
            {"symbol": "SHSE.000001", "sec_name": "index", "exchange": "SHSE"},
        ]
    )
    monkeypatch.setitem(sys.modules, "gm", gm)
    monkeypatch.setitem(sys.modules, "gm.api", gm_api)
    assert routing.DataFetcherManager([zhitu]).get_all_stocks("csi")[0][0]["code"] == "600519"
    myquant = MyquantFetcher()
    rows, source = routing.DataFetcherManager([myquant]).get_all_stocks("csi")
    assert source == "MyquantFetcher"
    assert [(row["code"], row["exchange"]) for row in rows] == [("002415", "SZSE")]
