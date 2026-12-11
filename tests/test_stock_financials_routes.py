"""Route-layer contracts for /stocks/{code}/financials[, /history, /business-composition].

Spec rev2 §3 + §6. All upstream interaction is stubbed at the manager
boundary (monkeypatched get_manager, session-scoped `client` from conftest).
Pins: two-layer input validation (market gate BEFORE existence check),
the helper's new generic index-code fallback, coherent-empty → 200 +
nulls + source="", DataFetchError → 503, route-owned 400s for bad dates /
unavailable report_date, and cache fan-out (second identical call must not
re-enter the manager).
"""

from __future__ import annotations

from datetime import datetime

import pytest
from requests import Response

from stock_data.api.cache import (
    get_financial_history_cache,
    get_financial_snapshot_cache,
    get_main_business_cache,
)
from stock_data.api.routes import stocks as stocks_module
from stock_data.data_provider.base import DataCapability, DataFetchError
from stock_data.data_provider.fetchers.fuyao_fetcher import FuyaoFetcher
from stock_data.data_provider.manager import DataFetcherManager, create_default_manager
from stock_data.data_provider.utils.market_time import SHANGHAI_TZ

SNAP_OK = {
    "report_date": "2026-06-30",
    "pub_date": "2026-08-15",
    "eps": 13.8186,
    "roe_pct": 6.62,
    "gross_margin_pct": 89.48,
    "net_margin_pct": 48.59,
    "total_revenue_yi": 375.7516,
    "net_profit_attr_yi": 172.7437,
    "deduct_net_profit_attr_yi": 172.2422,
    "revenue_yoy_pct": -5.14,
    "net_profit_yoy_pct": -6.94,
    "revenue_qoq_pct": -31.75,
    "net_profit_qoq_pct": -36.49,
    "trade_date": "2026-09-30",
    "pe_ttm": 19.3209,
    "pe_lyr": 19.1129,
    "pb": 6.2621,
    "ps": 9.0821,
    "pcf": 37.5276,
    "market_cap_yi": 15733.777,
    "float_market_cap_yi": 15733.777,
    "total_share_wan_shares": 125008.1601,
    "float_share_wan_shares": 125008.1601,
    "turnover_ratio_pct": 0.3066,
}

HIST_OK = [
    {
        "report_date": "2026-03-31",
        "pub_date": "2026-04-25",
        "total_revenue_yi": 547.03,
        "net_profit_yi": 281.54,
        "net_profit_attr_yi": 272.43,
        "operating_profit_yi": 375.37,
        "deduct_net_profit_attr_yi": 272.4,
        "eps": 21.7545,
        "roe_pct": 10.57,
        "gross_margin_pct": 89.91,
        "net_margin_pct": 52.22,
        "revenue_yoy_pct": 6.54,
        "net_profit_yoy_pct": 1.37,
        "revenue_qoq_pct": 33.49,
        "net_profit_qoq_pct": 52.91,
    },
    {
        "report_date": "2026-06-30",
        "pub_date": "2026-08-15",
        "total_revenue_yi": 375.75,
        "net_profit_yi": 178.79,
        "net_profit_attr_yi": 172.74,
        "operating_profit_yi": 238.74,
        "deduct_net_profit_attr_yi": 172.24,
        "eps": 13.8186,
        "roe_pct": 6.62,
        "gross_margin_pct": 89.48,
        "net_margin_pct": 48.59,
        "revenue_yoy_pct": -5.14,
        "net_profit_yoy_pct": -6.94,
        "revenue_qoq_pct": -31.75,
        "net_profit_qoq_pct": -36.49,
    },
]

COMP_OK = {
    "report_date": "2026-06-30",
    "records": [
        {
            "category": "product",
            "item": "茅台酒",
            "rank": 1,
            "revenue_yi": 777.24,
            "revenue_share_pct": 85.69,
            "cost_yi": 60.01,
            "cost_share_pct": 63.34,
            "profit_yi": 717.24,
            "profit_share_pct": 88.3,
            "gross_margin_pct": 92.28,
        }
    ],
    "available_report_dates": ["2026-06-30"],
    "requested_report_date_available": None,
}


class FakeManager:
    def __init__(self):
        self.snapshot_result = (SNAP_OK, "ZzshareFetcher")
        self.history_result = (HIST_OK, "ZzshareFetcher")
        self.comp_result = (COMP_OK, "EastMoneyFetcher")
        self.raise_error = False
        self.calls: list[tuple] = []

    def _maybe_raise(self):
        if self.raise_error:
            raise DataFetchError("all fetchers down")

    def get_financial_snapshot(self, code):
        self.calls.append(("snapshot", code))
        self._maybe_raise()
        return self.snapshot_result

    def get_financial_history(self, code, start_date=None, end_date=None):
        self.calls.append(("history", code, start_date, end_date))
        self._maybe_raise()
        return self.history_result

    def get_main_business_composition(self, code, category=None, report_date=None):
        self.calls.append(("composition", code, category, report_date))
        self._maybe_raise()
        return self.comp_result


@pytest.fixture(autouse=True)
def _clear_financial_caches():
    caches = (
        get_financial_snapshot_cache(),
        get_financial_history_cache(),
        get_main_business_cache(),
    )
    for c in caches:
        c.clear()
    yield
    for c in caches:
        c.clear()


@pytest.fixture
def fm(monkeypatch):
    fake = FakeManager()
    monkeypatch.setattr(stocks_module, "get_manager", lambda: fake)
    names = {
        "600519": "贵州茅台",
        "000001": "平安银行",
        "920002": "倍益康",
        "HK00700": "腾讯控股",  # EXISTS in list — market gate must still 400 it
    }
    from stock_data.data_provider.utils.normalize import normalize_stock_code as _nsc

    monkeypatch.setattr(
        stocks_module.stock_list,
        "get_stock_name",
        lambda code, manager=None: names.get(_nsc(code), ""),
    )
    return fake


BASE = "/api/v1/stocks"


def _shanghai_ms(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=SHANGHAI_TZ).timestamp() * 1000)


def _fuyao_income(report, pub, revenue, profit, *, cost=None, eps=0.5):
    quarter = (int(report[5:7]) + 2) // 3
    return {
        "thscode": "920002.BJ",
        "ticker": "920002",
        "period": "quarterly",
        "fiscal_year": int(report[:4]),
        "fiscal_period": f"Q{quarter}",
        "period_end_ms": _shanghai_ms(report),
        "report_date_ms": _shanghai_ms(pub) if pub else None,
        "currency": "CNY",
        "operating_income": revenue,
        "operating_costs": cost,
        "operating_profit": profit,
        "parent_holder_net_profit": profit,
        "net_profit": profit,
        "basic_eps": eps,
    }


class _HistoryFetcher:
    supported_markets = {"csi"}
    supported_data_types = DataCapability.STOCK_FINANCIAL_SERIES

    def __init__(self, name, priority, result, calls):
        self.name, self.priority, self.result, self.calls = name, priority, result, calls

    def get_financial_history(self, code, start_date=None, end_date=None):
        self.calls.append(self.name)
        return self.result


@pytest.fixture
def fuyao_history(monkeypatch, fm):
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    monkeypatch.setenv("FUYAO_TOKEN", "fake-token")
    monkeypatch.setattr(
        "stock_data.data_provider.fetchers.fuyao_fetcher.shanghai_today", lambda: "2026-12-11"
    )
    monkeypatch.setattr(
        stocks_module.stock_list,
        "get_stock_name",
        lambda code, manager=None: "样本股票",
    )
    rows, calls = [], []
    fuyao = FuyaoFetcher()
    monkeypatch.setattr(fuyao, "priority", 7)
    zzshare = _HistoryFetcher("ZzshareFetcher", 2, [], calls)
    zhitu = _HistoryFetcher("ZhituFetcher", 5, [], calls)
    ths = _HistoryFetcher("ThsFetcher", 7, [], calls)
    monkeypatch.setattr(
        stocks_module, "get_manager", lambda: DataFetcherManager([zzshare, zhitu, fuyao, ths])
    )

    def request(url, params, label, *, empty_on_unknown_thscode):
        calls.append(params)
        assert url.endswith("/api/a-share/financials/income-statements")
        assert params["period"] == "quarterly"
        assert empty_on_unknown_thscode
        ordered = sorted(rows, key=lambda row: row["period_end_ms"], reverse=True)
        if "limit" in params:
            assert 12 < params["limit"] <= 20
            ordered = ordered[: params["limit"]]
        else:
            ordered = [
                row for row in ordered if params["start"] <= row["period_end_ms"] <= params["end"]
            ]
        return {"item": ordered}

    monkeypatch.setattr(fuyao, "_request", request)
    return rows, calls, fuyao, zzshare, ths


class TestFuyaoHistoryRoute:
    def test_bj_single_quarter_amounts_and_ratios(self, client, fuyao_history):
        rows, calls, *_ = fuyao_history
        rows.extend(
            [
                _fuyao_income("2025-03-31", "2025-04-24", 80e6, 10e6, cost=50e6),
                _fuyao_income("2025-06-30", "2025-08-25", 170e6, 30e6, cost=100e6),
                _fuyao_income("2025-09-30", "2025-10-28", 250e6, 45e6, cost=160e6),
                _fuyao_income("2025-12-31", "2026-04-24", 370e6, 70e6, cost=235e6),
                _fuyao_income("2026-03-31", "2026-04-24", 100e6, 0, cost=65e6, eps=0),
            ]
        )
        response = client.get(f"{BASE}/BJ920002/financials/history")
        assert response.status_code == 200
        data = response.json()
        assert data["code"] == "920002"
        assert data["basis"] == "single_quarter"
        assert data["source"] == "FuyaoFetcher"
        assert data["total"] == 5
        assert calls[:2] == ["ZzshareFetcher", "ZhituFetcher"]
        assert calls[2]["thscode"] == "920002.BJ"
        first, second, third, fourth, next_first = data["records"]
        assert [row["report_date"] for row in data["records"]] == [
            "2025-03-31",
            "2025-06-30",
            "2025-09-30",
            "2025-12-31",
            "2026-03-31",
        ]
        assert first["eps"] == 0.5
        assert second["pub_date"] == "2025-08-25"
        assert second["total_revenue_yi"] == pytest.approx(0.9)
        assert third["net_profit_yi"] == pytest.approx(0.15)
        assert fourth["total_revenue_yi"] == pytest.approx(1.2)
        assert fourth["net_profit_attr_yi"] == pytest.approx(0.25)
        assert fourth["operating_profit_yi"] == pytest.approx(0.25)
        assert fourth["gross_margin_pct"] == pytest.approx(37.5)
        assert fourth["net_margin_pct"] == pytest.approx(20.8333333)
        assert fourth["revenue_qoq_pct"] == pytest.approx(50)
        for field in ("eps", "roe_pct", "deduct_net_profit_attr_yi"):
            assert fourth[field] is None
        assert next_first["eps"] == next_first["net_profit_attr_yi"] == 0
        assert next_first["total_revenue_yi"] == 1
        assert next_first["revenue_yoy_pct"] == pytest.approx(25)
        assert next_first["net_profit_qoq_pct"] == pytest.approx(-100)

    @pytest.mark.parametrize("end", ["", "&end_date=20260630"])
    def test_date_window_fetches_previous_quarter_and_preserves_field_null(
        self, client, fuyao_history, end
    ):
        rows, calls, *_ = fuyao_history
        rows.extend(
            [
                _fuyao_income("2026-03-31", "2026-04-24", 100e6, None),
                _fuyao_income("2026-06-30", "2026-08-03", 130e6, 25e6, cost=10e6),
            ]
        )
        data = client.get(f"{BASE}/920002/financials/history?start_date=20260630{end}").json()
        assert data["source"] == "FuyaoFetcher"
        assert data["total"] == 1
        assert data["records"][0]["total_revenue_yi"] == pytest.approx(0.3)
        assert data["records"][0]["net_profit_attr_yi"] is None
        assert data["records"][0]["gross_margin_pct"] is None
        request = calls[-1]
        assert request["start"] <= _shanghai_ms("2026-03-31")
        assert request["end"] == _shanghai_ms("2026-06-30" if end else "2026-12-11")
        assert "limit" not in request

    def test_gaps_comparative_dates_and_conflicting_rows_stay_unknown(self, client, fuyao_history):
        rows, *_ = fuyao_history
        rows.extend(
            [
                _fuyao_income("2024-09-30", "2024-10-30", 250e6, 25e6),
                _fuyao_income("2024-08-31", "2024-09-30", 170e6, 20e6),
                _fuyao_income("2024-12-31", "2025-04-24", 270e6, 30e6),
                _fuyao_income("2025-03-31", None, 80e6, 10e6),
                _fuyao_income("2025-06-30", "2025-08-25", 170e6, 25e6),
                _fuyao_income("2025-06-30", "2025-08-25", 171e6, 25e6),
                _fuyao_income("2025-09-30", "2026-10-28", 250e6, 40e6),
                _fuyao_income("2025-12-31", "2026-04-24", 370e6, 70e6),
                _fuyao_income("2026-03-31", "2026-04-24", 110e6, 20e6),
            ]
        )
        data = client.get(f"{BASE}/920002/financials/history").json()
        series = {row["report_date"]: row for row in data["records"]}
        assert "2024-08-31" not in series
        for report in ("2024-09-30", "2025-06-30", "2025-09-30", "2025-12-31"):
            assert series[report]["total_revenue_yi"] is None
        assert series["2024-12-31"]["total_revenue_yi"] == pytest.approx(0.2)
        assert series["2025-03-31"]["total_revenue_yi"] == pytest.approx(0.8)
        assert series["2025-03-31"]["pub_date"] is None
        assert series["2025-06-30"]["pub_date"] is None
        assert series["2025-09-30"]["pub_date"] is None
        assert series["2026-03-31"]["revenue_yoy_pct"] is None

    def test_q4_window_falls_back_when_q3_is_a_later_comparative(self, client, fuyao_history):
        rows, _, _, _, ths = fuyao_history
        rows.extend(
            [
                _fuyao_income("2025-09-30", "2026-10-28", 250e6, 40e6),
                _fuyao_income("2025-12-31", "2026-04-24", 370e6, 70e6),
            ]
        )
        ths.result = [{"report_date": "2025-12-31", "total_revenue_yi": 1.2}]
        data = client.get(
            f"{BASE}/920002/financials/history?start_date=20251231&end_date=20251231"
        ).json()
        assert data["source"] == "ThsFetcher"
        assert data["records"][0]["total_revenue_yi"] == 1.2
        assert data["records"][0]["pub_date"] is None

    def test_default_returns_twelve_but_end_only_keeps_every_covered_period(
        self, client, fuyao_history
    ):
        rows, calls, *_ = fuyao_history
        for year in range(2022, 2026):
            for period, pub in (("03-31", "04-15"), ("06-30", "08-15"), ("09-30", "10-15")):
                rows.append(_fuyao_income(f"{year}-{period}", f"{year}-{pub}", 120e6, 20e6))
            rows.append(_fuyao_income(f"{year}-12-31", f"{year + 1}-04-15", 160e6, 30e6))
        default = client.get(f"{BASE}/920002/financials/history").json()
        assert default["total"] == 12
        assert default["records"][0]["report_date"] == "2023-03-31"
        calls.clear()
        earlier = client.get(f"{BASE}/920002/financials/history?end_date=20250630").json()
        assert earlier["total"] == 14
        assert earlier["records"][-1]["report_date"] == "2025-06-30"
        windows = [params for params in calls if isinstance(params, dict)]
        assert windows
        assert all("limit" not in params for params in windows)

    @pytest.mark.parametrize("failure", ["empty", "business", "wrong_symbol"])
    def test_legacy_ths_serves_when_fuyao_cannot(self, client, fuyao_history, monkeypatch, failure):
        rows, calls, fuyao, _, ths = fuyao_history
        ths.result = HIST_OK
        if failure == "business":

            def fail(*args, **kwargs):
                raise DataFetchError("fuyao financial income business code 5003")

            monkeypatch.setattr(fuyao, "_request", fail)
        elif failure == "wrong_symbol":
            rows.append(
                dict(_fuyao_income("2026-03-31", "2026-04-24", 100e6, 0), thscode="920001.BJ")
            )
        data = client.get(f"{BASE}/920002/financials/history").json()
        assert data["source"] == "ThsFetcher"
        assert calls[:2] == ["ZzshareFetcher", "ZhituFetcher"]
        assert calls[-1] == "ThsFetcher"

    @pytest.mark.parametrize(
        "code,thscode", [("600519", "600519.SH"), ("000001", "000001.SZ"), ("920002", "920002.BJ")]
    )
    def test_a_shares_follow_the_same_default_priority(self, client, fuyao_history, code, thscode):
        rows, calls, _, zzshare, ths = fuyao_history
        rows.append(
            dict(
                _fuyao_income("2026-03-31", "2026-04-24", 100e6, 0),
                thscode=thscode,
                ticker=code,
            )
        )
        zzshare.result = ths.result = HIST_OK
        path = f"{BASE}/{code}/financials/history"
        assert client.get(path).json()["source"] == "ZzshareFetcher"
        assert calls == ["ZzshareFetcher"]
        calls.clear()
        zzshare.result = []
        assert client.get(f"{path}?start_date=20260331").json()["source"] == "FuyaoFetcher"
        assert calls[:2] == ["ZzshareFetcher", "ZhituFetcher"]
        assert calls[2]["thscode"] == thscode
        assert len(calls) == 3

    def test_bj_honors_configured_fuyao_priority(self, client, fuyao_history, monkeypatch):
        rows, calls, fuyao, _, ths = fuyao_history
        rows.append(_fuyao_income("2026-03-31", "2026-04-24", 100e6, 0))
        ths.result = HIST_OK
        monkeypatch.setattr(fuyao, "priority", 8)
        assert client.get(f"{BASE}/920002/financials/history").json()["source"] == "ThsFetcher"
        assert calls == ["ZzshareFetcher", "ZhituFetcher", "ThsFetcher"]

    @pytest.mark.parametrize("env,value", [("FUYAO_ENABLED", "false"), ("FUYAO_TOKEN", "")])
    def test_unconfigured_fuyao_is_skipped(self, client, monkeypatch, fm, env, value):
        calls = []

        class Legacy(_HistoryFetcher):
            def __init__(self):
                super().__init__("ThsFetcher", 7, HIST_OK, calls)

            @classmethod
            def is_enabled(cls):
                return True

            def is_available(self):
                return True

        monkeypatch.setenv("FUYAO_ENABLED", "true")
        monkeypatch.setenv("FUYAO_TOKEN", "fake-token")
        monkeypatch.setenv(env, value)
        monkeypatch.setattr(
            "stock_data.data_provider.manager.get_builtin_fetcher_classes",
            lambda: [FuyaoFetcher, Legacy],
        )
        manager = create_default_manager()
        monkeypatch.setattr(stocks_module, "get_manager", lambda: manager)
        assert client.get(f"{BASE}/920002/financials/history").json()["source"] == "ThsFetcher"
        assert calls == ["ThsFetcher"]

    def test_coherent_no_coverage_is_distinct_from_request_error(
        self, client, fuyao_history, monkeypatch
    ):
        _, _, fuyao, *_ = fuyao_history
        response = client.get(f"{BASE}/920002/financials/history")
        assert response.status_code == 200
        assert response.json()["records"] == []
        assert response.json()["source"] == ""

        def fail(*args, **kwargs):
            raise DataFetchError("fuyao financial income request timed out")

        monkeypatch.setattr(fuyao, "_request", fail)
        response = client.get(f"{BASE}/920002/financials/history?start_date=20240101")
        assert response.status_code == 503

    @pytest.mark.parametrize(
        "payload,status",
        [
            (b'{"code":1002,"message":"Unknown thscode","data":null}', 200),
            (b'{"code":1002,"message":"Invalid parameter","data":null}', 503),
        ],
    )
    def test_fuyao_symbol_missing_from_provider_catalog(
        self, client, fm, monkeypatch, payload, status
    ):
        monkeypatch.setenv("FUYAO_ENABLED", "true")
        monkeypatch.setenv("FUYAO_TOKEN", "fake-token")
        manager = DataFetcherManager([FuyaoFetcher(), _HistoryFetcher("ThsFetcher", 7, [], [])])
        monkeypatch.setattr(stocks_module, "get_manager", lambda: manager)
        upstream = Response()
        upstream.status_code = 200
        upstream._content = payload
        monkeypatch.setattr(
            "stock_data.data_provider.fetchers.fuyao_fetcher.requests.get",
            lambda *a, **kw: upstream,
        )
        response = client.get(f"{BASE}/920002/financials/history")
        assert response.status_code == status
        if status == 200:
            assert response.json()["source"] == ""
            assert response.json()["records"] == []


@pytest.mark.live_network
def test_fuyao_bse_financial_history_live(client, fm, monkeypatch):
    from dotenv import dotenv_values

    token = dotenv_values(".env").get("FUYAO_TOKEN")
    if not token:
        pytest.skip("Local .env has no FUYAO_TOKEN")
    monkeypatch.setenv("FUYAO_TOKEN", token)
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    manager = DataFetcherManager([FuyaoFetcher()])
    monkeypatch.setattr(stocks_module, "get_manager", lambda: manager)

    response = client.get(f"{BASE}/920002/financials/history")
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "FuyaoFetcher"
    assert data["basis"] == "single_quarter"
    assert data["total"] == 12
    records = data["records"]
    assert [row["report_date"] for row in records] == sorted(
        {row["report_date"] for row in records}
    )
    assert any(row["total_revenue_yi"] is not None for row in records)
    by_period = {row["report_date"]: row for row in records}
    # This filing was current during acceptance. A later comparative filing can
    # replace its row, in which case the original disclosure date is unknown.
    if records[-1]["report_date"] == "2026-09-30":
        for period, pub, revenue, profit in (
            ("2026-06-30", "2026-08-03", 103_810_669.24, 20_121_431.69),
            ("2026-09-30", "2026-10-28", 100_727_536.49, 20_304_349.04),
        ):
            record = by_period[period]
            assert record["pub_date"] == pub
            assert record["total_revenue_yi"] == pytest.approx(revenue / 1e8)
            assert record["net_profit_attr_yi"] == pytest.approx(profit / 1e8)
            assert record["eps"] is None


class TestSnapshotRoute:
    def test_happy_path(self, client, fm):
        r = client.get(f"{BASE}/600519/financials")
        assert r.status_code == 200
        j = r.json()
        assert j["code"] == "600519"
        assert j["name"] == "贵州茅台"
        assert j["source"] == "ZzshareFetcher"
        assert j["eps"] == pytest.approx(13.8186)
        assert j["pe_ttm"] == pytest.approx(19.3209)
        assert j["gross_margin_pct"] == pytest.approx(89.48)
        assert fm.calls == [("snapshot", "600519")]

    def test_coherent_empty_is_200_nulls_source_empty(self, client, fm):
        fm.snapshot_result = (None, "")
        r = client.get(f"{BASE}/920002/financials")
        assert r.status_code == 200
        j = r.json()
        assert j["source"] == ""
        assert j["eps"] is None
        assert j["pe_ttm"] is None

    def test_manager_failure_503(self, client, fm):
        fm.raise_error = True
        r = client.get(f"{BASE}/600519/financials")
        assert r.status_code == 503

    def test_hk_code_400_even_when_listed(self, client, fm):
        # the existence check would PASS (name stubbed); market gate must not
        r = client.get(f"{BASE}/HK00700/financials")
        assert r.status_code == 400
        assert fm.calls == []

    def test_unknown_code_400_not_found_message(self, client, fm):
        r = client.get(f"{BASE}/999999/financials")
        assert r.status_code == 400
        d = r.json()["detail"]
        assert d["error"] == "invalid_request"
        assert "Stock code 999999 was not found in the stock list." in d["message"]

    def test_index_code_400_generic_fallback(self, client, fm):
        # 000300 is index-only, absent from stock list → helper reaches its
        # new-kind fallback (previously KeyError → 500)
        r = client.get(f"{BASE}/000300/financials")
        assert r.status_code == 400
        d = r.json()["detail"]
        assert "Index 000300 is not supported via this endpoint." in d["message"]
        assert "does not serve index codes" in d["message"]

    def test_response_cached_per_code(self, client, fm):
        client.get(f"{BASE}/600519/financials")
        client.get(f"{BASE}/600519/financials")
        assert fm.calls == [("snapshot", "600519")]


class TestHistoryRoute:
    def test_happy_window_passthrough(self, client, fm):
        r = client.get(
            f"{BASE}/600519/financials/history?start_date=2026-01-01&end_date=2026-10-08"
        )
        assert r.status_code == 200
        j = r.json()
        assert j["basis"] == "single_quarter"
        assert j["total"] == 2
        assert [x["report_date"] for x in j["records"]] == ["2026-03-31", "2026-06-30"]
        assert fm.calls == [("history", "600519", "2026-01-01", "2026-10-08")]

    def test_default_window_no_params(self, client, fm):
        r = client.get(f"{BASE}/600519/financials/history")
        assert r.status_code == 200
        assert fm.calls[-1] == ("history", "600519", None, None)

    def test_yyyymmdd_normalized_before_forward(self, client, fm):
        r = client.get(f"{BASE}/600519/financials/history?start_date=20260101")
        assert r.status_code == 200
        assert fm.calls[-1] == ("history", "600519", "2026-01-01", None)

    def test_bad_date_format_400(self, client, fm):
        for bad in ("2026-13-45", "202601", "not-a-date", "2026/01/01"):
            r = client.get(f"{BASE}/600519/financials/history?start_date={bad}")
            assert r.status_code == 400, bad
        assert fm.calls == []  # validation must happen BEFORE the manager


class TestCompositionRoute:
    def test_happy_passthrough(self, client, fm):
        r = client.get(f"{BASE}/600519/business-composition?category=product")
        assert r.status_code == 200
        j = r.json()
        assert j["report_date"] == "2026-06-30"
        assert j["total"] == 1
        assert j["records"][0]["item"] == "茅台酒"
        assert j["records"][0]["revenue_share_pct"] == pytest.approx(85.69)
        assert "available_report_dates" not in j  # internal field must not leak
        assert fm.calls == [("composition", "600519", "product", None)]

    def test_unavailable_report_date_400_with_hint(self, client, fm):
        comp = dict(COMP_OK)
        comp.update(report_date="2019-12-31", records=[], requested_report_date_available=False)
        comp["available_report_dates"] = ["2017-03-31", "2026-06-30"]
        fm.comp_result = (comp, "EastMoneyFetcher")
        r = client.get(f"{BASE}/600519/business-composition?report_date=2019-12-31")
        assert r.status_code == 400
        d = r.json()["detail"]
        assert d["error"] == "invalid_request"
        assert "2017-03-31" in d["message"] and "2026-06-30" in d["message"]

    def test_bad_category_400(self, client, fm):
        r = client.get(f"{BASE}/600519/business-composition?category=galaxy")
        assert r.status_code == 400
        assert fm.calls == []

    def test_industry_legitimate_empty_200(self, client, fm):
        comp = dict(COMP_OK, records=[])
        fm.comp_result = (comp, "EastMoneyFetcher")
        r = client.get(f"{BASE}/600519/business-composition?category=industry")
        assert r.status_code == 200
        assert r.json()["records"] == []

    def test_upstream_failure_503(self, client, fm):
        fm.raise_error = True
        r = client.get(f"{BASE}/600519/business-composition")
        assert r.status_code == 503


class TestReviewP1Fixes:
    """Review 2026-10-08 follow-ups: P1-1 non-padded dates, code echo."""

    def test_non_padded_dates_normalized_before_forward(self, client, fm):
        # strptime accepts 2026-6-1; the fetchers compare against zero-padded
        # statDate/avail lists — the route MUST re-emit the padded form
        # (otherwise the window filter silently no-ops, review P1-1).
        r = client.get(f"{BASE}/600519/financials/history?start_date=2026-6-1&end_date=2026-12-31")
        assert r.status_code == 200
        assert fm.calls[-1] == ("history", "600519", "2026-06-01", "2026-12-31")

    def test_composition_non_padded_report_date_ok(self, client, fm):
        comp = dict(COMP_OK, requested_report_date_available=True)
        fm.comp_result = (comp, "EastMoneyFetcher")
        r = client.get(f"{BASE}/600519/business-composition?report_date=2026-6-30")
        assert r.status_code == 200
        assert fm.calls[-1] == ("composition", "600519", None, "2026-06-30")

    def test_prefixed_code_echo_normalized_and_cache_shared(self, client, fm):
        # spec §4.3: the code field in responses is bare 6-digit; cache keys
        # normalize too, so SH600519/600519 must not cross-echo or split slots
        r1 = client.get(f"{BASE}/SH600519/financials")
        assert r1.status_code == 200
        assert r1.json()["code"] == "600519"
        r2 = client.get(f"{BASE}/600519/financials")
        assert r2.json()["code"] == "600519"
        assert fm.calls == [("snapshot", "SH600519")]  # second hit came from cache

    def test_history_code_echo_normalized(self, client, fm):
        r = client.get(f"{BASE}/sz000001/financials/history")
        assert r.status_code == 200
        assert r.json()["code"] == "000001"

    def test_composition_code_echo_normalized(self, client, fm):
        r = client.get(f"{BASE}/SH600519/business-composition")
        assert r.status_code == 200
        assert r.json()["code"] == "600519"
