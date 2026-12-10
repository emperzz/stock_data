"""Verify the read-only Fuyao board paths with real routing and isolated SQLite."""

from unittest.mock import Mock

import pytest

from stock_data.api.routes import boards
from stock_data.data_provider import FuyaoFetcher
from stock_data.data_provider.manager import DataFetcherManager, create_default_manager
from stock_data.data_provider.persistence import board, db

BASE = "/api/v1/boards/fuyao"
CONCEPT = {"thscode": "886042.TI", "name": "存储芯片"}
INDUSTRY = {"thscode": "884280.TI", "name": "宠物食品"}


def response(rows, code=0):
    return Mock(status_code=200, json=lambda: {"code": code, "data": {"item": rows}})


@pytest.fixture
def upstream(tmp_db, monkeypatch):
    monkeypatch.setenv("FUYAO_ENABLED", "true")
    monkeypatch.setenv("FUYAO_TOKEN", "test-token")
    board.upsert_ths_board_id_map([{"cid": "307940", "platecode": "886042"}])
    for source in ("ths", "zzshare", "eastmoney", "zhitu"):
        board.update_cached_boards(
            "concept", source, [{"board_code": "886042", "ths_cid": "307940", "name": "存储芯片"}]
        )
        board.update_cached_board_stocks(
            "886042", source, [{"stock_code": "600519", "stock_name": "贵州茅台"}]
        )
    manager = DataFetcherManager([FuyaoFetcher()])
    monkeypatch.setattr(boards, "get_manager", lambda: manager)
    http = Mock(side_effect=AssertionError("unexpected HTTP request"))
    monkeypatch.setattr("requests.get", http)
    return http


def persisted_board_state():
    return {
        table: [tuple(row) for row in db.get_connection().execute(f"SELECT * FROM {table}")]
        for table in ("stock_board", "stock_board_membership", "ths_board_id_map")
    }


def test_catalog_reports_overlap_without_replacing_any_snapshot(client, upstream):
    before = persisted_board_state()
    upstream.side_effect = [
        response([CONCEPT, CONCEPT, {"thscode": "886199.TI", "name": "新概念"}])
    ]

    res = client.get(f"{BASE}/catalog", params={"tag": "cn_concept"})

    assert res.status_code == 200
    assert res.json() == {
        "source": "fuyao",
        "boards": [
            {"code": "886042", "name": "存储芯片", "tag": "cn_concept", "ths_cid": "307940"},
            {"code": "886199", "name": "新概念", "tag": "cn_concept", "ths_cid": None},
        ],
    }
    assert upstream.call_args.kwargs["params"] == {"tag": "cn_concept"}
    assert persisted_board_state() == before


def test_constituents_use_platecode_and_leave_authoritative_members_intact(client, upstream):
    before = persisted_board_state()
    stock = {"thscode": "000021.SZ", "ticker": "000021", "name": "深科技"}
    upstream.side_effect = [response([CONCEPT]), response([stock, stock])]

    res = client.get(f"{BASE}/886042/stocks", params={"board_type": "concept"})

    assert res.status_code == 200
    assert res.json() == {
        "source": "fuyao",
        "board_code": "886042",
        "board_type": "concept",
        "status": "returned",
        "stocks": [{"code": "000021", "name": "深科技", "exchange": "SZ"}],
    }
    assert upstream.call_args.args[0].endswith("/constituents/ths-stock-list")
    assert upstream.call_args.kwargs["params"] == {"thscode": "886042.TI"}
    assert persisted_board_state() == before


@pytest.mark.parametrize(
    "board_type, code, catalog",
    [
        ("industry", "884280", [INDUSTRY]),
        ("industry", "886042", [CONCEPT]),
        ("concept", "307940", [CONCEPT]),
        ("concept", "886042", [{**CONCEPT, "name": "名称已变化"}]),
        ("concept", "886042", []),
    ],
)
def test_constituents_require_same_taxonomy_and_confirmed_identity(
    client, upstream, board_type, code, catalog
):
    before = persisted_board_state()
    upstream.side_effect = [response(catalog)]

    res = client.get(f"{BASE}/{code}/stocks", params={"board_type": board_type})

    assert res.status_code == 200
    assert res.json()["status"] == "unmapped"
    assert res.json()["stocks"] == []
    assert upstream.call_count == 1
    assert persisted_board_state() == before


def test_empty_constituents_are_distinct_from_unmapped(client, upstream):
    before = persisted_board_state()
    upstream.side_effect = [response([CONCEPT]), response([])]
    res = client.get(f"{BASE}/886042/stocks", params={"board_type": "concept"})
    assert res.status_code == 200
    assert res.json()["status"] == "empty"
    assert persisted_board_state() == before


def test_matching_name_in_another_taxonomy_cannot_admit_constituents(client, upstream):
    board.update_cached_boards("concept", "ths", [{"board_code": "886043", "name": "另一概念"}])
    before = persisted_board_state()
    upstream.side_effect = [response([CONCEPT])]

    res = client.get(f"{BASE}/886042/stocks", params={"board_type": "concept"})

    assert res.status_code == 200
    assert res.json()["status"] == "unmapped"
    assert upstream.call_count == 1
    assert persisted_board_state() == before


@pytest.mark.parametrize("other_platecode", [None, "886197"])
def test_catalog_uses_ths_snapshot_cid_unless_the_id_map_disagrees(
    client, upstream, other_platecode
):
    row = {"board_code": "886199", "ths_cid": "309999", "name": "新概念"}
    board.update_cached_boards("concept", "ths", [row])
    if other_platecode:
        board.upsert_ths_board_id_map([{"cid": "309999", "platecode": other_platecode}])
    before = persisted_board_state()
    upstream.side_effect = [response([{"thscode": "886199.TI", "name": "新概念"}])]

    res = client.get(f"{BASE}/catalog")

    assert res.status_code == 200
    assert res.json()["boards"][0]["ths_cid"] == (None if other_platecode else "309999")
    assert persisted_board_state() == before


def test_reverse_accepts_matching_ths_industry_by_its_public_code(client, upstream):
    board.update_cached_boards(
        "industry", "ths", [{"board_code": "881273", "ths_cid": "881273", "name": "白酒"}]
    )
    upstream.side_effect = [
        response(
            [
                {
                    "thscode": "600519.SH",
                    "index_list": [{"thscode": "881273.TI", "name": "白酒", "type": "industry"}],
                }
            ]
        )
    ]

    res = client.get(
        f"{BASE}/stock-memberships", params={"stock_codes": "600519", "tag": "industry"}
    )

    assert res.status_code == 200
    assert res.json()["groups"] == [
        {
            "stock_code": "600519",
            "status": "returned",
            "omitted_count": 0,
            "boards": [{"code": "881273", "name": "白酒", "tag": "industry", "ths_cid": "881273"}],
        }
    ]


def test_reverse_retains_empty_and_filtered_groups_with_distinct_status(client, upstream):
    before = persisted_board_state()
    upstream.side_effect = [
        response(
            [
                {"thscode": "000000.SZ", "index_list": []},
                {
                    "thscode": "600519.SH",
                    "index_list": [
                        {**CONCEPT, "type": "cn_concept"},
                        {**INDUSTRY, "type": "industry"},
                    ],
                },
                {"thscode": "920002.BJ", "index_list": [{**INDUSTRY, "type": "industry"}]},
            ]
        )
    ]

    res = client.get(
        f"{BASE}/stock-memberships",
        params={
            "stock_codes": "SH600519,600519.SS,BJ920002, 000000.sz",
        },
    )

    assert res.status_code == 200
    assert res.json() == {
        "source": "fuyao",
        "groups": [
            {
                "stock_code": "600519",
                "status": "partial",
                "omitted_count": 1,
                "boards": [
                    {
                        "code": "886042",
                        "name": "存储芯片",
                        "tag": "cn_concept",
                        "ths_cid": "307940",
                    },
                ],
            },
            {"stock_code": "920002", "status": "partial", "omitted_count": 1, "boards": []},
            {"stock_code": "000000", "status": "empty", "omitted_count": 0, "boards": []},
        ],
    }
    assert upstream.call_args.kwargs["params"] == {"thscode": "600519.SH,920002.BJ,000000.SZ"}
    assert persisted_board_state() == before


def test_reverse_sends_at_most_100_unique_symbols_per_request(client, upstream):
    symbols = [f"600{i:03d}" for i in range(101)]

    def reply(url, *, params, **kwargs):
        return response(
            [{"thscode": key, "index_list": []} for key in params["thscode"].split(",")]
        )

    upstream.side_effect = reply
    res = client.get(
        f"{BASE}/stock-memberships", params={"stock_codes": ",".join(symbols), "tag": "industry"}
    )
    assert res.status_code == 200
    assert [item["stock_code"] for item in res.json()["groups"]] == symbols
    first, second = [call.kwargs["params"] for call in upstream.call_args_list]
    assert first == {
        "thscode": ",".join(f"{code}.SH" for code in symbols[:100]),
        "type": "industry",
    }
    assert second == {"thscode": "600100.SH", "type": "industry"}


@pytest.mark.parametrize(
    "rows, business_code", [([], 0), ([], 2001), ([{"thscode": "600519.SH"}], 0)]
)
def test_reverse_missing_group_or_provider_error_cannot_become_empty_membership(
    client, upstream, rows, business_code
):
    before = persisted_board_state()
    upstream.side_effect = [response(rows, code=business_code)]
    res = client.get(f"{BASE}/stock-memberships", params={"stock_codes": "600519"})
    assert res.status_code == 503
    assert persisted_board_state() == before


@pytest.mark.parametrize("stock_codes", ["600519.SZ", "600519,,300033", "AAPL", "HK00700"])
def test_bad_reverse_symbols_are_rejected_before_http(client, upstream, stock_codes):
    res = client.get(f"{BASE}/stock-memberships", params={"stock_codes": stock_codes})
    assert res.status_code == 400
    upstream.assert_not_called()


@pytest.mark.parametrize("disabled", [False, True])
def test_unconfigured_provider_never_calls_network(client, upstream, monkeypatch, disabled):
    monkeypatch.setattr(
        "stock_data.data_provider.manager.get_builtin_fetcher_classes", lambda: [FuyaoFetcher]
    )
    if disabled:
        monkeypatch.setenv("FUYAO_ENABLED", "false")
    else:
        monkeypatch.delenv("FUYAO_TOKEN")
    manager = create_default_manager()
    monkeypatch.setattr(boards, "get_manager", lambda: manager)

    res = client.get(f"{BASE}/catalog")

    assert res.status_code == (400 if disabled else 503)
    assert ("FUYAO_ENABLED" if disabled else "FUYAO_TOKEN") in res.json()["detail"]["message"]
    upstream.assert_not_called()
