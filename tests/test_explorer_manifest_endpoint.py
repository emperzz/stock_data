"""Integration tests for GET /control/api-manifest."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from stock_data.api.endpoint_meta import REGISTRY
from stock_data.server import app


@pytest.fixture
def client():
    return TestClient(app)


# Snapshot REGISTRY at module-load time. The `from stock_data.server import
# app` above triggered `from stock_data.api.routes import router`, which
# ran all `@endpoint_meta(...)` decorators and populated REGISTRY. Other
# test files (test_manifest.py, test_endpoint_meta.py) clear REGISTRY in
# their teardown, so by the time TestManifestFetchersField runs, REGISTRY
# is empty. Restoring from this snapshot guarantees a populated registry
# without the previous implementer's AST-walking hack.
_REGISTRY_SNAPSHOT: dict = dict(REGISTRY)


class TestApiManifestEndpoint:
    @pytest.fixture(autouse=True)
    def _clear_registry(self):
        """Clear REGISTRY around each test in this class only.

        `TestManifestFetchersField` relies on REGISTRY being populated, so
        it must NOT be affected by this autouse clear. Its own class-level
        autouse (below) restores the module-load snapshot.
        """
        REGISTRY.clear()
        yield
        REGISTRY.clear()

    def test_returns_200_and_expected_shape(self, client):
        response = client.get("/control/api-manifest")
        assert response.status_code == 200
        data = response.json()
        assert "meta" in data
        assert "sections" in data
        assert isinstance(data["sections"], list)
        assert "version" in data["meta"]
        assert "server_version" in data["meta"]
        assert "capabilities" in data["meta"]
        assert "generated_at" in data["meta"]
        assert data["meta"]["generated_at"] is not None
        # ISO 8601 string ending in 'Z' or '+00:00'
        assert data["meta"]["generated_at"].endswith(("Z", "+00:00"))

    def test_meta_capabilities_contain_known_flags(self, client):
        data = client.get("/control/api-manifest").json()
        caps = data["meta"]["capabilities"]
        for flag in ("STOCK_REALTIME_QUOTE", "STOCK_KLINE", "STOCK_BOARD"):
            assert flag in caps
            assert "label" in caps[flag]
            assert "icon" in caps[flag]

    def test_no_routes_yet_yields_empty_sections(self, client):
        # Registry is cleared by the autouse fixture, so no endpoints
        # carry @endpoint_meta in this test. Manifest should have 0
        # sections (control/* is excluded by tag filter).
        data = client.get("/control/api-manifest").json()
        assert data["sections"] == []


def test_app_state_has_manager_after_startup():
    """app.state.manager must be wired during lifespan startup.

    The manifest builder (added in subsequent tasks) enumerates fetchers per
    (market, capability) via app.state.manager. Tests that mock fetchers
    also need this hook to inject a fake manager.
    """
    from stock_data.data_provider.manager import DataFetcherManager

    with TestClient(app) as client:
        # Trigger lifespan startup/shutdown explicitly via the context manager.
        # Calling an endpoint forces lifespan to run before the request.
        client.get("/control/server/status")
        assert hasattr(app.state, "manager"), (
            "app.state.manager not set — manifest builder will fail to enumerate fetchers"
        )
        assert isinstance(app.state.manager, DataFetcherManager)


class TestManifestFetchersField:
    """Verify the new fetchers[] field on each endpoint node.

    These tests need REGISTRY populated. A class-level autouse fixture
    restores REGISTRY from the module-load snapshot before each test, so
    any teardown clearing from other test classes (or from
    TestApiManifestEndpoint) doesn't affect us.
    """

    @pytest.fixture(autouse=True)
    def _restore_registry(self):
        REGISTRY.clear()
        REGISTRY.update(_REGISTRY_SNAPSHOT)
        yield

    def _manifest(self):
        with TestClient(app) as client:
            client.get("/control/server/status")  # trigger lifespan
            resp = client.get("/control/api-manifest")
            resp.raise_for_status()
            return resp.json()

    def test_disabled_fetcher_reports_unavailable_in_manifest(self, monkeypatch):
        """A disabled fetcher must NOT report available=true in the manifest.

        The manifest computes `available` from is_available() alone, so a
        disabled fetcher whose token IS set would otherwise appear as a
        usable source with reason=null — and the "disabled by …" string
        would never surface, since `reason` is only evaluated when
        `available` is already False. is_available is forced True here so
        this asserts the enable switch specifically, not the token.
        """
        from stock_data.data_provider.fetchers.zhitu_fetcher import ZhituFetcher

        monkeypatch.setattr(ZhituFetcher, "is_available", lambda self: True)
        # Trigger lifespan FIRST — but do not fetch the manifest yet. The
        # manifest is a snapshot of _resolve_fetchers() at request time, so
        # env vars must be in place before the request. Lifespan is what
        # memoises the manager (get_manager() is a module global), and it
        # must run while the switch is still on: otherwise, if this test
        # were the first in a session to trigger it (e.g. run alone with
        # -k), the cached manager would be built without ZhituFetcher and
        # the earlier test_unavailable_fetcher_surfaces_... would hit
        # Task 4's ValueError instead of the None it guards for.
        with TestClient(app) as _client:
            _client.get("/control/server/status")

        monkeypatch.setenv("ZHITU_ENABLED", "false")
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{code}/info")
        zhitu = next((f for f in ep["fetchers"] if f["name"] == "ZhituFetcher"), None)
        assert zhitu is not None
        assert zhitu["available"] is False, (
            "disabled fetcher reported available=true — the manifest ignored "
            "<SLUG>_ENABLED and claims a source the manager cannot route to"
        )
        assert "ZHITU_ENABLED" in (zhitu["reason"] or ""), (
            f"expected the disabled reason in the manifest row; got {zhitu['reason']!r}"
        )

    def _endpoint(self, manifest: dict, method: str, path: str) -> dict:
        for sec in manifest["sections"]:
            for ep in sec["endpoints"]:
                if ep["method"] == method and ep["path"].endswith(path):
                    return ep
        pytest.fail(f"endpoint not found: {method} {path}")

    def test_every_endpoint_has_fetchers_field(self):
        m = self._manifest()
        for sec in m["sections"]:
            for ep in sec["endpoints"]:
                assert "fetchers" in ep, f"endpoint {ep['path']} missing fetchers field"
                assert isinstance(ep["fetchers"], list)

    def test_fuyao_financial_capability_is_history_only(self):
        manifest = self._manifest()
        history = self._endpoint(manifest, "GET", "/stocks/{stock_code}/financials/history")
        snapshot = self._endpoint(manifest, "GET", "/stocks/{stock_code}/financials")
        assert [
            entry["method"] for entry in history["fetchers"] if entry["name"] == "FuyaoFetcher"
        ] == ["get_financial_history"]
        assert all(entry["name"] != "FuyaoFetcher" for entry in snapshot["fetchers"])

    def test_disabled_fuyao_board_probe_does_not_contact_provider(self, client, monkeypatch):
        from stock_data.data_provider import FuyaoFetcher
        from stock_data.data_provider.manager import DataFetcherManager

        monkeypatch.setenv("FUYAO_ENABLED", "false")
        monkeypatch.setenv("FUYAO_TOKEN", "test-token")
        monkeypatch.setattr(client.app.state, "manager", DataFetcherManager(), raising=False)
        monkeypatch.setattr(
            "stock_data.explorer.manifest.get_builtin_fetcher_classes", lambda: [FuyaoFetcher]
        )
        http = Mock(side_effect=AssertionError("Unexpected fuyao request"))
        monkeypatch.setattr("requests.get", http)

        res = client.post(
            "/control/fetcher-test",
            json={"fetcher": "FuyaoFetcher", "method": "get_fuyao_board_catalog", "kwargs": {}},
        )

        assert res.status_code == 200
        assert res.json()["ok"] is False
        assert "FUYAO_ENABLED" in res.json()["error"]["message"]
        http.assert_not_called()

    def test_kline_endpoint_has_expected_fetchers(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{code}/kline")
        names = [f["name"] for f in ep["fetchers"]]
        # TushareFetcher is excluded — it requires TUSHARE_TOKEN and is
        # marked is_available()=False without it, so the manager skips
        # it. Assert only the token-free priorities: BaostockFetcher (1)
        # and AkshareFetcher (2). Both should always be present.
        for name in ("BaostockFetcher", "AkshareFetcher"):
            assert name in names, f"{name} missing from /stocks/.../kline fetchers"

    def test_kline_baostock_merged_dwm_and_min(self):
        """Approach A: BaostockFetcher supports DWM+MIN (rev 3 collapsed to STOCK_KLINE).
        Single row with capability=STOCK_KLINE, method=get_kline_data."""
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{code}/kline")
        baostock = next((f for f in ep["fetchers"] if f["name"] == "BaostockFetcher"), None)
        assert baostock is not None
        assert set(baostock["capabilities"]) == {"STOCK_KLINE"}
        assert baostock["method"] == "get_kline_data"

    def test_indicators_catalog_has_no_fetchers(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/indicators")
        assert ep["fetchers"] == []

    def test_dragon_tiger_daily_overrides_method(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/dragon-tiger")
        methods = {f["method"] for f in ep["fetchers"]}
        assert methods == {"get_daily_dragon_tiger"}, (
            f"expected only get_daily_dragon_tiger, got {methods}"
        )
        assert any(f["name"] == "FuyaoFetcher" for f in ep["fetchers"])

        per_stock = self._endpoint(m, "GET", "/stocks/{stock_code}/dragon-tiger")
        assert {f["method"] for f in per_stock["fetchers"]} == {"get_dragon_tiger"}
        assert all(f["name"] != "FuyaoFetcher" for f in per_stock["fetchers"])

    def test_fund_flow_daily_overrides_method(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{stock_code}/fund-flow/daily")
        methods = {f["method"] for f in ep["fetchers"]}
        assert methods == {"get_fund_flow_120d"}

    def test_board_stocks_overrides_method(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/boards/{board_code}/stocks")
        methods = {f["method"] for f in ep["fetchers"]}
        assert methods == {"get_board_stocks"}

    def test_signature_has_code_field_for_kline(self):
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{code}/kline")
        baostock = next(f for f in ep["fetchers"] if f["name"] == "BaostockFetcher")
        sig = baostock["signature"]
        code_param = next((p for p in sig if p["name"] in ("code", "stock_code")), None)
        assert code_param is not None
        assert code_param["required"] is True
        assert code_param["type"] == "string"

    def test_unavailable_fetcher_surfaces_with_available_false_and_reason(self, monkeypatch):
        """ZhituFetcher declares STOCK_INFO but is unavailable without ZHITU_TOKEN.

        The manifest must still list it under the STOCK_INFO endpoint with
        `available: false` and a non-empty `reason` string so users learn how
        to opt in. This is the test that would have caught the original gap
        ("only registered fetchers show up") which silently hid Zhitu from
        the explorer when its token wasn't set.
        """
        # Hermetic: simulate the "no token" scenario regardless of the
        # developer's local .env. ZhituFetcher was already instantiated
        # with the real ZHITU_TOKEN at app startup; patching os.getenv
        # here is too late. Instead, locate the registered instance and
        # blank its _token (ZhituFetcher.is_available() reads bool(_token)).
        with TestClient(app) as _client:
            _client.get("/control/server/status")  # trigger lifespan
            _registered = _client.app.state.manager.get_fetcher("ZhituFetcher")
            if _registered is not None:
                monkeypatch.setattr(_registered, "_token", "")
        m = self._manifest()
        ep = self._endpoint(m, "GET", "/stocks/{code}/info")
        zhitu = next((f for f in ep["fetchers"] if f["name"] == "ZhituFetcher"), None)
        assert zhitu is not None, (
            "ZhituFetcher missing from /stocks/{code}/info fetchers[] — "
            "the explorer should surface it with available=false so users "
            "see the full failover chain even when ZHITU_TOKEN is unset."
        )
        assert zhitu.get("available") is False, (
            f"ZhituFetcher should report available=false without ZHITU_TOKEN; "
            f"got available={zhitu.get('available')!r}"
        )
        assert zhitu.get("reason"), (
            "ZhituFetcher.unavailable_reason() returned no reason string — "
            "users need actionable guidance ('set ZHITU_TOKEN to enable')"
        )
        assert "ZHITU_TOKEN" in zhitu["reason"], (
            f"reason should mention the env var name; got {zhitu['reason']!r}"
        )
        assert zhitu["method"] == "get_stock_info"
        # Myquant is currently the registered fallback for this endpoint —
        # confirm the manifest order reflects the priority chain (Zhitu's 5
        # must come before Myquant's 9). Asserting on the fetcher's own
        # ``priority`` field is more durable than an index check — it doesn't
        # break if a third fetcher is inserted in between.
        #
        # Deliberately NOT asserting myquant["available"] is True: that was an
        # environment assumption (Myquant registered ⇒ its token is set and no
        # <SLUG>_ENABLED switch is off) masquerading as a contract. With
        # MYQUANT_ENABLED=false — or simply no MYQUANT_TOKEN — the row is
        # correctly available=false, and the old assertion failed for the
        # right reason. Only the stable ordering invariant is pinned here.
        myquant = next(f for f in ep["fetchers"] if f["name"] == "MyquantFetcher")
        assert zhitu["priority"] < myquant["priority"]
