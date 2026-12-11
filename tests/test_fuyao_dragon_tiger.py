"""Public-route regressions for the fuyao daily dragon-tiger fallback."""

import json
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

from stock_data.api import cache
from stock_data.api.routes import data, stocks
from stock_data.data_provider import manager as routing
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao
from stock_data.data_provider.fetchers.eastmoney.fetcher import EastMoneyFetcher
from stock_data.data_provider.fetchers.zzshare_fetcher import ZzshareFetcher
from stock_data.server import app

DAY = "2026-12-10"
DAILY = "/api/v1/dragon-tiger"
PER_STOCK = "/api/v1/stocks/000001/dragon-tiger"
URL = "https://fuyao.aicubes.cn/api/a-share/special-data/dragon-tiger-list"


def stock(ticker="000001", **fields):
    return {
        "ticker": ticker,
        "name": "测试股票",
        "change": 0.0543,
        "net_value": 10_000_000,
        "buy_value": 12_000_000,
        "sell_value": 2_000_000,
        "limit_reason": "涨停题材",
        "net_rate": 0.12,
        "range_days": 1,
        **fields,
    }


def board(*items, **fields):
    return {
        "code": 0,
        "data": {
            "board_type": "all",
            "trade_date": DAY,
            "count": len(items),
            "stock_count": len({item.get("ticker") or item.get("thscode") for item in items}),
            "stock_items": list(items),
            **fields,
        },
    }


@pytest.fixture
def routed(monkeypatch):
    providers = [ZzshareFetcher, EastMoneyFetcher, fuyao.FuyaoFetcher]
    monkeypatch.setattr(routing, "get_builtin_fetcher_classes", lambda: providers)
    for cls, priority in zip(providers, (2, 6, 7), strict=True):
        monkeypatch.setenv(cls.enabled_env_var(), "true")
        monkeypatch.setattr(cls, "priority", priority)
    for cls in providers[:2]:
        monkeypatch.setattr(cls, "is_available", lambda self: True)
    zzshare = Mock(return_value={"date": DAY, "total": 0, "stocks": []})
    eastmoney = Mock(side_effect=DataFetchError("eastmoney unavailable"))
    monkeypatch.setattr(ZzshareFetcher, "get_daily_dragon_tiger", zzshare)
    monkeypatch.setattr(EastMoneyFetcher, "get_daily_dragon_tiger", eastmoney)
    monkeypatch.setenv("FUYAO_TOKEN", "mock-token")
    monkeypatch.setattr(fuyao, "shanghai_today", lambda: "2026-12-11")

    http = Mock()
    monkeypatch.setattr(requests, "get", http)
    monkeypatch.setattr(cache, "_ENABLE_CACHE", True)
    cache.get_dragontiger_cache().clear()

    def connect():
        manager = routing.create_default_manager()
        monkeypatch.setattr(data, "get_manager", lambda: manager)
        monkeypatch.setattr(stocks, "get_manager", lambda: manager)
        return manager

    yield TestClient(app), connect, zzshare, eastmoney, http
    cache.get_dragontiger_cache().clear()


def reply(http, payload):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(payload).encode()
    http.return_value = response


@pytest.mark.parametrize("primary", ["zzshare", "eastmoney"])
def test_existing_provider_short_circuits_before_fuyao(routed, primary):
    client, connect, zzshare, eastmoney, http = routed
    connect()
    chosen = zzshare if primary == "zzshare" else eastmoney
    chosen.side_effect = None
    chosen.return_value = {"date": DAY, "total": 1, "stocks": [{"code": "000001"}]}
    res = client.get(DAILY, params={"trade_date": DAY})
    assert res.status_code == 200
    assert res.json()["source"] == (
        "ZzshareFetcher" if primary == "zzshare" else "EastMoneyFetcher"
    )
    zzshare.assert_called_once_with(DAY, None)
    if primary == "zzshare":
        eastmoney.assert_not_called()
    http.assert_not_called()


def test_fuyao_preserves_records_and_normalizes_units_through_public_route(routed):
    client, connect, zzshare, eastmoney, http = routed
    connect()
    reply(
        http,
        board(
            stock(thscode="000001.SZ"),
            stock(range_days=3, net_value=-1_000_000, buy_value=0, sell_value=1_000_000),
            stock(range_days=10, net_value=20_000_000),
            stock(ticker=None, thscode="920001.BJ", buy_value=None, sell_value=None),
        ),
    )
    res = client.get(DAILY, params={"trade_date": DAY})
    assert res.status_code == 200, res.text
    zzshare.assert_called_once_with(DAY, None)
    eastmoney.assert_called_once_with(DAY, None)
    http.assert_called_once_with(
        URL,
        params={"board_type": "all", "date": DAY},
        headers={"X-api-key": "mock-token"},
        timeout=10,
        allow_redirects=False,
    )
    body = res.json()
    assert (body["date"], body["source"], body["total"]) == (DAY, "FuyaoFetcher", 4)
    assert body["stocks"][0] == {
        "code": "000001",
        "name": "测试股票",
        "reason": "",
        "close": None,
        "change_pct": 5.43,
        "net_buy_wan": 1000.0,
        "buy_wan": 1200.0,
        "sell_wan": 200.0,
        "turnover_pct": 0.0,
    }
    assert [row["net_buy_wan"] for row in body["stocks"]] == [1000, -100, 2000, 1000]
    assert body["stocks"][1]["buy_wan"] == 0.0
    assert body["stocks"][3]["code"] == "920001"
    assert body["stocks"][3]["buy_wan"] is None
    assert body["stocks"][3]["sell_wan"] is None
    assert client.get(DAILY, params={"trade_date": DAY}).json() == body
    assert http.call_count == 1


def test_fuyao_uses_its_latest_session_and_filters_by_wan(routed):
    client, connect, zzshare, eastmoney, http = routed
    connect()
    reply(http, board(stock(), stock(range_days=3, net_value=9_999_999)))
    res = client.get(DAILY, params={"min_net_buy": 1000})
    assert res.status_code == 200, res.text
    zzshare.assert_called_once_with("", 1000)
    eastmoney.assert_called_once_with("", 1000)
    assert http.call_args.kwargs["params"] == {"board_type": "all"}
    assert (res.json()["date"], res.json()["total"]) == (DAY, 1)


def test_fuyao_accepts_six_digit_non_equity_ticker_without_thscode(routed):
    client, connect, _, _, http = routed
    connect()
    reply(http, board(stock("123270", thscode=None, range_days=10)))
    res = client.get(DAILY, params={"trade_date": DAY})
    assert res.status_code == 200, res.text
    assert res.json()["stocks"][0]["code"] == "123270"


@pytest.mark.parametrize(
    ("payload", "params", "message"),
    [
        (board(), {}, "returned empty dict"),
        (board(stock()), {"min_net_buy": 1001}, "no records match min_net_buy"),
        (board(stock(), trade_date="2026-12-09"), {}, "unexpected trade_date"),
        (board(stock(), board_type="org"), {}, "invalid board_type"),
        (board(stock(), stock_items=None), {}, "invalid stock_items"),
        (board(stock(), count=2), {}, "inconsistent record counts"),
        (board(stock(), stock_count=2), {}, "inconsistent record counts"),
        (board(stock(net_value=None)), {"min_net_buy": 1001}, "invalid net_value"),
        (board(stock(change=1e308)), {}, "invalid change"),
        (board(stock(range_days=0)), {}, "invalid range_days"),
        (board(stock(thscode="000002.SZ")), {}, "inconsistent stock code"),
        ({"code": 1002, "data": None}, {"trade_date": "2026-12-06"}, "business code 1002"),
    ],
)
def test_fuyao_does_not_serve_empty_or_invalid_boards(routed, payload, params, message):
    client, connect, _, _, http = routed
    connect()
    reply(http, payload)
    res = client.get(DAILY, params={"trade_date": DAY, **params})
    assert res.status_code == 503, res.text
    assert message in res.json()["detail"]["message"]
    assert http.call_args.kwargs["params"]["date"] == params.get("trade_date", DAY)


@pytest.mark.parametrize("day", ["invalid", "2026-02-30", "2026-12-10T00:00:00"])
def test_invalid_calendar_dates_are_rejected_before_provider_calls(routed, day):
    client, connect, zzshare, eastmoney, http = routed
    connect()
    assert client.get(DAILY, params={"trade_date": day}).status_code == 400
    for call in (zzshare, eastmoney, http):
        call.assert_not_called()


def test_compact_date_queries_the_same_session(routed):
    client, connect, _, _, http = routed
    connect()
    reply(http, board(stock()))
    res = client.get(DAILY, params={"trade_date": "20261210"})
    assert res.status_code == 200, res.text
    assert res.json()["date"] == DAY
    assert http.call_args.kwargs["params"]["date"] == DAY


@pytest.mark.parametrize("day", ["2025-12-10", "2026-12-14"])
def test_fuyao_date_window_does_not_limit_primary_providers(routed, day):
    client, connect, zzshare, eastmoney, http = routed
    connect()
    res = client.get(DAILY, params={"trade_date": day})
    assert res.status_code == 503, res.text
    assert "outside fuyao's one-year date window" in res.json()["detail"]["message"]
    zzshare.assert_called_once_with(day, None)
    eastmoney.assert_called_once_with(day, None)
    http.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [("FUYAO_TOKEN", ""), ("FUYAO_ENABLED", "false")])
def test_fuyao_requires_token_and_enabled_switch(routed, monkeypatch, key, value):
    client, connect, _, _, http = routed
    monkeypatch.setenv(key, value)
    assert all(not isinstance(fetcher, fuyao.FuyaoFetcher) for fetcher in connect().fetchers)
    assert client.get(DAILY).status_code == 503
    http.assert_not_called()


def test_per_stock_failover_never_routes_to_fuyao(routed, monkeypatch):
    client, connect, _, _, http = routed
    connect()
    zzshare = Mock(return_value={"records": []})
    eastmoney = Mock(return_value={"records": [{"date": DAY}]})
    monkeypatch.setattr(ZzshareFetcher, "get_dragon_tiger", zzshare)
    monkeypatch.setattr(EastMoneyFetcher, "get_dragon_tiger", eastmoney)
    monkeypatch.setattr(stocks.stock_list, "get_stock_name", lambda *a, **kw: "测试股票")
    res = client.get(PER_STOCK, params={"trade_date": DAY})
    assert res.status_code == 200, res.text
    assert res.json()["source"] == "EastMoneyFetcher"
    eastmoney.return_value = {"records": []}
    res = client.get(PER_STOCK)
    assert res.status_code == 503
    assert "FuyaoFetcher" not in res.json()["detail"]["message"]
    http.assert_not_called()
