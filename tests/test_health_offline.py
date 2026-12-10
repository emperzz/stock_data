from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from stock_data.api.routes import health
from stock_data.data_provider.base import SDKFetcherMixin
from stock_data.data_provider.fetchers.baostock_fetcher import BaostockFetcher
from stock_data.server import app


@pytest.mark.parametrize("details,enabled", [(False, True), (True, False)])
def test_health_skips_unneeded_sdk_initialization(monkeypatch, details, enabled):
    monkeypatch.setattr(health, "get_manager", lambda: SimpleNamespace(fetchers=[]))
    monkeypatch.setattr(SDKFetcherMixin, "_ensure_api", lambda self: None)
    login = Mock()
    monkeypatch.setattr(BaostockFetcher, "_ensure_api", login)
    monkeypatch.setenv("BAOSTOCK_ENABLED", "true" if enabled else "false")

    response = TestClient(app).get("/healthz", params={"details": details})

    assert response.status_code == 200
    login.assert_not_called()
    if details:
        baostock = next(s for s in response.json()["sources"] if s["name"] == "BaostockFetcher")
        assert not baostock["available"]
        assert "BAOSTOCK_ENABLED" in baostock["unavailable_reason"]
