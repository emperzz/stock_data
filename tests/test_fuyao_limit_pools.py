"""fuyao limit pools through the provider, public routes and SQLite."""

import json
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

from stock_data.api.routes import boards
from stock_data.data_provider import manager as routing
from stock_data.data_provider.base import DataCapability, DataFetchError
from stock_data.data_provider.fetchers.akshare.fetcher import AkshareFetcher
from stock_data.data_provider.fetchers.fuyao_fetcher import FuyaoFetcher
from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher
from stock_data.data_provider.fetchers.zzshare_fetcher import ZzshareFetcher
from stock_data.data_provider.persistence import pool_daily

DAY = "2026-12-10"
MIDNIGHT_MS = 1796832000000
POOL_PATH = "/api/v1/zt-pools"
REASON_PATH = "/api/v1/zt-reasons"


def stock(ticker=688797, exchange="SH", **fields):
    return {
        "thscode": f"{ticker:06d}.{exchange}",
        "ticker": f"{ticker:06d}",
        "name": "样本",
        "last_price": 212.16,
        "price_change_ratio_pct": 20,
        **fields,
    }


def page(*items, number=1, total=None):
    if total is None:
        total = len(items)
    return {
        "code": 0,
        "data": {
            "timestamp": 1796961600000 + number,  # Ready on Dec 11; may vary by request.
            "item": items,
            "pagination": {
                "page": number,
                "size": 200,
                "total": total,
                "pages": (total + 199) // 200,
            },
        },
    }


@pytest.fixture
def upstream(monkeypatch):
    responses = {}

    def request(url, *, params, headers, timeout, allow_redirects):
        assert headers == {"X-api-key": "test-key"}
        assert timeout == 10 and not allow_redirects
        base = "https://fuyao.aicubes.cn/api/a-share/special-data/"
        assert url.startswith(base)
        assert params["date_ms"] == MIDNIGHT_MS
        assert params["size"] == 200
        body = responses.pop((url.removeprefix(base), params["page"]))
        if isinstance(body, Exception):
            raise body
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests, "get", request)
    return responses


@pytest.fixture
def routed(app, tmp_db, monkeypatch):
    classes = [AkshareFetcher, ZhituFetcher, ZzshareFetcher, FuyaoFetcher]
    monkeypatch.setattr(routing, "get_builtin_fetcher_classes", lambda: classes)
    for fetcher, priority in zip(classes, (3, 5, 2, 7), strict=True):
        monkeypatch.setenv(fetcher.enabled_env_var(), "true")
        monkeypatch.setattr(fetcher, "priority", priority)
    for fetcher in classes[:-1]:
        monkeypatch.setattr(fetcher, "is_available", lambda self: True)
    monkeypatch.setenv("FUYAO_TOKEN", "test-key")
    akshare = Mock(return_value=None)
    zhitu = Mock(return_value=[])
    zzshare = Mock(return_value=None)
    monkeypatch.setattr(AkshareFetcher, "get_zt_pool", akshare)
    monkeypatch.setattr(ZhituFetcher, "get_zt_pool", zhitu)
    monkeypatch.setattr(ZzshareFetcher, "get_zt_reason", zzshare)
    manager = routing.create_default_manager()
    monkeypatch.setattr(boards, "get_manager", lambda: manager)
    monkeypatch.setattr(app.state, "manager", manager, raising=False)
    monkeypatch.setattr(boards, "is_cache_enabled", lambda: False)
    return TestClient(app), akshare, zhitu, zzshare


@pytest.mark.parametrize(
    ("pool_type", "endpoint", "item", "fields"),
    [
        (
            "zt",
            "limit-up-pool",
            stock(
                limit_up_time="10:29",
                continue_day_text="5天4板",
                continue_day_cnt=2,
                seal_money=63801816,
                max_seal_money=559931186.88,
                open_times=2,
            ),
            {
                "lb_count": 2,
                "zt_count": "5天4板",
                "seal_amount": 63801816,
                "seal_count": 2,
                "first_seal_time": "10:29:00",
            },
        ),
        (
            "dt",
            "limit-down-pool",
            stock(
                838,
                "SZ",
                price_change_ratio_pct=-10,
                first_limit_time="09:25",
                last_limit_time="09:49",
                turnover_ratio_pct=3.6717,
            ),
            {
                "first_seal_time": "09:25:00",
                "last_seal_time": "09:49:00",
                "turnover_pct": 3.6717,
            },
        ),
        (
            "zbgc",
            "limit-break-pool",
            stock(
                920001,
                "BJ",
                first_seal_time=None,
                last_seal_time="13:12",
                open_times=0,
                turnover=608116640,
                turnover_ratio_pct=15.5627,
            ),
            {
                "last_seal_time": "13:12:00",
                "seal_count": 0,
                "amount": 608116640,
                "turnover_pct": 15.5627,
            },
        ),
    ],
)
def test_public_pools_fall_back_with_type_specific_fields(
    routed, upstream, pool_type, endpoint, item, fields
):
    client, akshare, zhitu, _ = routed
    upstream[endpoint, 1] = page(item)
    params = {"type": pool_type, "date": DAY}
    response = client.get(POOL_PATH, params=params)

    assert response.status_code == 200
    assert response.json() == {
        "date": DAY,
        "type": pool_type,
        "source": "FuyaoFetcher",
        "total": 1,
        "warning": None,
        "stocks": [
            {
                **dict.fromkeys(
                    (
                        "amount",
                        "circ_mv",
                        "total_mv",
                        "turnover_pct",
                        "lb_count",
                        "first_seal_time",
                        "last_seal_time",
                        "seal_amount",
                        "seal_count",
                        "zt_count",
                    )
                ),
                "code": item["ticker"],
                "name": "样本",
                "price": 212.16,
                "change_pct": item["price_change_ratio_pct"],
                **fields,
            }
        ],
    }
    assert not upstream
    akshare.assert_called_once_with(pool_type, DAY)
    zhitu.assert_called_once_with(pool_type, DAY)
    cached = client.get(POOL_PATH, params=params).json()
    assert cached["source"] == "persistence"
    assert cached["stocks"] == response.json()["stocks"]


def test_public_reasons_fall_back_without_mislabeling_the_first_seal(routed, upstream):
    client, _, _, zzshare = routed
    upstream["limit-up-pool", 1] = page(
        stock(
            limit_up_reason="半导体设备",
            limit_up_time="10:29",
            continue_day_cnt=1,
            continue_day_text="首板",
            seal_money=0,
            max_seal_money=99,
            open_times=None,
        )
    )
    response = client.get(REASON_PATH, params={"date": DAY})
    assert response.status_code == 200
    assert response.json() == {
        "date": DAY,
        "type": "reason",
        "total": 1,
        "source": "FuyaoFetcher",
        "stocks": [
            {
                "code": "688797",
                "name": "样本",
                "price": 212.16,
                "change_pct": 20,
                "circ_mv": None,
                "turnover_rate": None,
                "lb_count": 1,
                "last_seal_time": None,
                "seal_amount": 0,
                "zt_count": "首板",
                "reason": "半导体设备",
            }
        ],
    }
    zzshare.assert_called_once_with(DAY)
    assert not upstream


@pytest.mark.parametrize(
    ("params", "provider", "source"),
    [
        ({"type": "zt"}, 1, "AkshareFetcher"),
        ({"type": "dt"}, 2, "ZhituFetcher"),
        ({}, 3, "ZzshareFetcher"),
    ],
)
def test_public_routes_keep_primary_provider_success(routed, monkeypatch, params, provider, source):
    client = routed[0]
    request = Mock(side_effect=AssertionError("primary provider already has data"))
    monkeypatch.setattr(requests, "get", request)
    routed[provider].return_value = [{"code": "600001", "name": "主源"}]
    response = client.get(POOL_PATH if params else REASON_PATH, params={"date": DAY, **params})
    assert response.status_code == 200
    assert response.json()["source"] == source
    assert response.json()["stocks"][0]["code"] == "600001"
    request.assert_not_called()
    if provider == 1:
        routed[2].assert_not_called()


@pytest.mark.parametrize(
    ("path", "params", "provider"), [(POOL_PATH, {"type": "zt"}, 2), (REASON_PATH, {}, 3)]
)
def test_invalid_legacy_rows_cannot_mask_fuyao(routed, upstream, path, params, provider):
    routed[provider].return_value = [
        {"code": "600001", "name": "旧源正常行"},
        {"code": "", "name": ""},
    ]
    upstream["limit-up-pool", 1] = page(stock())
    result = routed[0].get(path, params={"date": DAY, **params})
    assert result.status_code == 200
    assert result.json()["source"] == "FuyaoFetcher"
    assert [row["code"] for row in result.json()["stocks"]] == ["688797"]
    assert not upstream


def test_default_registration_and_explorer_show_both_fuyao_capabilities(routed):
    client = routed[0]
    manager = boards.get_manager()
    manifest = client.get("/control/api-manifest").json()
    endpoints = {
        endpoint["path"]: endpoint
        for section in manifest["sections"]
        for endpoint in section["endpoints"]
    }
    for path, capability, method, names in (
        (
            POOL_PATH,
            DataCapability.STOCK_ZT_POOL,
            "get_zt_pool",
            ["AkshareFetcher", "ZhituFetcher", "FuyaoFetcher"],
        ),
        (
            REASON_PATH,
            DataCapability.STOCK_ZT_REASON,
            "get_zt_reason",
            ["ZzshareFetcher", "FuyaoFetcher"],
        ),
    ):
        assert [f.name for f in manager._filter_by_capability("csi", capability)] == names
        providers = endpoints[path]["fetchers"]
        assert [f["name"] for f in providers] == names
        assert providers[-1]["method"] == method
        assert providers[-1]["available"]


@pytest.mark.parametrize(("enabled", "token"), [("false", "test-key"), ("true", "")])
def test_default_registration_skips_unconfigured_fuyao(routed, monkeypatch, enabled, token):
    monkeypatch.setenv("FUYAO_ENABLED", enabled)
    monkeypatch.setenv("FUYAO_TOKEN", token)
    manager = routing.create_default_manager()
    for capability in (DataCapability.STOCK_ZT_POOL, DataCapability.STOCK_ZT_REASON):
        assert not any(
            isinstance(f, FuyaoFetcher) for f in manager._filter_by_capability("csi", capability)
        )
    with pytest.raises(DataFetchError):
        FuyaoFetcher().get_zt_pool("zt", DAY)
    with pytest.raises(DataFetchError):
        FuyaoFetcher().get_zt_reason(DAY)


def test_complete_pagination_is_saved_as_one_historical_pool(routed, upstream):
    client = routed[0]
    upstream["limit-up-pool", 1] = page(*(stock(i) for i in range(600100, 600300)), total=201)
    upstream["limit-up-pool", 2] = page(stock(600300), total=201, number=2)
    response = client.get(POOL_PATH, params={"type": "zt", "date": DAY})
    assert response.status_code == 200
    assert response.json()["total"] == 201
    assert response.json()["stocks"][-1]["code"] == "600300"
    assert pool_daily.get_pool_count("zt", DAY) == 201
    assert not upstream


@pytest.mark.parametrize(
    "failure", ["repeat", "wrong-page", "empty-page", "count-changed", "timeout"]
)
@pytest.mark.parametrize("cached", [False, True])
def test_incomplete_refresh_does_not_replace_historical_cache(routed, upstream, failure, cached):
    client = routed[0]
    if cached:
        pool_daily.save_pool("zt", DAY, [{"code": "600519", "name": "已缓存"}])
    upstream["limit-up-pool", 1] = page(*(stock(i) for i in range(600100, 600300)), total=201)
    upstream["limit-up-pool", 2] = {
        "repeat": page(stock(600100), total=201, number=2),
        "wrong-page": page(stock(600300), total=201, number=1),
        "empty-page": page(total=201, number=2),
        "count-changed": page(stock(600300), total=202, number=2),
        "timeout": requests.Timeout(),
    }[failure]
    response = client.get(POOL_PATH, params={"type": "zt", "date": DAY, "refresh": "true"})
    if cached:
        assert response.status_code == 200
        assert response.json()["source"] == "persistence"
        assert [row["code"] for row in response.json()["stocks"]] == ["600519"]
    else:
        assert response.status_code == 503
        assert response.json()["detail"]["error"] == "data_unavailable"
    assert [row["code"] for row in pool_daily.get_pool_cached("zt", DAY)] == (
        ["600519"] if cached else []
    )
    assert not upstream


def test_verified_empty_pool_has_source_even_when_primary_errors(routed, upstream):
    client, akshare, _, _ = routed
    akshare.side_effect = DataFetchError("upstream unavailable")
    upstream["limit-down-pool", 1] = page()
    response = client.get(POOL_PATH, params={"type": "dt", "date": DAY})
    assert response.status_code == 200
    assert response.json()["source"] == "FuyaoFetcher"
    assert response.json()["total"] == 0


def test_verified_empty_limit_up_pool_returns_404_for_reasons(routed, upstream):
    upstream["limit-up-pool", 1] = page()
    response = routed[0].get(REASON_PATH, params={"date": DAY})
    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "not_found"
    assert not upstream


@pytest.mark.parametrize(
    "body",
    [
        {"code": 5003, "message": "Data source unavailable"},
        {"code": 0, "data": None},
        {"code": 0, "data": {"item": []}},
        page(stock(thscode="wrong")),
    ],
)
def test_no_coverage_and_malformed_payloads_surface_as_unavailable(routed, upstream, body):
    upstream["limit-down-pool", 1] = body
    response = routed[0].get(POOL_PATH, params={"type": "dt", "date": DAY})
    assert response.status_code == 503
    assert pool_daily.get_pool_count("dt", DAY) == 0
    assert not upstream


def test_complete_volatile_pool_is_not_persisted_by_default(routed, upstream, monkeypatch):
    monkeypatch.setattr(pool_daily, "is_volatile_date", lambda day: day == DAY)
    upstream["limit-up-pool", 1] = page(stock())
    response = routed[0].get(POOL_PATH, params={"type": "zt", "date": DAY})
    assert response.status_code == 200
    assert response.json()["source"] == "FuyaoFetcher"
    assert response.json()["warning"]
    assert pool_daily.get_pool_count("zt", DAY) == 0

    upstream["limit-up-pool", 1] = page(stock(), total=2)
    response = routed[0].get(POOL_PATH, params={"type": "zt", "date": DAY, "refresh": "true"})
    assert response.status_code == 503
    assert pool_daily.get_pool_count("zt", DAY) == 0
