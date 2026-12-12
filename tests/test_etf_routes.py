"""Exercise the public ETF routes with the real manager and mocked HTTP responses."""

import json
import os
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from fastapi.testclient import TestClient

from stock_data.api import cache
from stock_data.api.endpoint_meta import REGISTRY
from stock_data.api.routes import etfs, helpers
from stock_data.data_provider import manager as routing
from stock_data.data_provider import market_quotes
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.fetchers.fuyao_fetcher import FuyaoFetcher
from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher
from stock_data.data_provider.manager import DataFetcherManager
from stock_data.data_provider.utils.market_time import SHANGHAI_TZ

ROOT = "/api/v1/etfs"
CATALOG = "/fund/list/etf"
TICKERS = "/api/meta/tickers/list"
SNAPSHOT = "/api/fund/market/snapshot"
HISTORY = "/api/fund/market/historical"
WINDOW = {"start_date": "2026-12-10", "end_date": "2026-12-11"}
SAMPLES = [("510500", "SH", "CSI 500 ETF"), ("159957", "SZ", "ChiNext ETF")]
_ROUTES = dict(REGISTRY)


def millis(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=SHANGHAI_TZ).timestamp() * 1000)


def payload(rows, **data):
    return {"code": 0, "data": {"item": rows, **data}}


def ticker(code, exchange, name):
    return {
        "thscode": f"{code}.{exchange}",
        "ticker": code,
        "name": name,
        "exchange": exchange,
        "asset_type": "fund-etf",
    }


@pytest.fixture
def routed(app, monkeypatch):
    from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao
    from stock_data.data_provider.fetchers import zhitu_fetcher as zhitu

    seen = []
    replies = {
        CATALOG: [
            {"dm": f"{code}.{exchange}", "mc": name, "jys": exchange.lower()}
            for code, exchange, name in SAMPLES
        ]
    }

    def request(url, *, params, timeout, **kwargs):
        path = urlsplit(url).path
        seen.append((path, params))
        reply = replies[path]
        if callable(reply):
            reply = reply(params=params, timeout=timeout)
        if isinstance(reply, Exception):
            raise reply
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(reply).encode()
        return result

    monkeypatch.setattr(requests, "get", request)
    monkeypatch.setenv("ZHITU_TOKEN", "zhitu-fixture")
    monkeypatch.setenv("FUYAO_TOKEN", "fuyao-fixture")
    monkeypatch.setenv("ZHITU_ENABLED", "true")
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    monkeypatch.setattr(zhitu.ZhituFetcher, "priority", 5)
    monkeypatch.setattr(fuyao.FuyaoFetcher, "priority", 7)
    monkeypatch.setattr(fuyao, "shanghai_today", lambda: "2026-12-12")
    monkeypatch.setattr(etfs, "shanghai_today", lambda: "2026-12-12")
    monkeypatch.setattr(
        market_quotes,
        "snapshot_readiness_floor",
        lambda now: datetime(2026, 12, 11, 15, tzinfo=SHANGHAI_TZ),
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 12, 12, tzinfo=SHANGHAI_TZ).astimezone(tz)

    monkeypatch.setattr(routing, "datetime", Clock, raising=False)
    monkeypatch.setattr(cache, "_ENABLE_CACHE", True)
    manager = DataFetcherManager([zhitu.ZhituFetcher(), fuyao.FuyaoFetcher()])
    monkeypatch.setattr(helpers, "_manager", manager)
    monkeypatch.setattr(app.state, "manager", manager, raising=False)

    caches = [value for key, value in vars(cache).items() if key.startswith("ETF_")]
    for ttl_cache in caches:
        ttl_cache.clear()
    yield TestClient(app), replies, seen
    for ttl_cache in caches:
        ttl_cache.clear()


def test_catalog_is_the_shenzhen_and_shanghai_identity_source(routed):
    client, _, seen = routed
    response = client.get(ROOT)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "source": "zhitu",
        "etfs": [
            {"code": "159957", "exchange": "SZ", "name": "ChiNext ETF"},
            {"code": "510500", "exchange": "SH", "name": "CSI 500 ETF"},
        ],
    }
    assert client.get(f"{ROOT}/510500.SZ/quote").status_code == 400
    assert client.get(f"{ROOT}/600519/quote").status_code == 400
    assert [path for path, _ in seen] == [CATALOG]


def test_catalog_omits_stock_rows_from_the_zhitu_feed(routed):
    client, replies, _ = routed
    replies[CATALOG] += [
        {"dm": "688411", "mc": "海博思创", "jys": "sh"},
        {"dm": "301299", "mc": "卓创资讯", "jys": "sz"},
        {"dm": "000001.SZ", "mc": "平安银行", "jys": "sz"},
    ]
    assert {entry["code"] for entry in client.get(ROOT).json()["etfs"]} == {"159957", "510500"}
    assert client.get(f"{ROOT}/688411/quote").status_code == 400
    assert client.get(f"{ROOT}/000001.SZ/quote").status_code == 400


def test_quote_can_resolve_an_etf_only_listed_in_the_fallback_catalog(routed):
    client, replies, seen = routed
    replies[CATALOG] = [replies[CATALOG][0]]
    replies[TICKERS] = payload([ticker("159957", "SZ", "ChiNext ETF")])
    replies["/fund/real/ssjy/159957"] = {"p": 1.534, "t": "2026-12-11 15:30:00"}
    response = client.get(f"{ROOT}/159957.SZ/quote")
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "ChiNext ETF"
    assert client.get(f"{ROOT}/159957/quote").json() == response.json()
    assert [path for path, _ in seen].count(TICKERS) == 1


def test_unlisted_etf_is_rejected_after_checking_an_empty_backup_catalog(routed):
    client, replies, _ = routed
    replies[TICKERS] = payload([])
    assert client.get(f"{ROOT}/511099/quote").status_code == 400


def test_stock_only_backup_catalog_cannot_confirm_an_etf_is_unlisted(routed, monkeypatch):
    client, replies, _ = routed
    monkeypatch.setattr(FuyaoFetcher, "priority", 1)
    replies[TICKERS] = payload([ticker("510500", "SH", "CSI 500 ETF")])
    replies[CATALOG] = [{"dm": "000001.SZ", "mc": "平安银行", "jys": "sz"}]
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "data_unavailable"


def test_shifted_fuyao_ticker_pages_do_not_cache_an_incomplete_catalog(routed, monkeypatch):
    from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao

    client, replies, _ = routed
    monkeypatch.setattr(fuyao, "_ETF_TICKER_PAGE_SIZE", 2)
    replies[CATALOG] = requests.Timeout()
    first = ticker("510500", "SH", "CSI 500 ETF")
    boundary = ticker("511000", "SH", "Bond ETF")
    last = ticker("159957", "SZ", "ChiNext ETF")

    def shifting_page(*, params, timeout):
        return payload([first, boundary] if params["offset"] == 0 else [last])

    replies[TICKERS] = shifting_page
    assert client.get(ROOT).status_code == 503

    def stable_page(*, params, timeout):
        offset = params["offset"]
        return payload([first, boundary, last][offset : offset + params["limit"]])

    replies[TICKERS] = stable_page
    assert {entry["code"] for entry in client.get(ROOT).json()["etfs"]} == {
        "510500",
        "511000",
        "159957",
    }


@pytest.mark.parametrize("code,exchange,name", SAMPLES)
def test_quote_uses_shares_and_preserves_missing_fields_across_cached_aliases(
    routed, code, exchange, name
):
    client, replies, seen = routed
    replies[f"/fund/real/ssjy/{code}"] = {
        "p": 1.534,
        "v": 1597922,
        "pv": 159792251,
        "tv": 0,
        "cje": 241775100,
        "pc": 0,
        "tr": 0,
        "zf": 3.3679,
        "t": "2026-12-11 15:30:00",
    }
    response = client.get(f"{ROOT}/{code}.{exchange.lower()}/quote")
    assert response.status_code == 200, response.text
    quote = response.json()
    assert quote["code"] == code
    assert quote["name"] == name
    assert quote["source"] == "zhitu"
    assert quote["volume"] == 159792251
    assert quote["volume_unit"] == "share"
    assert quote["current_price"] == 1.534
    assert quote["change_pct"] == 0
    assert quote["turnover_pct"] is None
    assert quote["open"] is None
    assert client.get(f"{ROOT}/{code}/quote").json() == quote
    assert [path for path, _ in seen] == [CATALOG, f"/fund/real/ssjy/{code}"]


def test_quote_and_catalog_fall_back_with_independent_provenance(routed):
    client, replies, seen = routed
    replies[CATALOG] = requests.Timeout()
    replies[TICKERS] = payload(
        [
            {
                "thscode": f"{code}.{exchange}",
                "ticker": code,
                "name": name,
                "exchange": exchange,
                "asset_type": "fund-etf",
                "currency": "CNY",
            }
            for code, exchange, name in SAMPLES
        ]
    )
    replies["/fund/real/ssjy/159957"] = {"p": None}
    replies[SNAPSHOT] = payload(
        [
            {
                "thscode": "159957.SZ",
                "ticker": "159957",
                "last_price": 1.534,
                "volume": 159792200,
                "turnover": 241775100,
                "turnover_ratio_pct": 2.1,
                "price_amplitude_ratio_pct": 3.3679,
            }
        ],
        timestamp=millis("2026-12-11T15:30:00"),
    )
    assert client.get(ROOT).json()["source"] == "fuyao"
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == 200, response.text
    quote = response.json()
    assert quote["source"] == "fuyao"
    assert quote["current_price"] == 1.534
    assert quote["volume"] == 159792200
    assert quote["turnover_pct"] == 2.1
    assert (SNAPSHOT, {"thscode": "159957.SZ"}) in seen
    assert next(params for path, params in seen if path == TICKERS)["asset_type"] == "fund-etf"


@pytest.mark.parametrize(
    "bad_price,stamp",
    [(0, "2026-12-11 15:30:00"), (True, "2026-12-11 15:30:00"), (1.5, "2026-12-03 15:30:00")],
)
def test_bad_or_stale_zhitu_quote_does_not_hide_a_fresh_fuyao_quote(routed, bad_price, stamp):
    client, replies, _ = routed
    replies["/fund/real/ssjy/159957"] = {"p": bad_price, "t": stamp}
    replies[SNAPSHOT] = payload(
        [{"thscode": "159957.SZ", "ticker": "159957", "last_price": 1.534}],
        timestamp=millis("2026-12-11T15:30:00"),
    )
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == 200, response.text
    assert response.json()["current_price"] == 1.534
    assert response.json()["source"] == "fuyao"


def test_afternoon_quote_takes_precedence_over_a_morning_snapshot(routed, monkeypatch):
    client, replies, _ = routed
    now = datetime(2026, 12, 11, 14, tzinfo=SHANGHAI_TZ)
    monkeypatch.setattr(routing, "datetime", SimpleNamespace(now=lambda tz: now.astimezone(tz)))
    monkeypatch.setattr(
        market_quotes, "snapshot_readiness_floor", lambda now: now.replace(hour=13, minute=59)
    )
    replies["/fund/real/ssjy/159957"] = {"p": 1.5, "t": "2026-12-11 10:00:00"}
    replies[SNAPSHOT] = payload(
        [{"thscode": "159957.SZ", "ticker": "159957", "last_price": 1.534}],
        timestamp=millis("2026-12-11T13:59:00"),
    )
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "fuyao"


@pytest.mark.parametrize("backup_date,source", [("2026-12-09", "zhitu"), ("2026-12-10", "fuyao")])
def test_latest_older_quote_is_returned_if_both_providers_have_only_prior_sessions(
    routed, backup_date, source
):
    client, replies, seen = routed
    replies["/fund/real/ssjy/159957"] = {"p": 1.5, "t": "2026-12-10 15:30:00"}
    replies[SNAPSHOT] = payload(
        [{"thscode": "159957.SZ", "ticker": "159957", "last_price": 1.534}],
        timestamp=millis(f"{backup_date}T15:31:00"),
    )
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == 200, response.text
    assert response.json()["source"] == source
    assert seen[-1][0] == SNAPSHOT


@pytest.mark.parametrize("code,exchange,name", SAMPLES)
def test_daily_history_is_forward_adjusted_and_clips_shanghai_dates(routed, code, exchange, name):
    client, replies, seen = routed
    symbol = f"{code}.{exchange}"
    replies[HISTORY] = payload(
        [
            {
                "date_ms": millis(day),
                "open_price": 4.728,
                "high_price": 4.769,
                "low_price": 4.687,
                "close_price": 4.759,
                "volume": 0,
                "turnover": amount,
            }
            for day, amount in [("2026-12-12", 4), ("2026-12-11", None), ("2026-12-10", 0)]
        ],
        thscode=symbol,
        interval="1d",
        adjust=None,
    )
    response = client.get(f"{ROOT}/{code}/kline", params=WINDOW)
    assert response.status_code == 200, response.text
    history = response.json()
    assert (history["code"], history["name"], history["source"]) == (code, name, "fuyao")
    assert (history["period"], history["adjust"]) == ("daily", "qfq")
    assert [row["date"] for row in history["data"]] == ["2026-12-10", "2026-12-11"]
    assert [row["amount"] for row in history["data"]] == [0, None]
    assert history["data"][0] == {
        "date": "2026-12-10",
        "frequency": "d",
        "open": 4.728,
        "high": 4.769,
        "low": 4.687,
        "close": 4.759,
        "volume": 0,
        "volume_unit": "share",
        "amount": 0,
        "change_pct": None,
    }
    assert (
        HISTORY,
        {
            "thscode": symbol,
            "interval": "1d",
            "start": millis("2026-12-10"),
            "end": millis("2026-12-12") - 1,
        },
    ) in seen
    assert client.get(f"{ROOT}/{symbol}/kline", params=WINDOW).json() == history
    assert [path for path, _ in seen].count(HISTORY) == 1


def test_daily_history_default_end_and_confirmed_empty_result(routed):
    client, replies, seen = routed
    replies[HISTORY] = {"code": 3002, "message": "No data", "data": None}
    response = client.get(f"{ROOT}/510500/kline", params={"start_date": "2026-12-12"})
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "fuyao"
    assert response.json()["data"] == []
    assert seen[-1][1]["end"] == millis("2026-12-13") - 1


def test_maximum_coverage_does_not_send_an_oversized_window(routed):
    client, replies, seen = routed
    replies[HISTORY] = payload([], thscode="510500.SH", interval="1d", adjust=None)
    response = client.get(
        f"{ROOT}/510500/kline", params={"start_date": "2015-01-01", "end_date": "2026-12-12"}
    )
    assert response.status_code == 200, response.text
    windows = [(params["start"], params["end"]) for path, params in seen if path == HISTORY]
    assert windows == [
        (millis("2021-12-12"), millis("2026-12-12") - 1),
        (millis("2026-12-12"), millis("2026-12-13") - 1),
    ]


def test_upstream_failures_are_retryable_without_changing_kline_semantics(routed):
    client, replies, seen = routed
    replies[HISTORY] = requests.Timeout()
    response = client.get(f"{ROOT}/510500/kline", params=WINDOW)
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "data_unavailable"
    assert [path for path, _ in seen] == [CATALOG, HISTORY]
    replies[HISTORY] = payload([], thscode="510500.SH", interval="1d", adjust=None)
    assert client.get(f"{ROOT}/510500/kline", params=WINDOW).status_code == 200


def test_kline_allows_a_slow_fuyao_history_response(routed):
    client, replies, _ = routed

    def slow_history(*, params, timeout):
        if timeout <= 12:
            raise requests.Timeout()
        return payload([], thscode="159957.SZ", interval="1d", adjust=None)

    replies[HISTORY] = slow_history
    response = client.get(f"{ROOT}/159957.SZ/kline", params=WINDOW)
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "fuyao"


def test_kline_rejects_dates_and_unsupported_options_before_fetching(routed):
    client, _, seen = routed
    url = f"{ROOT}/510500/kline"
    assert client.get(url).status_code == 422
    assert client.get(url, params={"start_date": "2026-1-01"}).status_code == 400
    assert client.get(url, params={**WINDOW, "start_date": "2026-12-12"}).status_code == 400
    assert client.get(url, params={**WINDOW, "period": "weekly"}).status_code == 422
    assert client.get(url, params={**WINDOW, "adjust": "hfq"}).status_code == 422
    assert not seen


def test_explorer_maps_etf_capabilities_to_their_actual_adapters(routed, monkeypatch):
    client, _, _ = routed
    for func, meta in _ROUTES.items():
        monkeypatch.setitem(REGISTRY, func, meta)
    manifest = client.get("/control/api-manifest").json()
    section = next(section for section in manifest["sections"] if section["id"] == "etfs")
    assert {
        row["path"]: [(f["name"], f["method"]) for f in row["fetchers"]]
        for row in section["endpoints"]
    } == {
        ROOT: [("ZhituFetcher", "get_all_etfs"), ("FuyaoFetcher", "get_all_etfs")],
        f"{ROOT}/{{code}}/quote": [
            ("ZhituFetcher", "get_etf_quote"),
            ("FuyaoFetcher", "get_etf_quote"),
        ],
        f"{ROOT}/{{code}}/kline": [("FuyaoFetcher", "get_etf_kline")],
    }


def test_explorer_etf_history_direct_probe_serializes_missing_fields(routed, monkeypatch):
    client, replies, _ = routed
    for func, meta in _ROUTES.items():
        monkeypatch.setitem(REGISTRY, func, meta)
    replies[HISTORY] = payload(
        [
            {
                "date_ms": millis("2026-12-11"),
                "open_price": 4.7,
                "high_price": 4.8,
                "low_price": 4.6,
                "close_price": 4.75,
                "volume": 1000,
            }
        ],
        thscode="510500.SH",
        interval="1d",
        adjust=None,
    )
    response = client.post(
        "/control/fetcher-test",
        json={
            "fetcher": "fuyao",
            "method": "get_etf_kline",
            "kwargs": {"symbol": "510500.SH", **WINDOW},
        },
    )
    assert response.json()["ok"] is True
    [bar] = response.json()["result"]
    assert bar["amount"] is None
    assert bar["pct_chg"] is None


@pytest.mark.parametrize(
    "fuyao_reply, status",
    [
        ({"code": 3002, "message": "No data"}, 404),
        ({"code": 3001, "message": "Unknown instrument"}, 503),
        (requests.Timeout(), 503),
    ],
)
def test_no_quote_is_distinct_from_an_upstream_failure(routed, fuyao_reply, status):
    client, replies, _ = routed
    replies["/fund/real/ssjy/159957"] = {}
    replies[SNAPSHOT] = fuyao_reply
    response = client.get(f"{ROOT}/159957/quote")
    assert response.status_code == status
    assert response.json()["detail"]["error"] == (
        "not_found" if status == 404 else "data_unavailable"
    )


@pytest.fixture(scope="module")
def live_client(app):
    for token in ("ZHITU_TOKEN", "FUYAO_TOKEN"):
        if not os.getenv(token):
            pytest.skip(f"{token} is not configured")
    caches = (cache.ETF_CATALOG_CACHE, cache.ETF_QUOTE_CACHE, cache.ETF_KLINE_CACHE)
    for ttl_cache in caches:
        ttl_cache.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ZhituFetcher, "priority", 5)
        patch.setattr(FuyaoFetcher, "priority", 7)
        patch.setattr(cache, "_ENABLE_CACHE", True)
        patch.setattr(helpers, "_manager", DataFetcherManager([ZhituFetcher(), FuyaoFetcher()]))
        yield TestClient(app)
    for ttl_cache in caches:
        ttl_cache.clear()


def live_payload(response):
    if response.status_code == 503:
        raise DataFetchError(response.json()["detail"]["message"].replace("\n", " "))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.live_network
def test_live_zhitu_catalog_and_both_etf_quotes(live_client):
    catalog = live_payload(live_client.get(ROOT))
    if catalog["source"] != "zhitu":
        pytest.xfail("Zhitu catalog unavailable; fuyao catalog served the route")
    assert {(item["code"], item["exchange"]) for item in catalog["etfs"]} >= {
        (code, exchange) for code, exchange, _ in SAMPLES
    }
    quotes = [
        live_payload(live_client.get(f"{ROOT}/{code}.{exchange}/quote"))
        for code, exchange, _ in SAMPLES
    ]
    if any(quote["source"] != "zhitu" for quote in quotes):
        pytest.xfail("At least one Zhitu quote used fuyao fallback")
    for (code, _, _), quote in zip(SAMPLES, quotes, strict=True):
        assert quote["code"] == code
        assert quote["current_price"] > 0
        assert quote["volume_unit"] == "share"


@pytest.mark.live_network
@pytest.mark.parametrize("symbol", ["510500.SH", "159957.SZ"])
def test_live_fuyao_forward_adjusted_history(live_client, symbol):
    history = live_payload(live_client.get(f"{ROOT}/{symbol}/kline", params=WINDOW))
    assert history["source"] == "fuyao"
    assert history["adjust"] == "qfq"
    assert [bar["date"] for bar in history["data"]] == ["2026-12-10", "2026-12-11"]
    assert all(bar["close"] > 0 for bar in history["data"])


@pytest.mark.live_network
def test_live_fuyao_catalog_contains_shanghai_and_shenzhen_etfs():
    fetcher = FuyaoFetcher()
    if not fetcher.is_available() or not fetcher.is_enabled():
        pytest.skip("fuyao is unavailable")
    rows = fetcher.get_all_etfs()
    assert {(row["code"], row["exchange"]) for row in rows} >= {
        (code, exchange) for code, exchange, _ in SAMPLES
    }


@pytest.mark.live_network
def test_live_fuyao_shenzhen_history_without_catalog_dependency():
    fetcher = FuyaoFetcher()
    if not fetcher.is_available() or not fetcher.is_enabled():
        pytest.skip("fuyao is unavailable")
    frame = fetcher.get_etf_kline("159957.SZ", "2026-12-01", "2026-12-11")
    assert frame["date"].dt.strftime("%Y-%m-%d").tolist()[-2:] == ["2026-12-10", "2026-12-11"]
    assert (frame["close"] > 0).all()
