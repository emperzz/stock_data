"""Public-route regressions for the fuyao cash dividend fallback."""

from datetime import date
from unittest.mock import Mock

import pytest
import requests

from stock_data.api import cache
from stock_data.api.routes import stocks
from stock_data.data_provider import manager as routing
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.fetchers import fuyao_fetcher as fuyao
from stock_data.data_provider.fetchers.baostock_fetcher import BaostockFetcher
from stock_data.data_provider.fetchers.eastmoney_fetcher import EastMoneyFetcher
from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher

URL = "https://fuyao.aicubes.cn/api/a-share/corporate-actions/adjustment-factors"
PATH = "/api/v1/stocks/920002/dividend"
SYMBOL = "920002.BJ"
TODAY = "2026-12-11"


def event(day, cash, shares=0, **fields):
    return {
        "ticker": "920002",
        "ex_date_ms": fuyao._shanghai_midnight_ms(date.fromisoformat(day)),
        "dividend_per_share": cash,
        "per_share_bonus": shares,
        **fields,
    }


def payload(*items, **fields):
    return {
        "code": 0,
        "data": {"thscode": SYMBOL, "ticker": "920002", "item": list(items), **fields},
    }


@pytest.fixture
def routed(monkeypatch):
    primaries = [BaostockFetcher, ZhituFetcher, EastMoneyFetcher]
    providers = [*primaries, fuyao.FuyaoFetcher]
    monkeypatch.setattr(routing, "get_builtin_fetcher_classes", lambda: providers)
    # Even an unusually high fuyao priority must leave it last for dividends.
    for cls, priority in zip(providers, (1, 5, 6, 0), strict=True):
        monkeypatch.setenv(cls.enabled_env_var(), "true")
        monkeypatch.setattr(cls, "priority", priority)
    monkeypatch.setenv("FUYAO_TOKEN", "mock-token")
    calls = []
    for cls in primaries:
        monkeypatch.setattr(cls, "is_available", lambda self: True)
        call = Mock(return_value=[])
        monkeypatch.setattr(cls, "get_dividend", call)
        calls.append(call)
    monkeypatch.setattr(fuyao, "shanghai_today", lambda: TODAY)
    monkeypatch.setattr(cache, "_ENABLE_CACHE", False)
    monkeypatch.setattr(stocks.stock_list, "get_stock_name", lambda *args, **kwargs: "万达轴承")
    http = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(requests, "get", http)

    def connect(body):
        http.return_value.json.return_value = body
        manager = routing.create_default_manager()
        monkeypatch.setattr(stocks, "get_manager", lambda: manager)

    return connect, calls, http


@pytest.mark.parametrize("winner", [0, 1, 2])
def test_existing_source_short_circuits_before_fuyao(client, routed, winner):
    connect, primaries, http = routed
    connect(payload())
    primaries[winner].return_value = [{"date": "2026-02-12", "bonus_rmb": 0.21}]

    response = client.get(PATH)

    assert response.status_code == 200
    assert (
        response.json()["source"] == ("BaostockFetcher", "ZhituFetcher", "EastMoneyFetcher")[winner]
    )
    for index, primary in enumerate(primaries):
        assert primary.call_count == int(index <= winner)
    http.assert_not_called()


def test_fuyao_returns_newest_implemented_cash_rows_in_yuan_per_share(client, routed):
    connect, primaries, http = routed
    connect(
        payload(
            event("2025-01-10", 0.2),
            event("2026-12-14", 0.201),
            event("2026-02-12", 0.21),
            event("2026-11-30", 0),  # The rights-issue sample has both amounts zero.
            event(TODAY, 0.168),
            event("2026-12-01", 0.1),
        )
    )
    primaries[0].side_effect = DataFetchError("baostock unavailable")
    primaries[2].side_effect = DataFetchError("eastmoney unavailable")

    response = client.get(PATH, params={"page_size": 2})

    assert response.status_code == 200
    assert response.json() == {
        "code": "920002",
        "name": "万达轴承",
        "source": "FuyaoFetcher",
        "records": [
            {
                "date": "2026-12-01",
                "bonus_rmb": 0.1,
                "bonus_ratio": 0,
                "transfer_ratio": 0,
                "plan": "实施",
            },
            {
                "date": "2026-02-12",
                "bonus_rmb": 0.21,
                "bonus_ratio": 0,
                "transfer_ratio": 0,
                "plan": "实施",
            },
        ],
    }
    for primary in primaries:
        primary.assert_called_once_with("920002", 2)
    http.assert_called_once_with(
        URL,
        params={"thscode": SYMBOL},
        headers={"X-api-key": "mock-token"},
        timeout=10,
        allow_redirects=False,
    )


@pytest.mark.parametrize("cash,shares", [(0, 0.45), (0.6, 0.4), (0.2, 0.4), (0.136, 0.3)])
def test_ambiguous_distribution_protects_requested_page(client, routed, cash, shares):
    connect, _, _ = routed
    connect(
        payload(
            event("2026-12-01", 0.1),
            event("2025-07-01", cash, shares),
            event("2025-01-10", 0.2),
        )
    )

    small_page = client.get(PATH, params={"page_size": 1})
    assert small_page.status_code == 200
    assert [row["date"] for row in small_page.json()["records"]] == ["2026-12-01"]
    assert client.get(PATH, params={"page_size": 2}).status_code == 503


@pytest.mark.parametrize("second_cash,second_shares", [(0.1, 0), (0.2, 0), (0, 0.4), (0, 0)])
def test_repeated_distribution_date_is_neither_merged_nor_deduplicated(
    client, routed, second_cash, second_shares
):
    connect, _, _ = routed
    connect(payload(event("2025-07-01", 0.1), event("2025-07-01", second_cash, second_shares)))
    assert client.get(PATH, params={"page_size": 1}).status_code == 503


@pytest.mark.parametrize("setting", ["FUYAO_TOKEN", "FUYAO_ENABLED"])
def test_fuyao_skipped_when_unconfigured(client, routed, monkeypatch, setting):
    monkeypatch.setenv(setting, "" if setting == "FUYAO_TOKEN" else "false")
    connect, primaries, http = routed
    primaries[0].side_effect = DataFetchError("baostock unavailable")
    connect(payload(event("2026-02-12", 0.21)))
    assert client.get(PATH).status_code == 503
    http.assert_not_called()


@pytest.mark.parametrize("code", ["HK00700", "AAPL"])
def test_non_a_share_keeps_existing_candidate_semantics(client, routed, monkeypatch, code):
    connect, _, http = routed
    connect(payload())
    path = f"/api/v1/stocks/{code}/dividend"
    assert client.get(path).status_code == 200  # The existing providers return empty.

    for provider in (BaostockFetcher, ZhituFetcher, EastMoneyFetcher):
        monkeypatch.setenv(provider.enabled_env_var(), "false")
    connect(payload())
    assert client.get(path).status_code == 503  # No eligible providers remain.
    http.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        payload(),
        payload(event("2022-04-29", 0), event("2026-12-14", 0.201)),
        {"code": 1002, "message": f"Unknown thscode: {SYMBOL}"},
        {"code": 3002, "message": f"No adjustment events for thscode={SYMBOL}"},
    ],
)
def test_no_coverage_uses_existing_empty_chain_semantics(client, routed, body):
    connect, primaries, http = routed
    connect(body)
    response = client.get(PATH)
    http.assert_called_once()
    assert response.status_code == 200
    assert response.json()["records"] == []
    assert response.json()["source"] == ""
    primaries[0].side_effect = DataFetchError("baostock unavailable")
    assert client.get(PATH).status_code == 503


@pytest.mark.parametrize(
    "body",
    [
        {"code": 3002, "message": "Data not ready"},
        {"code": 1002, "message": "Unknown thscode: 920001.BJ"},
        {"code": 0, "data": {"item": []}},
        payload(item=None),
        payload(thscode="920001.BJ"),
        payload(None),
        payload(event("2025-07-01", 0.2, ticker="920001")),
        payload(event("2025-07-01", None)),
        payload(event("2025-07-01", 0.2, None)),
        payload(event("2025-07-01", 0.2, False)),
        payload(event("2025-07-01", -0.2)),
        payload(event("2025-07-01", float("inf"))),
        payload(event("2025-07-01", 0.2, ex_date_ms=1751328000000)),  # UTC midnight
        payload(event("2025-07-01", 0.2, ex_date_ms="1751299200000")),
        payload(event("1980-01-01", 0.2)),
    ],
)
def test_bad_fuyao_response_uses_existing_failure_semantics(client, routed, body):
    connect, _, http = routed
    connect(body)
    assert client.get(PATH).status_code == 503
    http.assert_called_once()


@pytest.mark.parametrize("size", [0, 101])
def test_route_rejects_out_of_range_page_size(client, routed, size):
    connect, primaries, http = routed
    connect(payload())
    assert client.get(PATH, params={"page_size": size}).status_code == 422
    http.assert_not_called()
    for primary in primaries:
        primary.assert_not_called()
