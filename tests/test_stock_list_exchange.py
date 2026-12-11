"""Tests for stock-list code and exchange normalization."""

from stock_data.data_provider.persistence.stock_list import (
    _normalize_exchange,
    get_cached_stocks,
    update_cached_stocks,
)


def test_init_schema_migrates_legacy_a_share_codes(tmp_db, monkeypatch):
    from stock_data.data_provider.persistence import db, stock_list

    conn = db.get_connection()
    updated_at = "2026-12-04 14:52:45"
    with conn:
        conn.executemany(
            "INSERT INTO stock_list (market, code, name, exchange, updated_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("csi", "000001.SZ", "平安银行", "SZ", updated_at),
                ("csi", "600519.sh", "旧记录", "SH", updated_at),
                ("csi", "600519", "贵州茅台", "SH", updated_at),
                ("csi", "920001.BJ", "北交所股票", "BJ", updated_at),
                ("us", "BRK.B", "Berkshire Hathaway", None, updated_at),
                ("hk", "HK00700", "腾讯控股", "HK", updated_at),
            ],
        )

    monkeypatch.setattr(stock_list, "_schema_initialized_paths", set())
    stock_list.init_schema()

    rows = conn.execute(
        "SELECT code, name, exchange, updated_at FROM stock_list WHERE market = 'csi' ORDER BY code"
    )
    assert [tuple(row) for row in rows] == [
        ("000001", "平安银行", "SZ", updated_at),
        ("600519", "贵州茅台", "SH", updated_at),
        ("920001", "北交所股票", "BJ", updated_at),
    ]
    assert stock_list.get_stock_name("000001") == "平安银行"
    assert get_cached_stocks("us")[0]["code"] == "BRK.B"
    assert get_cached_stocks("hk")[0]["code"] == "HK00700"


class TestNormalizeExchange:
    def test_none_returns_none(self):
        assert _normalize_exchange(None) is None

    def test_empty_string_returns_none(self):
        assert _normalize_exchange("") is None

    def test_sh_lowercase(self):
        assert _normalize_exchange("sh") == "SH"

    def test_sh_uppercase(self):
        assert _normalize_exchange("SH") == "SH"

    def test_shse_full_name(self):
        assert _normalize_exchange("SHSE") == "SH"

    def test_sse_alias(self):
        assert _normalize_exchange("SSE") == "SH"

    def test_sz_lowercase(self):
        assert _normalize_exchange("sz") == "SZ"

    def test_szse_full_name(self):
        assert _normalize_exchange("SZSE") == "SZ"

    def test_bj_lowercase(self):
        assert _normalize_exchange("bj") == "BJ"

    def test_bse_alias(self):
        assert _normalize_exchange("BSE") == "BJ"

    def test_unknown_uppercased(self):
        assert _normalize_exchange("tw") == "TW"

    def test_whitespace_stripped(self):
        assert _normalize_exchange("  sh  ") == "SH"


class TestExchangeRoundTrip:
    """Round-trip: update_cached_stocks writes _normalize_exchange'd value,
    get_cached_stocks reads it back."""

    def test_round_trip_zhitu_jys_sh(self, tmp_path, monkeypatch):
        from stock_data.data_provider.persistence import db, stock_list

        monkeypatch.setattr(db, "get_db_path", lambda: tmp_path / "test.db")
        stock_list.init_schema()

        update_cached_stocks(
            "csi",
            [
                {"code": "688411", "name": "N海博", "exchange": "sh"},
            ],
        )
        rows = get_cached_stocks("csi")
        assert len(rows) == 1
        assert rows[0]["exchange"] == "SH"

    def test_round_trip_myquant_shse(self, tmp_path, monkeypatch):
        from stock_data.data_provider.persistence import db, stock_list

        monkeypatch.setattr(db, "get_db_path", lambda: tmp_path / "test.db")
        stock_list.init_schema()

        update_cached_stocks(
            "csi",
            [
                {"code": "600519", "name": "贵州茅台", "exchange": "SHSE"},
            ],
        )
        rows = get_cached_stocks("csi")
        assert len(rows) == 1
        assert rows[0]["exchange"] == "SH"

    def test_round_trip_missing_exchange_is_none(self, tmp_path, monkeypatch):
        from stock_data.data_provider.persistence import db, stock_list

        monkeypatch.setattr(db, "get_db_path", lambda: tmp_path / "test.db")
        stock_list.init_schema()

        update_cached_stocks(
            "csi",
            [
                {"code": "000001", "name": "平安银行"},
            ],
        )
        rows = get_cached_stocks("csi")
        assert len(rows) == 1
        assert rows[0]["exchange"] is None

    def test_round_trip_explicit_none_is_none(self, tmp_path, monkeypatch):
        from stock_data.data_provider.persistence import db, stock_list

        monkeypatch.setattr(db, "get_db_path", lambda: tmp_path / "test.db")
        stock_list.init_schema()

        update_cached_stocks(
            "csi",
            [
                {"code": "000002", "name": "万 科Ａ", "exchange": None},
            ],
        )
        rows = get_cached_stocks("csi")
        assert rows[0]["exchange"] is None

    def test_round_trip_dict_has_exchange_key(self, tmp_path, monkeypatch):
        """Even when normalized to None, the read dict must include the key
        (so /stocks response can expose it as null)."""
        from stock_data.data_provider.persistence import db, stock_list

        monkeypatch.setattr(db, "get_db_path", lambda: tmp_path / "test.db")
        stock_list.init_schema()

        update_cached_stocks(
            "csi",
            [
                {"code": "000001", "name": "平安银行"},
            ],
        )
        rows = get_cached_stocks("csi")
        assert "exchange" in rows[0]
