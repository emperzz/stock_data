"""Stock aliases resolve to the same public code, data, and cache entry."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from stock_data.api import cache
from stock_data.api._helpers.agent_stock_profile import StockProfileData
from stock_data.api.routes import agent, boards, news, stocks
from stock_data.data_provider.persistence import board, stock_list


@pytest.fixture
def stock_client(app, tmp_db):
    stock_list.update_cached_stocks("csi", [{"code": "000001", "name": "平安银行"}])
    client = TestClient(app)
    yield client
    client.close()


@pytest.fixture
def board_memberships(stock_client):
    for source, board_code in (("eastmoney", "BK1048"), ("ths", "885595")):
        board.upsert_membership_bulk(
            source=source,
            board_code=board_code,
            board_name="测试板块",
            board_type="concept",
            subtype=None,
            stocks=[
                {"stock_code": "000001", "stock_name": "平安银行"},
                {"stock_code": "600519", "stock_name": "贵州茅台"},
            ],
        )


@pytest.mark.parametrize(
    ("endpoint", "method", "cache_name"),
    [
        ("dragon-tiger", "get_dragon_tiger", "DRAGONTIGER_CACHE"),
        ("margin", "get_margin_trading", "MARGIN_CACHE"),
        ("block-trade", "get_block_trade", "BLOCK_TRADE_CACHE"),
        ("holder-num", "get_holder_num_change", "HOLDER_NUM_CACHE"),
        ("dividend", "get_dividend", "DIVIDEND_CACHE"),
        ("fund-flow", "get_fund_flow_minute", "FUND_FLOW_MINUTE_CACHE"),
        ("fund-flow/daily", "get_fund_flow_120d", "FUND_FLOW_DAILY_CACHE"),
        ("reports", "get_reports", "REPORTS_CACHE"),
        ("announcements", "get_announcements", "ANNOUNCEMENTS_CACHE"),
        ("news", "get_stock_news", "NEWS_SEARCH_CACHE"),
    ],
)
def test_stock_detail_aliases_share_response_and_cache(
    stock_client, monkeypatch, endpoint, method, cache_name
):
    monkeypatch.setattr(cache, "_ENABLE_CACHE", True)
    response_cache = getattr(cache, cache_name)
    response_cache.clear()
    data = {"records": []} if endpoint == "dragon-tiger" else []
    fetch = Mock(return_value=(data, "EastMoneyFetcher"))
    manager = Mock(**{method: fetch})
    monkeypatch.setattr(news if endpoint == "news" else stocks, "get_manager", lambda: manager)

    try:
        aliased = stock_client.get(f"/api/v1/stocks/000001.SZ/{endpoint}")
        canonical = stock_client.get(f"/api/v1/stocks/000001/{endpoint}")
        prefixed = stock_client.get(f"/api/v1/stocks/sz000001/{endpoint}")
    finally:
        response_cache.clear()

    assert aliased.status_code == canonical.status_code == prefixed.status_code == 200
    assert aliased.json()["code"] == "000001"
    assert canonical.json() == prefixed.json() == aliased.json()
    fetch.assert_called_once()
    assert fetch.call_args.args[0] == "000001"


def test_stock_code_path_retains_length_limit(stock_client):
    overlong_code = "%20" * 21 + "000001"
    response = stock_client.get(f"/api/v1/stocks/{overlong_code}/margin")
    assert response.status_code == 422


def test_stock_boards_alias_uses_canonical_membership(stock_client, board_memberships, monkeypatch):
    monkeypatch.setattr(boards, "get_manager", Mock())

    params = {"source": "eastmoney"}
    aliased = stock_client.get("/api/v1/stocks/000001.SZ/boards", params=params)
    canonical = stock_client.get("/api/v1/stocks/000001/boards", params=params)

    assert aliased.status_code == canonical.status_code == 200
    assert aliased.json() == canonical.json()
    assert aliased.json()["code"] == "000001"
    assert [item["code"] for item in aliased.json()["data"]] == ["BK1048"]


def test_board_relationships_filter_accepts_stock_alias(stock_client, board_memberships):
    url = "/api/v1/boards/relationships"
    aliased = stock_client.post(url, json={"source": "ths", "stock_codes": ["sz000001"]})
    canonical = stock_client.post(url, json={"source": "ths", "stock_codes": ["000001"]})

    assert aliased.status_code == canonical.status_code == 200
    assert aliased.json() == canonical.json()
    assert [(row["board_code"], row["stock_code"]) for row in aliased.json()["rows"]] == [
        ("885595", "000001")
    ]


def test_agent_board_overlap_aliases_share_memberships_and_cache(
    stock_client, board_memberships, monkeypatch
):
    monkeypatch.setattr(cache, "_ENABLE_CACHE", True)
    monkeypatch.setattr(agent, "get_manager", Mock())
    monkeypatch.setattr(
        agent._stock_boards_helper,
        "fetch_stock_boards_quote_enrichment",
        Mock(return_value=(None, {})),
    )
    lookups = Mock(wraps=board.get_stock_memberships)
    monkeypatch.setattr(board, "get_stock_memberships", lookups)

    url = "/api/v1/agent/stocks/board-overlap"
    cache.QUOTE_CACHE.clear()
    try:
        aliased = stock_client.post(url, json={"codes": ["000001.SZ", "sh600519"]})
        payload = {"codes": ["000001", "600519"]}
        canonical = stock_client.post(url, json=payload)
        markdown = stock_client.post(url, params={"format": "md"}, json=payload)
    finally:
        cache.QUOTE_CACHE.clear()

    assert aliased.status_code == canonical.status_code == markdown.status_code == 200
    assert aliased.json() == canonical.json()
    assert [item["code"] for item in aliased.json()["sets"]] == ["000001", "600519"]
    assert aliased.json()["pairs"][0]["jaccard"] == 1.0
    assert "000001" in markdown.text and "000001.SZ" not in markdown.text
    assert [call.kwargs["stock_code"] for call in lookups.call_args_list] == ["000001", "600519"]


def test_agent_batch_profile_uses_canonical_codes_in_json_and_markdown(stock_client, monkeypatch):
    monkeypatch.setattr(agent, "get_manager", Mock())
    build_profile = Mock(return_value=StockProfileData(code="000001"))
    monkeypatch.setattr(agent, "build_stock_profile", build_profile)
    url = "/api/v1/agent/stocks/batch-profile"
    payload = {"codes": ["000001.SZ"]}

    result = stock_client.post(url, json=payload)
    markdown = stock_client.post(url, params={"format": "md"}, json=payload)

    assert result.status_code == markdown.status_code == 200
    assert result.json()["results"][0]["code"] == "000001"
    assert "000001" in markdown.text and "000001.SZ" not in markdown.text
    assert [call.args[1] for call in build_profile.call_args_list] == ["000001", "000001"]
