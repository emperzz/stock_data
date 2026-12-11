import json
from datetime import datetime
from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

from stock_data.api import cache
from stock_data.api.endpoint_meta import REGISTRY
from stock_data.api.routes import helpers, indices, stocks
from stock_data.data_provider import manager as routing
from stock_data.data_provider import market_quotes
from stock_data.data_provider.base import BaseFetcher, DataCapability, DataFetchError
from stock_data.data_provider.core.types import CircuitBreaker, UnifiedRealtimeQuote
from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao
from stock_data.data_provider.persistence import stock_list, trade_calendar
from stock_data.data_provider.utils.market_time import SHANGHAI_TZ

STOCKS = "/api/v1/stocks"
INDICES = "/api/v1/indices"
STOCK_PRICES = "/api/a-share/prices"
INDEX_PRICES = "/api/a-share-index/prices"
MARKET_PARAMS = {"market": "csi", "include_quote": True}
WINDOW = {"start_date": "2026-12-01", "end_date": "2026-12-07"}
_ROUTES = dict(REGISTRY)
MARKET_CAPS = (
    DataCapability.STOCK_KLINE
    | DataCapability.INDEX_KLINE
    | DataCapability.STOCK_REALTIME_QUOTE
    | DataCapability.INDEX_REALTIME_QUOTE
)


def ms(day, clock="00:00:00"):
    return int(
        datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=SHANGHAI_TZ).timestamp() * 1000
    )


def bar(day, price=12):
    return {
        "date_ms": ms(day),
        "open_price": price - 1,
        "close_price": price,
        "high_price": price + 1,
        "low_price": price - 2,
        "volume": 1234,
        "turnover": 4567.5,
    }


def snapshot(symbol, **fields):
    return {
        "thscode": symbol,
        "ticker": symbol.split(".")[0],
        "last_price": 12,
        "price_change_ratio_pct": 1.75,
        "price_change": 0.2,
        "open_price": 11,
        "high_price": 13,
        "low_price": 10,
        "prev_price": 11.8,
        "volume": 1234,
        "turnover": 4567.5,
        **fields,
    }


def payload(items, *, code=0, **meta):
    return {"code": code, "data": {"item": items, **meta}}


class PrimaryFetcher(BaseFetcher):
    name = "PrimaryFetcher"
    priority = 20
    supported_markets = {"csi", "hk", "us"}
    supported_data_types = MARKET_CAPS
    healthy = False

    def is_available(self):
        return True

    def _normalize_data(self, df, stock_code):
        return df

    def get_kline_data(
        self, stock_code, start_date, end_date, frequency="d", adjust=None, *, asset=None
    ):
        if not self.healthy:
            raise DataFetchError("primary kline unavailable")
        return pd.DataFrame(
            [
                {
                    "date": pd.Timestamp(start_date),
                    "open": 8,
                    "close": 8,
                    "high": 8,
                    "low": 8,
                    "volume": 1,
                }
            ]
        )

    def get_realtime_quote(self, stock_code):
        if not self.healthy:
            raise DataFetchError("primary quote unavailable")
        return UnifiedRealtimeQuote(stock_code, source="primary", price=8, pe_ratio=17)

    get_index_realtime_quote = get_realtime_quote

    def get_realtime_quotes(self, market):
        return [self.get_realtime_quote("000001")]


@pytest.fixture
def routed(app, tmp_db, monkeypatch):
    requests_seen = []
    replies = {}
    instant = datetime(2026, 12, 11, 14, 0, tzinfo=SHANGHAI_TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def request(url, *, params, headers, timeout, allow_redirects):
        assert headers == {"X-api-key": "mock-token"}
        assert not allow_redirects
        path = urlsplit(url).path
        requests_seen.append((path, params.copy()))
        reply = replies[(path, params.get("offset", 0))]
        if isinstance(reply, Exception):
            raise reply
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(reply).encode()
        return result

    for mod in (fuyao, market_quotes):
        monkeypatch.setattr(mod, "datetime", Clock)
    for mod in (helpers, stocks, indices, fuyao):
        monkeypatch.setattr(mod, "shanghai_today", lambda: "2026-12-11")
    monkeypatch.setattr(requests, "get", request)
    monkeypatch.setattr(
        routing, "get_builtin_fetcher_classes", lambda: [PrimaryFetcher, fuyao.FuyaoFetcher]
    )
    for cls in (PrimaryFetcher, fuyao.FuyaoFetcher):
        monkeypatch.setenv(cls.enabled_env_var(), "true")
    monkeypatch.setattr(fuyao.FuyaoFetcher, "priority", 1)
    monkeypatch.setenv("FUYAO_TOKEN", "mock-token")
    monkeypatch.setenv("ENABLE_API_CACHE", "true")
    monkeypatch.setattr(market_quotes, "API_CACHE_ENABLED", True)
    for breaker in (
        "KLINE_CIRCUIT_BREAKER",
        "REALTIME_CIRCUIT_BREAKER",
        "QUOTE_LIST_CIRCUIT_BREAKER",
    ):
        monkeypatch.setattr(routing, breaker, CircuitBreaker())
    caches = [
        cache.get_kline_cache("d"),
        cache.get_kline_cache("w"),
        cache.get_kline_cache("m"),
        cache.get_quote_cache(),
        cache.get_index_quote_cache(),
        market_quotes.get_stock_list_quote_cache(),
        market_quotes.get_stock_list_quote_slow(),
    ]
    for one_cache in caches:
        one_cache.clear()
    stock_list.update_cached_stocks(
        "csi", [{"code": "000001", "name": "Ping An"}, {"code": "920002", "name": "Beijing stock"}]
    )
    stock_list.update_cached_stocks("us", [{"code": "AAPL", "name": "Apple"}])
    trade_calendar.update_cached_calendar(["2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"])

    def connect():
        manager = routing.create_default_manager()
        for mod in (stocks, indices):
            monkeypatch.setattr(mod, "get_manager", lambda: manager)
        monkeypatch.setattr(app.state, "manager", manager, raising=False)
        return manager

    yield TestClient(app), connect, requests_seen, replies
    for one_cache in caches:
        one_cache.clear()


def test_primary_serves_all_public_paths_before_fuyao(routed):
    client, connect, seen, _ = routed
    manager = connect()
    manager.get_fetcher("primary").healthy = True
    for root in (STOCKS, INDICES):
        kline = client.get(f"{root}/000001/kline", params=WINDOW)
        assert kline.status_code == 200, kline.text
        assert kline.json()["source"] == "PrimaryFetcher"
        quote = client.get(f"{root}/000001/quote")
        assert quote.status_code == 200
        assert quote.json()["source"] == "primary"
    rows = client.get(STOCKS, params=MARKET_PARAMS).json()
    assert rows[0]["quote"]["pe_ttm"] == 17
    assert not seen


def test_same_public_code_can_be_cached_as_stock_and_index(routed):
    client, connect, seen, replies = routed
    connect()
    replies[STOCK_PRICES + "/historical", 0] = payload([bar("2026-12-07"), bar("2026-12-01")])
    replies[INDEX_PRICES + "/historical", 0] = payload([bar("2026-12-01", 3200)])
    for root, expected in ((STOCKS, 12), (INDICES, 3200), (STOCKS, 12)):
        result = client.get(f"{root}/000001/kline", params=WINDOW)
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["source"] == "FuyaoFetcher"
        assert body["data"][0] == {
            "date": "2026-12-01",
            "open": expected - 1,
            "close": expected,
            "high": expected + 1,
            "low": expected - 2,
            "volume": 1234,
            "amount": 4567.5,
            "change_pct": None,
            "volume_unit": "share",
        }
    assert seen == [
        (
            STOCK_PRICES + "/historical",
            {
                "thscode": "000001.SZ",
                "interval": "1d",
                "start": 1796054400000,
                "end": 1796659199999,
                "adjust": "none",
            },
        ),
        (
            INDEX_PRICES + "/historical",
            {
                "thscode": "000001.SH",
                "interval": "1d",
                "start": 1796054400000,
                "end": 1796659199999,
            },
        ),
    ]


@pytest.mark.parametrize(
    ("period", "adjust", "interval", "upstream_adjust"),
    [
        ("weekly", "qfq", "1w", "forward"),
        ("monthly", "hfq", "1mo", "backward"),
        ("monthly", "", "1mo", "none"),
    ],
)
def test_stock_aggregate_series_checks_symbol_adjust_and_requested_dates(
    routed, period, adjust, interval, upstream_adjust
):
    client, connect, seen, replies = routed
    connect()
    path = STOCK_PRICES + "/historical-batch"
    replies[path, 0] = payload(
        [
            {"thscode": "920002.BJ", "item": [bar("2026-12-31"), bar("2026-12-04")]},
        ],
        interval=interval,
        adjust=upstream_adjust,
    )
    result = client.get(
        f"{STOCKS}/920002/kline", params={**WINDOW, "period": period, "adjust": adjust}
    )
    assert result.status_code == 200, result.text
    assert [row["date"] for row in result.json()["data"]] == ["2026-12-04"]
    assert seen[0][1]["thscodes"] == "920002.BJ"
    assert seen[0][1]["interval"] == interval
    assert seen[0][1]["adjust"] == upstream_adjust


@pytest.mark.parametrize(
    ("root", "code", "params"),
    [
        (STOCKS, "000001", {"start_date": "2016-12-06", "end_date": "2026-12-07"}),
        (STOCKS, "000001", {"start_date": "2026-12-07", "end_date": "2026-12-01"}),
        (INDICES, "000001", {"start_date": "2021-12-10", "end_date": "2026-12-07"}),
        (
            INDICES,
            "000001",
            {"start_date": "2021-12-11", "end_date": "2026-12-07", "indicators": "ma"},
        ),
        (INDICES, "000001", {**WINDOW, "period": "weekly"}),
        (STOCKS, "000001", {**WINDOW, "period": "5m"}),
        (STOCKS, "AAPL", WINDOW),
    ],
)
def test_out_of_scope_window_or_market_does_not_call_fuyao(routed, root, code, params):
    client, connect, seen, _ = routed
    connect()
    result = client.get(f"{root}/{code}/kline", params=params)
    expected = 400 if params["start_date"] > params["end_date"] else 503
    assert result.status_code == expected, result.text
    assert not seen


def test_exact_shanghai_index_history_lower_bound(routed):
    client, connect, seen, replies = routed
    connect()
    replies[INDEX_PRICES + "/historical", 0] = payload([bar("2021-12-13", 3200)])
    result = client.get(f"{INDICES}/000001/kline", params={**WINDOW, "start_date": "2021-12-11"})
    assert result.status_code == 200
    assert seen[0][1]["start"] == 1639152000000


@pytest.mark.parametrize(
    ("root", "code", "symbol", "path"),
    [
        (STOCKS, "000001", "000001.SZ", STOCK_PRICES),
        (STOCKS, "920002", "920002.BJ", STOCK_PRICES),
        (INDICES, "000001", "000001.SH", INDEX_PRICES),
        (INDICES, "000300", "000300.SH", INDEX_PRICES),
        (INDICES, "399001", "399001.SZ", INDEX_PRICES),
    ],
)
def test_quote_uses_asset_specific_snapshot_and_keeps_units(routed, root, code, symbol, path):
    client, connect, seen, replies = routed
    connect()
    ticker = {"000001.SH": "1A0001", "000300.SH": "1B0300"}.get(symbol, code)
    replies[path + "/snapshot", 0] = payload(
        [snapshot(symbol, ticker=ticker)], timestamp=ms("2026-12-11", "13:58:00")
    )
    result = client.get(f"{root}/{code}/quote")
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["code"] == code
    assert body["source"] == "FuyaoFetcher"
    assert body["change_pct"] == 1.75
    assert body["prev_close"] == 11.8
    assert body["volume"] == 1234 and body["amount"] == 4567.5
    if root == STOCKS:
        assert body["volume_unit"] == "share"
        assert body["pe_ttm"] is body["mcap_yi"] is body["limit_up"] is body["turnover_pct"] is None
    assert seen == [(path + "/snapshot", {"thscodes": symbol})]


@pytest.mark.parametrize(("enabled", "token"), [("false", "mock-token"), ("true", "   ")])
def test_disabled_or_missing_token_prevents_upstream_calls(routed, monkeypatch, enabled, token):
    client, connect, seen, _ = routed
    monkeypatch.setenv("FUYAO_ENABLED", enabled)
    monkeypatch.setenv("FUYAO_TOKEN", token)
    connect()
    for root in (STOCKS, INDICES):
        assert client.get(f"{root}/000001/kline", params=WINDOW).status_code == 503
        assert client.get(f"{root}/000001/quote").status_code == 503
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 503
    assert not seen


@pytest.mark.parametrize("reply", [payload([]), payload([], code=3002), requests.Timeout()])
def test_failed_or_empty_quote_fallback_is_not_reported_as_success(routed, reply):
    client, connect, seen, replies = routed
    connect()
    replies[STOCK_PRICES + "/snapshot", 0] = reply
    assert client.get(f"{STOCKS}/000001/quote").status_code == 503
    assert len(seen) == 1


def market_pages(replies, second=None):
    path = STOCK_PRICES + "/snapshot"
    now = ms("2026-12-11", "13:59:58")
    replies[path, 0] = payload(
        [snapshot("000001.SZ"), snapshot("000002.SZ", last_price=None)], total=3, timestamp=now
    )
    replies[path, 2] = (
        second
        if second is not None
        else payload(
            [snapshot("920002.BJ", price_change_ratio_pct=0)], total=3, timestamp=now - 1000
        )
    )


def test_all_market_uses_every_page_before_sort_slice_and_cache(routed, monkeypatch):
    client, connect, seen, replies = routed
    connect()
    monkeypatch.setattr(fuyao, "_SNAPSHOT_PAGE_SIZE", 2, raising=False)
    market_pages(replies)
    result = client.get(
        STOCKS, params={**MARKET_PARAMS, "sort_by": "change_pct", "offset": 1, "limit": 1}
    )
    assert result.status_code == 200, result.text
    (row,) = result.json()
    assert (row["code"], row["name"], row["exchange"], row["source"]) == (
        "920002",
        "Beijing stock",
        "BJ",
        "FuyaoFetcher",
    )
    assert row["quote"]["change_pct"] == 0
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 200
    assert [params for _, params in seen] == [{"limit": 2, "offset": 0}, {"limit": 2, "offset": 2}]


@pytest.mark.parametrize(
    "failure", ["http", "duplicate", "short", "different_total", "previous_session", "future_page"]
)
def test_bad_later_page_cannot_poison_session_cache(routed, monkeypatch, failure):
    client, connect, seen, replies = routed
    connect()
    monkeypatch.setattr(fuyao, "_SNAPSHOT_PAGE_SIZE", 2, raising=False)
    now = ms("2026-12-11", "13:59:58")
    market_pages(
        replies,
        {
            "http": requests.Timeout(),
            "duplicate": payload([snapshot("000001.SZ")], total=3, timestamp=now),
            "short": payload([], total=3, timestamp=now),
            "different_total": payload([snapshot("920002.BJ")], total=4, timestamp=now),
            "future_page": payload(
                [snapshot("920002.BJ")], total=3, timestamp=ms("2026-12-11", "15:05:00")
            ),
            "previous_session": payload(
                [snapshot("920002.BJ")], total=3, timestamp=ms("2026-12-11", "11:30:00")
            ),
        }[failure],
    )
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 503
    assert not market_quotes.get_stock_list_quote_cache()
    assert not market_quotes.get_stock_list_quote_slow()
    market_pages(replies)
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 200
    assert [params["offset"] for _, params in seen] == [0, 2, 0, 2]


def test_live_partial_bar_is_merged_before_indicator_computation(routed):
    client, connect, seen, replies = routed
    connect()
    replies[STOCK_PRICES + "/historical", 0] = payload(
        [
            bar("2026-12-04"),
            bar("2026-12-07"),
            bar("2026-12-08"),
            bar("2026-12-09"),
            bar("2026-12-10"),
        ]
    )
    replies[STOCK_PRICES + "/snapshot", 0] = payload(
        [snapshot("000001.SZ", last_price=13)], timestamp=ms("2026-12-11", "13:59:30")
    )
    result = client.get(
        f"{STOCKS}/000001/kline",
        params={
            "start_date": "2026-12-11",
            "end_date": "2026-12-11",
            "indicators": "ma",
        },
    )
    assert result.status_code == 200, result.text
    (row,) = result.json()["data"]
    assert row["date"] == "2026-12-11" and row["close"] == 13
    assert row["indicators"]["ma5"] == pytest.approx(12.2)
    assert seen[0][1]["start"] < ms("2026-12-04")
    assert [path for path, _ in seen] == [STOCK_PRICES + "/historical", STOCK_PRICES + "/snapshot"]


def test_explorer_shows_same_fallback_order_and_actual_methods(routed, monkeypatch):
    client, connect, _, _ = routed
    connect()
    for func, meta in _ROUTES.items():
        monkeypatch.setitem(REGISTRY, func, meta)
    body = client.get("/control/api-manifest").json()
    endpoints = {e["path"]: e for section in body["sections"] for e in section["endpoints"]}
    for path, method in {
        f"{STOCKS}/{{code}}/kline": "get_kline_data",
        f"{INDICES}/{{index_code}}/kline": "get_kline_data",
        f"{STOCKS}/{{stock_code}}/quote": "get_realtime_quote",
        f"{INDICES}/{{index_code}}/quote": "get_index_realtime_quote",
        STOCKS: "get_realtime_quotes",
    }.items():
        matching = [f["name"] for f in endpoints[path]["fetchers"] if f["method"] == method]
        assert matching[-2:] == ["PrimaryFetcher", "FuyaoFetcher"]
    for path, asset in (
        (f"{STOCKS}/{{code}}/kline", "stock"),
        (f"{INDICES}/{{index_code}}/kline", "index"),
    ):
        fuyao_entry = next(f for f in endpoints[path]["fetchers"] if f["name"] == "FuyaoFetcher")
        asset_parameter = next(p for p in fuyao_entry["signature"] if p["name"] == "asset")
        assert asset_parameter["default"] == asset


@pytest.mark.parametrize(
    "reply",
    [
        payload([]),
        payload([], code=3002),
        payload([{"thscode": "000001.SH", "item": [bar("2026-12-04")]}], interval="1w"),
        payload([{"thscode": "000001.SZ", "item": [bar("2026-12-04")]}], adjust="forward"),
        payload([{"thscode": "000001.SZ", "item": [bar("2026-12-04"), bar("2026-12-04")]}]),
    ],
)
def test_invalid_or_empty_historical_fallback_is_not_cached(routed, reply):
    client, connect, seen, replies = routed
    connect()
    path = STOCK_PRICES + "/historical-batch"
    replies[path, 0] = reply
    params = {**WINDOW, "period": "weekly"}
    assert client.get(f"{STOCKS}/000001/kline", params=params).status_code == 503
    replies[path, 0] = payload([{"thscode": "000001.SZ", "item": [bar("2026-12-04")]}])
    assert client.get(f"{STOCKS}/000001/kline", params=params).status_code == 200
    assert len(seen) == 2


def test_full_market_price_sort_uses_quote_values_before_pagination(routed, monkeypatch):
    client, connect, seen, replies = routed
    connect()
    monkeypatch.setattr(fuyao, "_SNAPSHOT_PAGE_SIZE", 2)
    market_pages(
        replies,
        payload(
            [snapshot("920002.BJ", last_price=14)], total=3, timestamp=ms("2026-12-11", "13:59:57")
        ),
    )
    params = {**MARKET_PARAMS, "sort_by": "price", "limit": 1}
    descending = client.get(STOCKS, params=params)
    ascending = client.get(STOCKS, params={**params, "sort_order": "asc"})
    assert descending.status_code == ascending.status_code == 200
    assert descending.json()[0]["code"] == "920002"
    assert ascending.json()[0]["code"] == "000001"
    assert len(seen) == 2


def test_full_market_rejects_a_pre_close_page_during_the_closed_session(routed, monkeypatch):
    client, connect, seen, replies = routed
    connect()
    after_close = datetime(2026, 12, 11, 15, 10, tzinfo=SHANGHAI_TZ)
    monkeypatch.setattr(
        fuyao.datetime, "now", classmethod(lambda cls, tz: after_close.astimezone(tz))
    )
    monkeypatch.setattr(fuyao, "_SNAPSHOT_PAGE_SIZE", 2)
    path = STOCK_PRICES + "/snapshot"
    ready = ms("2026-12-11", "15:00:02")
    replies[path, 0] = payload(
        [snapshot("000001.SZ"), snapshot("000002.SZ")], total=3, timestamp=ready
    )
    replies[path, 2] = payload(
        [snapshot("920002.BJ")], total=3, timestamp=ms("2026-12-11", "14:59:00")
    )
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 503
    assert not market_quotes.get_stock_list_quote_slow()
    replies[path, 2]["data"]["timestamp"] = ready + 1000
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 200
    assert client.get(STOCKS, params=MARKET_PARAMS).status_code == 200
    assert len(seen) == 4 and market_quotes.get_stock_list_quote_slow()


def test_historical_bar_without_turnover_keeps_null_amount(routed):
    client, connect, _, replies = routed
    connect()
    row = bar("2026-12-04")
    row["turnover"] = None
    replies[STOCK_PRICES + "/historical", 0] = payload([row])
    result = client.get(f"{STOCKS}/000001/kline", params=WINDOW)
    assert result.status_code == 200, result.text
    assert result.json()["data"][0]["amount"] is None


def test_unsupported_history_windows_do_not_trip_the_fuyao_breaker(routed):
    client, connect, seen, replies = routed
    connect()
    for _ in range(6):
        expired = client.get(
            f"{INDICES}/000001/kline", params={**WINDOW, "start_date": "2021-12-10"}
        )
        assert expired.status_code == 503
    assert not seen
    replies[STOCK_PRICES + "/historical", 0] = payload([bar("2026-12-04")])
    supported = client.get(f"{STOCKS}/000001/kline", params=WINDOW)
    assert supported.status_code == 200, supported.text
    assert supported.json()["source"] == "FuyaoFetcher"


@pytest.mark.parametrize(
    "ready",
    [
        ms("2026-12-10", "15:00:02"),
        ms("2026-12-11", "07:59:00"),
    ],
)
def test_preopen_quote_can_serve_last_close_without_appending_a_today_bar(
    routed, monkeypatch, ready
):
    client, connect, seen, replies = routed
    connect()
    preopen = datetime(2026, 12, 11, 8, 0, tzinfo=SHANGHAI_TZ)
    monkeypatch.setattr(fuyao.datetime, "now", classmethod(lambda cls, tz: preopen.astimezone(tz)))
    replies[STOCK_PRICES + "/snapshot", 0] = payload([snapshot("000001.SZ")], timestamp=ready)
    replies[STOCK_PRICES + "/historical", 0] = payload([bar("2026-12-10")])
    quote = client.get(f"{STOCKS}/000001/quote")
    assert quote.status_code == 200, quote.text
    assert quote.json()["current_price"] == 12
    history = client.get(
        f"{STOCKS}/000001/kline",
        params={
            "start_date": "2026-12-10",
            "end_date": "2026-12-11",
        },
    )
    assert history.status_code == 200, history.text
    assert [row["date"] for row in history.json()["data"]] == ["2026-12-10"]
    assert [path for path, _ in seen] == [
        STOCK_PRICES + "/snapshot",
        STOCK_PRICES + "/historical",
        STOCK_PRICES + "/snapshot",
    ]
