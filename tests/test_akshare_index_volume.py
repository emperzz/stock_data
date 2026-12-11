"""The active Akshare index K-line path returns volume in shares."""

from unittest.mock import patch

import pandas as pd
import pytest

from stock_data.data_provider.fetchers.akshare import AkshareFetcher


@pytest.mark.parametrize(
    ("frequency", "upstream", "date_column", "dates", "upstream_kwargs"),
    [
        (
            "d",
            "index_zh_a_hist",
            "日期",
            ["2026-06-29", "2026-06-30"],
            {"start_date": "20260629", "end_date": "20260630", "period": "daily"},
        ),
        (
            "5",
            "index_zh_a_hist_min_em",
            "时间",
            ["2026-06-29 09:35", "2026-06-30 09:35"],
            {
                "start_date": "2026-06-29 09:30:00",
                "end_date": "2026-06-30 15:00:00",
                "period": "5",
            },
        ),
    ],
)
def test_index_kline_converts_lots_to_shares(
    frequency, upstream, date_column, dates, upstream_kwargs
):
    bars = pd.DataFrame(
        {
            date_column: dates,
            "开盘": [10, 11],
            "最高": [11, 12],
            "最低": [9, 10],
            "收盘": [10, 11],
            "成交量": [1234, None],
        }
    )
    with patch(f"akshare.{upstream}", return_value=bars) as history:
        result = AkshareFetcher().get_kline_data(
            "000300", "2026-06-29", "2026-06-30", frequency, asset="index"
        )

    history.assert_called_once_with(symbol="000300", **upstream_kwargs)
    assert result["date"].tolist() == pd.to_datetime(dates).tolist()
    assert result["volume"].tolist() == [123_400, 0]
