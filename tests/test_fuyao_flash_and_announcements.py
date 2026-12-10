"""Fuyao list contracts exercised through real adapters and public routes."""

import json
from unittest.mock import Mock

import pytest
import requests

from stock_data.api import cache
from stock_data.api.routes import news, stocks
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.fetchers.cninfo_fetcher import CninfoFetcher
from stock_data.data_provider.fetchers.eastmoney_fetcher import EastMoneyFetcher
from stock_data.data_provider.fetchers.fuyao_fetcher import FuyaoFetcher
from stock_data.data_provider.fetchers.ths_fetcher import ThsFetcher
from stock_data.data_provider.manager import DataFetcherManager, create_default_manager

FLASH_URL = "https://fuyao.aicubes.cn/api/news/flash/list"
NOTICE_URL = "https://fuyao.aicubes.cn/api/news/notice/list"
TAGS = (21103, 21105, 21107, 33775, 21111, 34843)
FLASH_PATH = "/api/v1/news/flash"
NOTICE_PATH = "/api/v1/stocks/300033/announcements"
FLASH_TIME = 1704038400000  # 2024-01-01 midnight in Shanghai
NOTICE_URL_EXAMPLE = "http://news.10jqka.com.cn/field/sn/20261023/60233885.shtml"


def flash(item_id, seq, seconds, **overrides):
    return {
        "id": item_id,
        "seq": seq,
        "title": f"快讯 {item_id}",
        "encoded_url": f"https://news.10jqka.com.cn/20240101/{item_id}.shtml",
        "create_time_ms": FLASH_TIME + seconds * 1000,
        "summary": "快讯摘要",
        **overrides,
    }


def notice(seq="60233885", **overrides):
    return {
        "seq": seq,
        "title": "同花顺：2026年三季度报告",
        "date": "2026-10-23",
        "pc_url": NOTICE_URL_EXAMPLE,
        "type": None,
        "note_type": "001001001002001",
        **overrides,
    }


def page(items, **metadata):
    return {"code": 0, "data": {"items": items, **metadata}}


@pytest.fixture
def fuyao(monkeypatch):
    monkeypatch.setenv("FUYAO_TOKEN", "test-key")
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    return FuyaoFetcher()


@pytest.fixture
def upstream(monkeypatch):
    responses = {}

    def request(url, *, params, headers, timeout, allow_redirects):
        assert headers == {"X-api-key": "test-key"}
        assert timeout == 10
        assert allow_redirects is False
        if url == FLASH_URL:
            assert set(params) == {"tag_id", "seq"}
            key = (params["tag_id"], params["seq"])
        else:
            assert url == NOTICE_URL
            assert params["classify"] == "all"
            key = (params["thscode"], params["ctime"], params["limit"])
        value = responses.pop(key)
        status, body = value if isinstance(value, tuple) else (200, value)
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests, "get", request)
    return responses


def test_flash_merges_unique_items_and_pages_only_where_newer_rows_can_exist(fuyao, upstream):
    shared = flash("9007199254740993", "9223372036854775807", 12)
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    upstream[21103, "0"] = page([shared, flash("a", "9223372036854775806", 10)])
    upstream[21105, "0"] = page([shared, flash("hk", "500", 2)])
    upstream[21107, "0"] = page([flash("us", "800", 9)])
    upstream[21103, "9223372036854775806"] = page([flash("next", "700", 10, summary=None)])

    items = fuyao.fetch_flash_news(3)

    assert [item["title"] for item in items] == ["快讯 9007199254740993", "快讯 a", "快讯 next"]
    assert items[0] == {
        "title": "快讯 9007199254740993",
        "url": "https://news.10jqka.com.cn/20240101/9007199254740993.shtml",
        "source_domain": "news.10jqka.com.cn",
        "publish_time": "2024-01-01 00:00:12",
        "snippet": "快讯摘要",
    }
    assert items[2]["snippet"] == ""
    assert not upstream


def test_flash_short_result_requires_exhausting_all_columns(fuyao, upstream):
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    item = flash("1", "88", 12)
    upstream[21103, "0"] = page([item])
    upstream[21105, "0"] = page([item])
    upstream[21103, "88"] = upstream[21105, "88"] = page([])

    assert [item["title"] for item in fuyao.fetch_flash_news(200)] == ["快讯 1"]
    assert not upstream


def test_flash_repeated_cursor_cannot_return_partial_results(fuyao, upstream):
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    item = flash("1", "88", 12)
    upstream[21103, "0"] = upstream[21103, "88"] = page([item])

    with pytest.raises(DataFetchError, match="cursor"):
        fuyao.fetch_flash_news(2)


@pytest.mark.parametrize(
    ("failure", "message"),
    [(429, "HTTP 429"), (1003, "business code 1003")],
)
@pytest.mark.parametrize("method", ["flash", "notice"])
def test_later_page_failure_rejects_partial_results(fuyao, upstream, failure, message, method):
    rejected = (429, {}) if failure == 429 else {"code": failure}
    if method == "flash":
        upstream.update({(tag, "0"): page([]) for tag in TAGS})
        upstream[21103, "0"] = page([flash("1", "88", 12)])
        upstream[21103, "88"] = rejected
        fetch = lambda: fuyao.fetch_flash_news(2)  # noqa: E731
    else:
        upstream["300033.SZ", "0", 2] = page([notice()], next_ctime="1.79E9")
        upstream["300033.SZ", "1.79E9", 2] = rejected
        fetch = lambda: fuyao.get_announcements("300033", 2)  # noqa: E731

    with pytest.raises(DataFetchError, match=message):
        fetch()


def test_notice_preserves_opaque_cursor_and_deduplicates_by_seq(fuyao, upstream):
    cursor = "1.788797014689449E9"
    first = notice()
    upstream["300033.SZ", "0", 3] = page([first], next_ctime=cursor, total=1)
    upstream["300033.SZ", cursor, 3] = page(
        [first, notice("2", title="第二条", date=None), notice("3", title="第三条")],
        next_ctime="1.7E9",
    )

    items = fuyao.get_announcements("SZ300033", 3)

    assert [item["title"] for item in items] == [first["title"], "第二条", "第三条"]
    assert items[0] == {
        "title": first["title"],
        "date": "2026-10-23",
        "type": "",
        "url": NOTICE_URL_EXAMPLE,
        "raw_url": "",
    }
    assert items[1]["date"] == ""
    assert not upstream


def test_notice_stops_at_empty_page_and_accepts_a_short_result(fuyao, upstream):
    upstream["600519.SH", "0", 100] = page([notice()], next_ctime="1.79E9")
    upstream["600519.SH", "1.79E9", 100] = page([], next_ctime=None)
    assert len(fuyao.get_announcements("600519.ss", 100)) == 1
    assert not upstream


def test_notice_repeated_cursor_cannot_return_partial_results(fuyao, upstream):
    for cursor in ("0", "1.79E9"):
        upstream["300033.SZ", cursor, 2] = page([notice()], next_ctime="1.79E9")
    with pytest.raises(DataFetchError, match="cursor"):
        fuyao.get_announcements("300033", 2)


def test_empty_lists_are_valid_no_data(fuyao, upstream):
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    upstream["300033.SZ", "0", 30] = page([], next_ctime=None)
    assert fuyao.fetch_flash_news() == []
    assert fuyao.get_announcements("300033") == []
    assert not upstream


@pytest.mark.parametrize("configuration", ["missing-token", "disabled"])
def test_unconfigured_fuyao_is_skipped_by_manager_and_blocked_on_direct_reads(
    configuration, monkeypatch, upstream
):
    monkeypatch.setenv("FUYAO_ENABLED", "false" if configuration == "disabled" else "true")
    monkeypatch.setenv("FUYAO_TOKEN", "" if configuration == "missing-token" else "test-key")
    manager = create_default_manager()
    with pytest.raises(ValueError, match="fuyao"):
        manager.get_fetcher("fuyao")
    adapter = FuyaoFetcher()
    with pytest.raises(DataFetchError):
        adapter.fetch_flash_news(1)
    with pytest.raises(DataFetchError):
        adapter.get_announcements("300033", 1)


@pytest.fixture
def routed(client, fuyao, monkeypatch):
    providers = [EastMoneyFetcher(), ThsFetcher(), CninfoFetcher(), fuyao]
    for provider, priority in zip(providers, [6, 7, 8, 1], strict=True):
        monkeypatch.setattr(provider, "priority", priority)
    manager = DataFetcherManager(providers)
    monkeypatch.setattr(news, "get_manager", lambda: manager)
    monkeypatch.setattr(stocks, "get_manager", lambda: manager)
    monkeypatch.setattr(stocks.stock_list, "get_stock_name", lambda *args, **kwargs: "同花顺")
    monkeypatch.setattr(cache, "_ENABLE_CACHE", False)
    monkeypatch.setattr(client.app.state, "manager", manager)
    return providers[:3]


def test_public_flash_source_order_and_failure_mapping(client, routed, upstream, monkeypatch):
    eastmoney, ths, _ = routed
    row = {"title": "既有来源", "url": "https://example.com/story"}
    for provider in (eastmoney, ths):
        monkeypatch.setattr(provider, "fetch_flash_news", Mock(return_value=[row]))

    assert client.get(FLASH_PATH + "?limit=1").json()["source"] == "EastMoneyFetcher"
    eastmoney.fetch_flash_news.side_effect = DataFetchError("EastMoney unavailable")
    assert client.get(FLASH_PATH + "?limit=1").json()["source"] == "ThsFetcher"
    ths.fetch_flash_news.side_effect = DataFetchError("THS unavailable")
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    upstream[21103, "0"] = page([flash("1", "88", 0)])
    upstream[21107, "0"] = page([flash("2", "89", 1)])
    response = client.get(FLASH_PATH + "?limit=1")
    assert response.status_code == 200
    assert response.json() == {
        "data": [
            {
                "title": "快讯 2",
                "url": "https://news.10jqka.com.cn/20240101/2.shtml",
                "source_domain": "news.10jqka.com.cn",
                "publish_time": "2024-01-01 00:00:01",
                "snippet": "快讯摘要",
            }
        ],
        "limit": 1,
        "total": 1,
        "source": "FuyaoFetcher",
    }
    upstream.update({(tag, "0"): page([]) for tag in TAGS})
    upstream[34843, "0"] = (429, {})
    assert client.get(FLASH_PATH + "?limit=1").status_code == 503


def test_public_announcements_keeps_existing_source_order_and_ths_pdf(
    client, routed, upstream, monkeypatch
):
    for provider in routed:
        row = {"title": "既有公告", "raw_url": "https://example.com/test.pdf"}
        monkeypatch.setattr(provider, "get_announcements", Mock(return_value=[row]))

    for provider in routed:
        body = client.get(NOTICE_PATH + "?page_size=1").json()
        assert body["source"] == provider.name
        if provider.name == "ThsFetcher":
            assert body["announcements"][0]["raw_url"] == "https://example.com/test.pdf"
        provider.get_announcements.side_effect = DataFetchError("announcement provider unavailable")

    upstream["300033.SZ", "0", 1] = page([notice()], next_ctime="1.79E9")
    body = client.get(NOTICE_PATH + "?page_size=1").json()
    assert body["source"] == "FuyaoFetcher"
    assert body["total"] == 1
    assert body["announcements"][0]["url"] == NOTICE_URL_EXAMPLE
    assert body["announcements"][0]["raw_url"] == ""
    assert not upstream


def test_explorer_lists_the_same_fallbacks_and_methods(client, routed):
    manifest = client.get("/control/api-manifest").json()
    endpoints = {
        endpoint["path"]: endpoint
        for section in manifest["sections"]
        for endpoint in section["endpoints"]
    }
    for path, original, method in (
        (FLASH_PATH, ["EastMoneyFetcher", "ThsFetcher"], "fetch_flash_news"),
        (
            NOTICE_PATH.replace("300033", "{stock_code}"),
            ["EastMoneyFetcher", "ThsFetcher", "CninfoFetcher"],
            "get_announcements",
        ),
    ):
        providers = endpoints[path]["fetchers"]
        assert [provider["name"] for provider in providers] == [*original, "FuyaoFetcher"]
        assert providers[-1]["method"] == method
        assert providers[-1]["available"] is True
