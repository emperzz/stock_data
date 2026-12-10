"""Per spec §5.5 -- /quote rejects period/adjust/days/start_date/end_date/indicators.

Quote is a snapshot endpoint. These parameters have no meaning for a snapshot
and must be rejected with 422 (user input error), not silently ignored.
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from stock_data.api.cache import get_quote_cache
from stock_data.api.routes import reset_manager, stocks
from stock_data.data_provider.core.types import UnifiedRealtimeQuote
from stock_data.data_provider.persistence import stock_list
from stock_data.server import app


@pytest.fixture(autouse=True)
def reset_before_test():
    """Reset manager state before each test."""
    reset_manager()
    yield


@pytest.fixture
def client():
    return TestClient(app)


@pytest.mark.parametrize(
    "bad_param", ["period", "adjust", "days", "start_date", "end_date", "indicators"]
)
def test_stocks_quote_rejects_bad_param(client, bad_param):
    """GET /stocks/{code}/quote?<bad_param>=foo -> 422."""
    r = client.get(f"/api/v1/stocks/600519/quote?{bad_param}=foo")
    assert r.status_code == 422, f"expected 422 for {bad_param}, got {r.status_code}"
    detail = r.json()["detail"]
    assert detail["error"] == "param_not_applicable"


@pytest.mark.parametrize(
    "bad_param", ["period", "adjust", "days", "start_date", "end_date", "indicators"]
)
def test_indices_quote_rejects_bad_param(client, bad_param):
    """GET /indices/{code}/quote?<bad_param>=foo -> 422."""
    r = client.get(f"/api/v1/indices/000300/quote?{bad_param}=foo")
    assert r.status_code == 422, f"expected 422 for {bad_param}, got {r.status_code}"
    detail = r.json()["detail"]
    assert detail["error"] == "param_not_applicable"


def test_stocks_quote_accepts_no_params(client, tmp_db, monkeypatch):
    stock_list.update_cached_stocks("csi", [{"code": "600519", "name": "贵州茅台"}])
    quote = UnifiedRealtimeQuote(code="600519", price=1500)
    mgr = SimpleNamespace(get_realtime_quote=lambda code: quote)
    monkeypatch.setattr(stocks, "get_manager", lambda: mgr)
    get_quote_cache().clear()

    r = client.get("/api/v1/stocks/600519/quote")

    get_quote_cache().clear()
    assert r.status_code == 200, r.text
    assert r.json()["current_price"] == 1500


def test_indices_quote_accepts_no_params(client):
    """GET /indices/{code}/quote with no extra params should not 422."""
    r = client.get("/api/v1/indices/000300/quote")
    # 200 = success, 404 = no fetcher available, 503 = all failed
    assert r.status_code in (200, 404, 503)
