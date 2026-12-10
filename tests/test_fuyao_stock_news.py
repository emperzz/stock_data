"""fuyao stock news through the fetcher, manager, and HTTP route."""

import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest
import requests
from cachetools import TTLCache

from stock_data.api import cache
from stock_data.api.routes import news
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.manager import create_default_manager

_STOCK_NEWS_URL = "https://fuyao.aicubes.cn/api/news/stock/timeline-list"
_FUYAO_RESULT = {
    "title": "个股资讯",
    "url": "https://news.10jqka.com.cn:443/example.shtml",
    "source_domain": "news.10jqka.com.cn",
    "publish_date": "2024-01-01",
    "publish_time": "2024-01-01 00:00:00",
    "media_name": "证券时报网",
    "summary": "摘要",
}


def _item(item_id="1_123", **overrides):
    return {
        "id": item_id,
        "title": "个股资讯",
        "jump_url": "https://news.10jqka.com.cn:443/example.shtml",
        "source": "证券时报网",
        "publish_time_ms": 1704038400123,
        "summary": "摘要",
        **overrides,
    }


def _response(body, status=200):
    response = requests.Response()
    response.status_code = status
    response.url = _STOCK_NEWS_URL
    response.encoding = "utf-8"
    response._content = json.dumps(body).encode("utf-8")
    return response


def _page(items, offset="", has_more=False):
    return _response({"code": 0, "data": {"items": items, "offset": offset, "has_more": has_more}})


@pytest.fixture
def fuyao_http(monkeypatch):
    get = Mock(side_effect=AssertionError("Unexpected fuyao HTTP request"))
    monkeypatch.setattr(requests, "get", get)
    return get


@pytest.fixture
def news_manager(monkeypatch):
    from stock_data.data_provider import EastMoneyFetcher, FuyaoFetcher, ThsFetcher

    monkeypatch.setenv("FUYAO_TOKEN", "test-api-key")
    for source in ("EASTMONEY", "FUYAO", "THS"):
        monkeypatch.setenv(f"{source}_ENABLED", "true")
    monkeypatch.setattr(EastMoneyFetcher, "priority", 6)
    monkeypatch.setattr(FuyaoFetcher, "priority", 7)
    monkeypatch.setattr(ThsFetcher, "priority", 7)
    return create_default_manager()


def test_default_stock_news_order():
    # Import in a fresh process so operator overrides in .env cannot change the defaults.
    env = dict(os.environ, FUYAO_TOKEN="test-api-key")
    for source in ("EASTMONEY", "FUYAO", "THS"):
        env.pop(f"{source}_PRIORITY", None)
        env[f"{source}_ENABLED"] = "true"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import dotenv; dotenv.load_dotenv = lambda *args, **kwargs: False; "
            "from stock_data.data_provider.manager import create_default_manager; "
            "from stock_data.data_provider.base import DataCapability; "
            "m = create_default_manager(); "
            "print(','.join(f.name for f in m._filter_by_capability('csi', "
            "DataCapability.STOCK_NEWS)))",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "EastMoneyFetcher,FuyaoFetcher,ThsFetcher"


def test_eastmoney_hit_skips_fallbacks(news_manager, fuyao_http, monkeypatch):
    eastmoney = news_manager.get_fetcher("eastmoney")
    ths = news_manager.get_fetcher("ths")
    monkeypatch.setattr(eastmoney, "get_stock_news", Mock(return_value=[{"title": "东财资讯"}]))
    ths_get = Mock()
    monkeypatch.setattr(ths, "get_stock_news", ths_get)

    assert news_manager.get_stock_news("300033") == ([{"title": "东财资讯"}], "EastMoneyFetcher")
    fuyao_http.assert_not_called()
    ths_get.assert_not_called()


def test_endpoint_uses_fuyao_after_eastmoney_fails(client, news_manager, fuyao_http, monkeypatch):
    eastmoney = news_manager.get_fetcher("eastmoney")
    ths = news_manager.get_fetcher("ths")
    monkeypatch.setattr(eastmoney, "get_stock_news", Mock(side_effect=DataFetchError("EM down")))
    ths_get = Mock()
    monkeypatch.setattr(ths, "get_stock_news", ths_get)
    monkeypatch.setattr(news, "get_manager", lambda: news_manager)
    response_cache = TTLCache(maxsize=4, ttl=300)
    monkeypatch.setattr(news, "get_news_search_cache", lambda: response_cache)
    monkeypatch.setattr(cache, "_ENABLE_CACHE", True)
    fuyao_http.side_effect = [
        _page([_item()]),
        _page([_item(), _item("1_456")]),
    ]

    path = "/api/v1/stocks/300033/news"
    response = client.get(path, params={"limit": 1})
    assert response.status_code == 200
    assert response.json() == {
        "code": "300033",
        "data": [_FUYAO_RESULT],
        "total": 1,
        "limit": 1,
        "source": "FuyaoFetcher",
    }
    assert client.get(path, params={"limit": 1}).json() == response.json()
    assert fuyao_http.call_count == 1
    assert client.get(path, params={"limit": 2}).json()["total"] == 2
    assert fuyao_http.call_count == 2
    ths_get.assert_not_called()


@pytest.mark.parametrize("config", ["missing", "blank", "disabled"])
def test_unavailable_fuyao_is_skipped(config, fuyao_http, monkeypatch):
    monkeypatch.setenv("EASTMONEY_ENABLED", "true")
    monkeypatch.setenv("THS_ENABLED", "true")
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    monkeypatch.setenv("FUYAO_TOKEN", "  " if config == "blank" else "test-api-key")
    if config == "missing":
        monkeypatch.delenv("FUYAO_TOKEN")
    if config == "disabled":
        monkeypatch.setenv("FUYAO_ENABLED", "false")
    manager = create_default_manager()
    with pytest.raises(ValueError, match="fuyao"):
        manager.get_fetcher("fuyao")
    monkeypatch.setattr(manager.get_fetcher("eastmoney"), "get_stock_news", Mock(return_value=[]))
    ths_result = [{"title": "旧 THS 资讯"}]
    monkeypatch.setattr(manager.get_fetcher("ths"), "get_stock_news", Mock(return_value=ths_result))

    assert manager.get_stock_news("600519") == (ths_result, "ThsFetcher")
    fuyao_http.assert_not_called()


@pytest.mark.parametrize(
    ("stock_code", "thscode"),
    [
        ("SH600519", "600519.SH"),
        ("688981.ss", "688981.SH"),
        ("000001", "000001.SZ"),
        ("300033.sz", "300033.SZ"),
        ("BJ430047", "430047.BJ"),
        ("830799.BJ", "830799.BJ"),
        ("920002", "920002.BJ"),
    ],
)
def test_sends_normalized_code_and_auth_header(stock_code, thscode, news_manager, fuyao_http):
    fuyao_http.side_effect = [_page([_item()])]

    assert news_manager.get_fetcher("fuyao").get_stock_news(stock_code, limit=1) == [_FUYAO_RESULT]
    assert fuyao_http.call_args.args == (_STOCK_NEWS_URL,)
    assert fuyao_http.call_args.kwargs["params"] == {
        "thscode": thscode,
        "offset": "first",
        "size": 1,
    }
    assert fuyao_http.call_args.kwargs["headers"]["X-api-key"] == "test-api-key"
    assert fuyao_http.call_args.kwargs["allow_redirects"] is False


def test_stock_news_deduplicates_ids_and_preserves_cursor(news_manager, fuyao_http):
    cursor = "1793592163.347126000"
    fuyao_http.side_effect = [
        _page([_item()], offset=cursor, has_more=True),
        _page(
            [
                _item(title="duplicate"),
                _item(
                    "1_456", title="无时间和来源", publish_time_ms=None, source=None, summary=None
                ),
                _item("1_789"),
            ],
            offset="unused",
            has_more=True,
        ),
    ]

    result = news_manager.get_fetcher("fuyao").get_stock_news("300033", limit=2)
    assert result == [
        _FUYAO_RESULT,
        {
            **_FUYAO_RESULT,
            "title": "无时间和来源",
            "publish_time": "",
            "publish_date": "",
            "media_name": "",
            "summary": "",
        },
    ]
    assert [call.kwargs["params"]["offset"] for call in fuyao_http.call_args_list] == [
        "first",
        cursor,
    ]


def test_empty_and_unsupported_stock_are_no_data(news_manager, fuyao_http):
    fuyao_http.side_effect = [_page([])]
    fetcher = news_manager.get_fetcher("fuyao")

    assert fetcher.get_stock_news("HK00700") == []
    fuyao_http.assert_not_called()
    assert fetcher.get_stock_news("300033") == []
    assert fuyao_http.call_count == 1


@pytest.mark.parametrize("ths_result", [[], [{"title": "旧 THS 资讯"}]])
def test_empty_fuyao_page_preserves_manager_fallback(
    ths_result, news_manager, fuyao_http, monkeypatch
):
    fuyao_http.side_effect = [_page([])]
    monkeypatch.setattr(
        news_manager.get_fetcher("eastmoney"), "get_stock_news", Mock(return_value=[])
    )
    ths_get = Mock(return_value=ths_result)
    monkeypatch.setattr(news_manager.get_fetcher("ths"), "get_stock_news", ths_get)

    assert news_manager.get_stock_news("300033") == (
        ths_result,
        "ThsFetcher" if ths_result else "",
    )
    assert fuyao_http.call_count == 1
    ths_get.assert_called_once_with("300033", 20)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (_response({"code": 0}, status=429), "HTTP 429"),
        (_response({"code": 0}, status=503), "HTTP 503"),
        (_response({"code": 4001, "message": "rate limited"}, status=200), "code 4001"),
        (_response({"code": 2001, "message": "auth failed"}, status=200), "code 2001"),
        (_response({"code": 0, "data": None}), "invalid page"),
        (requests.Timeout("timeout"), "timed out"),
    ],
    ids=["http-limit", "http-error", "business-limit", "business-error", "bad-page", "timeout"],
)
def test_upstream_failure_can_fall_back_to_ths(
    response, error, news_manager, fuyao_http, monkeypatch
):
    fuyao_http.side_effect = [response, response]
    with pytest.raises(DataFetchError, match=error):
        news_manager.get_fetcher("fuyao").get_stock_news("300033")

    monkeypatch.setattr(
        news_manager.get_fetcher("eastmoney"), "get_stock_news", Mock(return_value=[])
    )
    ths_result = [{"title": "旧 THS 资讯"}]
    monkeypatch.setattr(
        news_manager.get_fetcher("ths"), "get_stock_news", Mock(return_value=ths_result)
    )
    assert news_manager.get_stock_news("300033") == (ths_result, "ThsFetcher")
    assert fuyao_http.call_count == 2


@pytest.mark.parametrize(
    "next_page",
    [_response({"code": 4001}), _page([_item()], offset="first", has_more=True)],
    ids=["business-error", "repeated-cursor"],
)
def test_pagination_failure_falls_back_without_returning_partial_news(
    next_page, news_manager, fuyao_http, monkeypatch
):
    fuyao_http.side_effect = [_page([_item()], offset="next", has_more=True), next_page]
    monkeypatch.setattr(
        news_manager.get_fetcher("eastmoney"), "get_stock_news", Mock(return_value=[])
    )
    ths_result = [{"title": "旧 THS 资讯"}]
    monkeypatch.setattr(
        news_manager.get_fetcher("ths"), "get_stock_news", Mock(return_value=ths_result)
    )

    assert news_manager.get_stock_news("300033", limit=2) == (ths_result, "ThsFetcher")
    assert [call.kwargs["params"]["offset"] for call in fuyao_http.call_args_list] == [
        "first",
        "next",
    ]
