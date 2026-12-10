"""Exercise fuyao through the public THS board namespace."""

from datetime import date, datetime, time, timedelta
from unittest.mock import Mock

import pytest

from stock_data.api.routes import boards
from stock_data.data_provider import FuyaoFetcher, ThsFetcher
from stock_data.data_provider.base import DataFetchError
from stock_data.data_provider.manager import DataFetcherManager, create_default_manager
from stock_data.data_provider.persistence import board, trade_calendar
from stock_data.data_provider.utils.market_time import SHANGHAI_TZ

CODE = "886042"
TODAY = date(2026, 12, 10)


def ms(day):
    return int(datetime.combine(day, time.min, SHANGHAI_TZ).timestamp() * 1000)


def bar(day):
    return {
        "date_ms": ms(day),
        "open_price": 10,
        "high_price": 12,
        "low_price": 9,
        "close_price": 11,
        "volume": 2345678,
        "turnover": 123456789,
    }


def response(items, **extra):
    return Mock(status_code=200, json=lambda: {"code": 0, "data": {"item": items, **extra}})


def snapshot():
    return {
        "thscode": "886042.TI",
        "last_price": 11,
        "open_price": 10,
        "high_price": 12,
        "low_price": 9,
        "prev_price": 10.5,
        "price_change": 0.5,
        "price_change_ratio_pct": 4.76,
        "volume": 2345678,
        "turnover": 123456789,
    }


@pytest.fixture
def providers(tmp_db, monkeypatch):
    monkeypatch.setenv("FUYAO_TOKEN", "test-token")
    board.upsert_ths_board_id_map([{"cid": "307940", "platecode": CODE, "name": "存储芯片"}])
    board.update_cached_boards(
        "concept", "ths", [{"board_code": CODE, "ths_cid": "307940", "name": "存储芯片"}]
    )
    ths = ThsFetcher()
    history = Mock(return_value=[{"date": "legacy"}])
    quote = Mock(return_value={"price": 16, "rank": "1/100"})
    monkeypatch.setattr(ths, "get_board_history", history)
    monkeypatch.setattr(ths, "get_board_realtime", quote)
    http = Mock(side_effect=AssertionError("Unexpected fuyao request"))
    monkeypatch.setattr("requests.get", http)
    monkeypatch.setattr(
        "stock_data.data_provider.fetchers.fuyao_fetcher.shanghai_today",
        lambda: TODAY.isoformat(),
    )
    manager = DataFetcherManager([FuyaoFetcher(), ths])
    monkeypatch.setattr(boards, "get_manager", lambda: manager)
    return manager, history, quote, http


def test_history_public_window_and_units(client, providers):
    _, legacy, _, http = providers
    end = TODAY - timedelta(days=1)
    start = end - timedelta(days=30)
    http.side_effect = [response([bar(end), bar(start)], thscode="886042.TI", interval="1d")]
    res = client.get(
        f"/api/v1/boards/{CODE}/history",
        params={"source": "ths", "start_date": end.isoformat(), "end_date": end.isoformat()},
    )
    assert res.status_code == 200
    data = res.json()
    assert (data["source"], data["board_name"]) == ("FuyaoFetcher", "存储芯片")
    assert [r["date"] for r in data["data"]] == [start.isoformat(), end.isoformat()]
    last = data["data"][-1]
    assert [last[k] for k in ("open", "high", "low", "close", "volume", "amount", "frequency")] == [
        10,
        12,
        9,
        11,
        2345678,
        123456789,
        "d",
    ]
    assert http.call_args.args[0].endswith("/prices/historical")
    assert http.call_args.kwargs["params"] == {
        "thscode": "886042.TI",
        "interval": "1d",
        "start": ms(start),
        "end": ms(end + timedelta(days=1)) - 1,
    }
    assert http.call_args.kwargs["headers"] == {"X-api-key": "test-token"}
    legacy.assert_not_called()


def test_enriched_quote_precedes_fuyao_and_fallback_has_public_units(client, providers):
    _, _, legacy, http = providers
    path = f"/api/v1/boards/{CODE}/quote"
    assert client.get(path).json()["rank"] == "1/100"
    http.assert_not_called()
    legacy.side_effect = DataFetchError("THS offline")
    http.side_effect = [response([snapshot()], timestamp=ms(TODAY))]
    res = client.get(path)
    assert res.status_code == 200
    assert res.json() == {
        "code": CODE,
        "board_name": "存储芯片",
        "source": "FuyaoFetcher",
        "price": 11,
        "open": 10,
        "high": 12,
        "low": 9,
        "prev_close": 10.5,
        "change_amount": 0.5,
        "change_pct": 4.76,
        "volume": 2,
        "amount": 123456789,
        "net_inflow": None,
        "up_count": None,
        "down_count": None,
        "rank": None,
    }
    assert http.call_args.args[0].endswith("/prices/snapshot")
    assert http.call_args.kwargs["params"] == {"thscodes": "886042.TI"}


@pytest.mark.parametrize(
    "bad",
    [
        Mock(status_code=503),
        Mock(status_code=200, json=lambda: {"code": 2001}),
        response([]),
        response([{}]),
        response([bar(TODAY)], thscode="881101.TI"),
        response([bar(TODAY), dict(bar(TODAY), volume=None)]),
    ],
)
def test_history_failure_retries_original_ths_request(providers, bad):
    manager, legacy, _, http = providers
    http.side_effect = [bad]
    kwargs = {"days": 3, "end_date": TODAY.isoformat(), "start_date": None, "board_type": "concept"}
    assert manager.get_board_history(CODE, "ths", **kwargs) == (legacy.return_value, "ThsFetcher")
    http.assert_called_once()
    legacy.assert_called_once_with(CODE, source="ths", frequency="d", **kwargs)


@pytest.mark.parametrize(
    "code,frequency,end,days",
    [
        ("307940", "d", TODAY, 2),
        ("885999", "d", TODAY, 2),
        (CODE, "d", date(2021, 12, 12), 3),
        (CODE, "d", TODAY + timedelta(days=1), 30),
        *[(CODE, f, TODAY, 2) for f in ("1m", "5m", "15m", "30m", "60m", "w", "m")],
    ],
)
def test_bypass_fuyao(providers, code, frequency, end, days):
    manager, legacy, _, http = providers
    assert manager.get_board_history(
        code, "ths", frequency, end_date=end.isoformat(), days=days
    ) == (legacy.return_value, "ThsFetcher")
    http.assert_not_called()


@pytest.mark.parametrize("config", ["missing", "disabled"])
def test_unconfigured_fuyao(config, providers, monkeypatch):
    _, _, _, http = providers
    if config == "missing":
        monkeypatch.delenv("FUYAO_TOKEN")
    else:
        monkeypatch.setenv("FUYAO_ENABLED", "false")
    monkeypatch.setenv("THS_ENABLED", "true")
    manager = create_default_manager()
    legacy = Mock(return_value=[bar(TODAY)])
    monkeypatch.setattr(manager.get_fetcher("ths"), "get_board_history", legacy)
    assert manager.get_board_history(CODE, "ths")[1] == "ThsFetcher"
    http.assert_not_called()


def test_oldest_inclusive_date_and_widened_start(providers):
    manager, legacy, _, http = providers
    oldest = TODAY.replace(year=TODAY.year - 5)
    http.side_effect = [response([bar(oldest)])]
    assert (
        manager.get_board_history(
            CODE, "ths", start_date=oldest.isoformat(), end_date=TODAY.isoformat(), days=1
        )[1]
        == "FuyaoFetcher"
    )
    assert http.call_args.kwargs["params"]["start"] == ms(oldest)
    legacy.assert_not_called()


def test_missing_known_session_retries_whole_window(providers):
    manager, legacy, _, http = providers
    prev = TODAY - timedelta(days=1)
    trade_calendar.update_cached_calendar([prev.isoformat(), TODAY.isoformat()])
    http.side_effect = [response([bar(prev)])]
    assert manager.get_board_history(CODE, "ths", end_date=TODAY.isoformat(), days=1) == (
        legacy.return_value,
        "ThsFetcher",
    )
    http.assert_called_once()


@pytest.mark.parametrize(
    "item,stamp",
    [
        (snapshot(), ms(TODAY - timedelta(days=7))),
        (dict(snapshot(), thscode="881101.TI"), ms(TODAY)),
        (dict(snapshot(), last_price=None), ms(TODAY)),
    ],
)
def test_unusable_snapshot_preserves_legacy_error(providers, item, stamp):
    manager, _, legacy, http = providers
    legacy.side_effect = DataFetchError("THS offline")
    http.side_effect = [response([item], timestamp=stamp)]
    with pytest.raises(DataFetchError, match="THS offline"):
        manager.get_board_realtime(CODE, "ths")
    http.assert_called_once()


def test_attached_quote_source_and_membership_units(client, providers, monkeypatch):
    _, _, legacy, http = providers
    member = {"stock_code": "600519", "stock_name": "贵州茅台", "price": 23}
    monkeypatch.setattr(
        board, "get_board_stocks", lambda *a, **kw: ([member], "ThsFetcher", "ths", None, False, 1)
    )
    legacy.side_effect = DataFetchError("THS quote down")
    http.side_effect = [response([snapshot()], timestamp=ms(TODAY))]
    res = client.get(
        f"/api/v1/boards/{CODE}/stocks", params={"source": "ths", "include_quote": "true"}
    )
    assert res.status_code == 200
    data = res.json()
    assert (
        data["query_source"],
        data["effective_source"],
        data["quote_source"],
        data["quote_error"],
    ) == ("ths", "ths", "FuyaoFetcher", None)
    assert (data["board"]["volume"], data["board"]["amount"], data["board"]["up_count"]) == (
        2,
        1.23456789,
        None,
    )
    assert (data["stocks"][0]["code"], data["stocks"][0]["price"]) == ("600519", 23)


def test_industry_mapping_without_stock_board_metadata(providers):
    manager, _, _, http = providers
    board.upsert_ths_board_id_map(
        [{"cid": "881101", "platecode": "881101", "name": "种植业与林业"}]
    )
    http.side_effect = [response([bar(TODAY)], thscode="881101.TI")]
    rows, origin = manager.get_board_history("881101", "ths", end_date=TODAY.isoformat(), days=1)
    assert (origin, rows[0]["date"]) == ("FuyaoFetcher", TODAY.isoformat())
    assert http.call_args.kwargs["params"]["thscode"] == "881101.TI"


def test_empty_ths_quote_can_use_snapshot_without_mixing_rows(providers):
    manager, _, legacy, http = providers
    legacy.return_value = {
        "cid": "307940",
        "board_code": CODE,
        "board_name": "存储芯片",
        "price": None,
        "rank": None,
    }
    http.side_effect = [response([snapshot()], timestamp=ms(TODAY))]
    quote, source = manager.get_board_realtime(CODE, "ths")
    assert (quote["price"], source) == (11, "FuyaoFetcher")
    assert quote.get("rank") is None


def test_last_covered_session_on_weekend(providers, monkeypatch):
    manager, _, legacy, http = providers
    friday = date(2026, 12, 11)
    trade_calendar.update_cached_calendar([friday.isoformat()])
    monkeypatch.setattr(
        "stock_data.data_provider.fetchers.fuyao_fetcher.shanghai_today", lambda: "2026-12-13"
    )
    legacy.side_effect = DataFetchError("THS offline")
    http.side_effect = [response([snapshot()], timestamp=ms(friday))]
    assert manager.get_board_realtime(CODE, "ths")[1] == "FuyaoFetcher"


@pytest.mark.parametrize(
    "params",
    [
        {"start_date": "2026-12-02", "end_date": "2026-12-01"},
        {"start_date": "2020-01-01", "end_date": "2026-12-01"},
        {"start_date": "bad-date"},
    ],
)
def test_public_invalid_dates_do_not_query_fuyao(client, providers, params, monkeypatch):
    manager, _, _, http = providers
    # Exercise the production legacy validation on fallback.
    ths = manager.get_fetcher("ths")
    monkeypatch.setattr(ths, "get_board_history", ThsFetcher.get_board_history.__get__(ths))
    res = client.get(f"/api/v1/boards/{CODE}/history", params={"source": "ths", **params})
    assert res.status_code == 400
    http.assert_not_called()


def test_quote_uses_current_board_name_when_id_map_confirms_code(providers):
    manager, _, legacy, http = providers
    board.update_cached_boards("concept", "ths", [{"board_code": CODE, "name": "现用板块名"}])
    legacy.side_effect = DataFetchError("THS unavailable")
    http.side_effect = [response([snapshot()], timestamp=ms(TODAY))]
    quote, origin = manager.get_board_realtime(CODE, "ths")
    assert (origin, quote["board_name"]) == ("FuyaoFetcher", "现用板块名")
