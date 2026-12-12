"""fuyao REST adapter for A-share prices, reference data, financials, boards and news.

Index catalog accepts one tag per call. Constituents use a public .TI code.
Reverse relationships use at most 100 exchange-suffixed stocks per request
and return a separate group for every requested stock, including empty groups.
Flash news combines six public columns, paging each with its last item's seq.
A-share announcements use the full exchange-suffixed code and opaque next_ctime.
The quarterly income endpoint includes annual statements. Amounts are fiscal
year-to-date, and historical rows can carry the date of a later filing that
supplied comparative figures. Only confirmed adjacent periods can be differenced.
The trade calendar uses explicit closed Shanghai date ranges, up to ten
calendar years per request. Ticker metadata uses offset pagination, with up
to 10,000 rows per page. The response timestamp can vary between pages.
The three limit pools require a Shanghai-midnight trading date. Their timestamps
describe data readiness and may differ between pages for the same trading date.
The full-market dragon-tiger board is unpaginated and covers the last year.
The same stock can have multiple records for different listing windows.
The board can include six-digit security tickers without a thscode.
A-share stocks support daily, weekly and monthly bars, with explicit adjustment
and a ten-year request window. Standard A-share indices support unadjusted daily
bars within the last five Shanghai calendar years. Stock snapshots paginate the
code table when no symbol is supplied. A page timestamp describes readiness, and
individual quotes can lack a price or other fields.
Exchange-traded ETF prices use /api/fund/market with one exchange-qualified
thscode. ETF history provides forward-adjusted daily prices within five
Shanghai calendar years. Its adjust field is null in the upstream envelope.
Adjustment factors include cash, combined stock dividends and capital transfers,
and rights issues. They can include dates before the distribution is effective.
"""

import math
import os
import re
from datetime import date, datetime, time, timedelta

import pandas as pd
import requests

from ..base import STANDARD_COLUMNS, BaseFetcher, DataCapability, DataFetchError
from ..core.types import RealtimeSource, UnifiedRealtimeQuote, safe_float, safe_int
from ..persistence import board, trade_calendar
from ..utils.etf_symbols import etf_catalog_entry, parse_etf_symbol
from ..utils.market_time import A_SHARE_AUCTION_OPEN, SHANGHAI_TZ, shanghai_today
from ..utils.normalize import code_to_exchange, normalize_stock_code
from ..utils.url_helpers import source_domain
from .index_symbols import CSI_INDEX_MAP

_STOCK_NEWS_URL = "https://fuyao.aicubes.cn/api/news/stock/timeline-list"
_FLASH_URL = "https://fuyao.aicubes.cn/api/news/flash/list"
_NOTICE_URL = "https://fuyao.aicubes.cn/api/news/notice/list"
_INDEX_URL = "https://fuyao.aicubes.cn/api/a-share-index"
_STOCK_PRICES_URL = "https://fuyao.aicubes.cn/api/a-share/prices"
_FUND_MARKET_URL = "https://fuyao.aicubes.cn/api/fund/market"
_SNAPSHOT_PAGE_SIZE = 1000
_KLINE_INTERVALS = {"d": "1d", "w": "1w", "m": "1mo"}
_KLINE_ADJUSTMENTS = {"": "none", "qfq": "forward", "hfq": "backward"}
_INCOME_URL = "https://fuyao.aicubes.cn/api/a-share/financials/income-statements"
_SPECIAL_DATA_URL = "https://fuyao.aicubes.cn/api/a-share/special-data"
_DRAGON_TIGER_PATH = "dragon-tiger-list"
_ADJUSTMENT_FACTORS_URL = (
    "https://fuyao.aicubes.cn/api/a-share/corporate-actions/adjustment-factors"
)
_NO_COVERAGE = object()
_LIMIT_POOL_PATHS = {"zt": "limit-up-pool", "dt": "limit-down-pool", "zbgc": "limit-break-pool"}
_LIMIT_POOL_PAGE_SIZE = 200
_CALENDAR_URL = "https://fuyao.aicubes.cn/api/a-share/calendar/trading-days"
_TICKER_LIST_URL = "https://fuyao.aicubes.cn/api/meta/tickers/list"
_TICKER_PAGE_SIZE = 10000
_ETF_TICKER_PAGE_SIZE = 1000
_A_SHARE_EXCHANGES = {"SH", "SZ", "BJ"}
# The historical series includes closures up to 20 days between sessions.
_MAX_CALENDAR_GAP = timedelta(days=21)
_FLASH_TAGS = (
    21103,
    21105,
    21107,
    33775,
    21111,
    34843,
)  # A shares, HK, US, futures, moves, notices
_BOARD_TAGS = {"cn_concept", "industry", "region", "tszs"}
_REVERSE_BATCH_SIZE = 100
_MAX_NEWS_PAGES = 100
_QUARTER_ENDS = {(3, 31): 1, (6, 30): 2, (9, 30): 3, (12, 31): 4}
_DISCLOSURE_MONTHS = {1: (4,), 2: (7, 8), 3: (10,), 4: (1, 2, 3, 4)}
_FINANCIAL_AMOUNTS = {
    "total_revenue_yi": "operating_income",
    "net_profit_yi": "net_profit",
    "net_profit_attr_yi": "parent_holder_net_profit",
    "operating_profit_yi": "operating_profit",
}
_A_SHARE_HISTORY_START = date(1990, 1, 1)


def _market_datetime(timestamp_ms: object) -> datetime:
    if type(timestamp_ms) is not int:
        raise DataFetchError("fuyao returned an invalid market timestamp")
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000, SHANGHAI_TZ)
    except (OverflowError, OSError, ValueError):
        raise DataFetchError("fuyao returned an invalid market timestamp") from None


def _local_date(timestamp_ms: object) -> date:
    return _market_datetime(timestamp_ms).date()


def _shanghai_midnight_ms(day: date) -> int:
    return int(datetime.combine(day, time.min, SHANGHAI_TZ).timestamp()) * 1000


def _dividend_amount(value: object) -> float:
    try:
        amount = safe_float(value) if type(value) in (int, float) else None
    except OverflowError:
        amount = None
    if amount is None or amount < 0:
        raise DataFetchError("fuyao returned an invalid adjustment factor amount")
    return amount


def _calendar_date(item: object, start: date, end: date) -> date:
    if not isinstance(item, dict):
        raise DataFetchError("fuyao returned an invalid calendar row")
    day = _local_date(item.get("date_ms"))
    if (
        item.get("date") != day.strftime("%Y%m%d")
        or not max(start, trade_calendar.FIRST_A_SHARE_TRADE_DATE) <= day <= end
        or day.weekday() >= 5
    ):
        raise DataFetchError("fuyao returned an inconsistent trading date")
    return day


def _ticker_date(value: object) -> date | None:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
    except ValueError:
        pass
    raise DataFetchError("fuyao returned an invalid ticker lifecycle date")


def _ticker_is_active(item: dict, today: date) -> bool:
    listed = _ticker_date(item.get("list_date"))
    end = _ticker_date(item.get("end_date"))
    last_trade = _ticker_date(item.get("last_trade_date"))
    return (listed is None or listed <= today) and all(
        day is None or day >= today for day in (last_trade, end)
    )


def _a_share_ticker(item: object, today: date) -> tuple[dict, bool]:
    if not isinstance(item, dict) or item.get("asset_type") != "a-share":
        raise DataFetchError("fuyao returned a non-A-share ticker in the A-share list")
    symbol, ticker, name = (item.get(key) for key in ("thscode", "ticker", "name"))
    if not isinstance(symbol, str) or not isinstance(ticker, str) or not isinstance(name, str):
        raise DataFetchError("fuyao returned invalid ticker metadata")
    raw_code, _, exchange = symbol.strip().upper().partition(".")
    code = normalize_stock_code(symbol)
    declared = item.get("exchange")
    if (
        code != raw_code
        or not re.fullmatch(r"[0-9]{6}", code)
        or ticker.strip() != code
        or code_to_exchange(code) != exchange
        or not isinstance(declared, str)
        or declared.strip().upper() != exchange
        or not name.strip()
    ):
        raise DataFetchError("fuyao returned an inconsistent A-share ticker identity")

    return {"code": code, "name": name.strip(), "exchange": exchange}, _ticker_is_active(
        item, today
    )


def _limit_time(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        return f"{value}:00"
    return None


def _limit_text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _limit_stock(code: str, item: dict) -> dict:
    return {
        "code": code,
        "name": _limit_text(item.get("name")) or "",
        "price": safe_float(item.get("last_price")),
        "change_pct": safe_float(item.get("price_change_ratio_pct")),
    }


def _limit_up_fields(item: dict) -> dict:
    return {
        "lb_count": safe_int(item.get("continue_day_cnt")),
        "zt_count": _limit_text(item.get("continue_day_text")),
        "seal_amount": safe_float(item.get("seal_money")),
    }


def _limit_pool_fields(pool_type: str, item: dict) -> dict:
    if pool_type == "zt":
        return {
            **_limit_up_fields(item),
            # Matches the first seal minute across re-seals in both 2026-12-09
            # and 2026-12-10 Akshare comparisons. fuyao lacks the last seal time.
            "first_seal_time": _limit_time(item.get("limit_up_time")),
            "seal_count": safe_int(item.get("open_times")),
        }
    if pool_type == "dt":
        return {
            "first_seal_time": _limit_time(item.get("first_limit_time")),
            "last_seal_time": _limit_time(item.get("last_limit_time")),
            "turnover_rate": safe_float(item.get("turnover_ratio_pct")),
        }
    return {
        "first_seal_time": _limit_time(item.get("first_seal_time")),
        "last_seal_time": _limit_time(item.get("last_seal_time")),
        "seal_count": safe_int(item.get("open_times")),
        "amount": safe_float(item.get("turnover")),
        "turnover_rate": safe_float(item.get("turnover_ratio_pct")),
    }


def _income_quarters(items: list, thscode: str, today: date) -> dict[int, dict]:
    cumulative = {}
    conflicts = set()
    for row in items:
        if (
            not isinstance(row, dict)
            or row.get("thscode") != thscode
            or row.get("ticker") != thscode.split(".")[0]
            or row.get("currency") != "CNY"
            or row.get("period") != "quarterly"
        ):
            raise DataFetchError("fuyao returned an invalid income statement")
        end = _local_date(row.get("period_end_ms"))
        quarter = _QUARTER_ENDS.get((end.month, end.day))
        if quarter is None or end > today:
            continue  # Some historical rows use non-quarter-end cutoff dates.
        if row.get("fiscal_year") != end.year or row.get("fiscal_period") != f"Q{quarter}":
            raise DataFetchError("fuyao returned inconsistent income statement periods")

        try:
            pub = _local_date(row.get("report_date_ms"))
        except DataFetchError:
            pub = None
        # The upstream date can belong to a later filing with comparative figures.
        # Accept dates in the normal disclosure window of this period only.
        if pub and (
            not end < pub <= today
            or pub.year != end.year + (quarter == 4)
            or pub.month not in _DISCLOSURE_MONTHS[quarter]
        ):
            pub = None
        values = {
            field: safe_float(row.get(field))
            for field in (*_FINANCIAL_AMOUNTS.values(), "operating_costs", "basic_eps")
        }
        key = end.year * 4 + quarter
        record = (end, pub, values)
        if cumulative.setdefault(key, record) != record:
            conflicts.add(key)

    quarters = {}
    for key, (end, pub, values) in sorted(cumulative.items()):
        if key in conflicts:
            pub, values = None, {}
        q1 = end.month == 3
        _, prev_pub, prev_values = cumulative.get(key - 1, (None, None, {}))
        if q1:
            single = values
        else:
            single = {}
            if key - 1 not in conflicts and prev_pub and pub and prev_pub < pub:
                for field, value in values.items():
                    previous = prev_values.get(field)
                    if field != "basic_eps" and value is not None and previous is not None:
                        single[field] = value - previous
        amounts = {}
        for output, field in _FINANCIAL_AMOUNTS.items():
            value = single.get(field)
            amounts[output] = None if value is None else value / 1e8
        revenue = single.get("operating_income")
        cost = single.get("operating_costs")
        profit = single.get("net_profit")
        quarters[key] = {
            "report_date": end.isoformat(),
            "pub_date": pub.isoformat() if pub else None,
            **amounts,
            "eps": values.get("basic_eps") if q1 and pub else None,
            "gross_margin_pct": (
                (revenue - cost) / revenue * 100
                if revenue and revenue > 0 and cost is not None
                else None
            ),
            "net_margin_pct": (
                profit / revenue * 100 if revenue and revenue > 0 and profit is not None else None
            ),
        }
    return quarters


def _add_income_growth(quarters: dict[int, dict]) -> None:
    for key, current in quarters.items():
        for comparison, offset in (("qoq", 1), ("yoy", 4)):
            base = quarters.get(key - offset, {})
            known_at = current["pub_date"]
            base_date = base.get("pub_date")
            for name, field in (
                ("revenue", "total_revenue_yi"),
                ("net_profit", "net_profit_attr_yi"),
            ):
                value, previous = current[field], base.get(field)
                current[f"{name}_{comparison}_pct"] = (
                    (value - previous) / abs(previous) * 100
                    if known_at
                    and base_date
                    and base_date <= known_at
                    and previous
                    and value is not None
                    else None
                )


def _number(item: dict, field: str) -> int | float:
    value = item.get(field)
    if type(value) not in (int, float) or not math.isfinite(value):
        raise DataFetchError(f"fuyao returned invalid {field}")
    if field.endswith("_price") and value <= 0:
        raise DataFetchError(f"fuyao returned nonpositive {field}")
    if field in ("volume", "turnover") and value < 0:
        raise DataFetchError(f"fuyao returned negative {field}")
    return value


def _dragon_tiger_stock(item: object) -> dict:
    if not isinstance(item, dict):
        raise DataFetchError("fuyao dragon-tiger-list returned an invalid stock item")
    ticker = item.get("ticker")
    thscode = item.get("thscode")
    if ticker is not None and (
        not isinstance(ticker, str) or not re.fullmatch(r"[0-9]{6}", ticker)
    ):
        raise DataFetchError("fuyao dragon-tiger-list returned an invalid stock code")
    if thscode is not None:
        if not isinstance(thscode, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", thscode):
            raise DataFetchError("fuyao dragon-tiger-list returned an invalid thscode")
        code = normalize_stock_code(thscode)
        if ticker is not None and ticker != code:
            raise DataFetchError("fuyao dragon-tiger-list returned an inconsistent stock code")
    elif ticker is not None:
        code = normalize_stock_code(ticker)
    else:
        raise DataFetchError("fuyao dragon-tiger-list returned no stock code")
    name = item.get("name", "")
    if not isinstance(name, str):
        raise DataFetchError("fuyao dragon-tiger-list returned an invalid stock name")
    range_days = item.get("range_days")
    if type(range_days) is not int or range_days < 1:
        raise DataFetchError("fuyao dragon-tiger-list returned invalid range_days")
    change_pct = safe_float(_number(item, "change") * 100)
    if change_pct is None:
        raise DataFetchError("fuyao dragon-tiger-list returned invalid change")
    return {
        "code": code,
        "name": name,
        "change_pct": round(change_pct, 2),
        "net_buy_wan": _number(item, "net_value") / 10_000,
        "buy_wan": (
            round(_number(item, "buy_value") / 10_000, 1)
            if item.get("buy_value") is not None
            else None
        ),
        "sell_wan": (
            round(_number(item, "sell_value") / 10_000, 1)
            if item.get("sell_value") is not None
            else None
        ),
    }


def _years_after(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # February 29 in a non-leap target year
        return day.replace(year=day.year + years, day=28)


def _supports_price_window(start: date, end: date, today: date, asset: str) -> bool:
    if start > end or start > today:
        return False
    if asset == "index":
        return _years_after(today, -5) <= start and end <= today
    # The inclusive end is sent as the last millisecond of that date.
    return end < _years_after(start, 10)


def _price_bars(
    items: list, start: date, end: date, *, require_turnover: bool = False
) -> dict[str, dict]:
    bars = {}
    for item in items:
        day = _local_date(item.get("date_ms") if isinstance(item, dict) else None)
        if not start <= day <= end:
            continue
        key = day.isoformat()
        if key in bars:
            raise DataFetchError("fuyao returned duplicate K-line dates")
        amount = None
        if require_turnover or item.get("turnover") is not None:
            amount = _number(item, "turnover")
        bars[key] = {
            "date": key,
            "open": _number(item, "open_price"),
            "high": _number(item, "high_price"),
            "low": _number(item, "low_price"),
            "close": _number(item, "close_price"),
            "volume": _number(item, "volume"),
            "amount": amount,
        }
    return bars


def _stock_thscode(symbol: str) -> str:
    code = normalize_stock_code(symbol)
    exchange = code_to_exchange(code)
    if exchange is None or not code.isascii():
        raise ValueError(f"Invalid A-share stock code: {symbol!r}")
    thscode = f"{code}.{exchange}"
    aliases = (code, thscode, f"{exchange}{code}", f"{code}.SS" if exchange == "SH" else thscode)
    if symbol.strip().upper() not in aliases:
        raise ValueError(f"Stock exchange does not match the code: {symbol!r}")
    return thscode


def _stock_price_symbol(symbol: str) -> str:
    try:
        return _stock_thscode(symbol)
    except ValueError as exc:
        raise DataFetchError("fuyao requires an A-share stock code") from exc


def _index_price_symbol(code: str) -> str:
    index = CSI_INDEX_MAP.get(normalize_stock_code(code))
    if index is None:
        raise DataFetchError("fuyao requires a standard A-share index code")
    exchange, ticker = index[0].split(".")
    return f"{ticker}.{exchange.upper()}"


def _etf_thscode(symbol: str) -> str:
    code, exchange = parse_etf_symbol(symbol)
    if exchange is None:
        raise ValueError("ETF symbol must include its catalog exchange, e.g. 510500.SH")
    return f"{code}.{exchange}"


def _snapshot_quote(
    item: object, thscode: str, *, asset: str = "stock"
) -> UnifiedRealtimeQuote | None:
    code = thscode.split(".")[0]
    # Exchange indices may carry a separate ticker alias (e.g. 1A0001).
    if (
        not isinstance(item, dict)
        or item.get("thscode") != thscode
        or (asset in ("stock", "etf") and item.get("ticker") != code)
        or "last_price" not in item
    ):
        raise DataFetchError("fuyao returned an invalid quote identity or record")
    if item["last_price"] is None:
        return None
    return UnifiedRealtimeQuote(
        code=code,
        source=RealtimeSource.FUYAO,
        price=_number(item, "last_price"),
        change_amount=safe_float(item.get("price_change")),
        change_pct=safe_float(item.get("price_change_ratio_pct")),
        open_price=safe_float(item.get("open_price")),
        high=safe_float(item.get("high_price")),
        low=safe_float(item.get("low_price")),
        pre_close=safe_float(item.get("prev_price")),
        volume=safe_int(item.get("volume")),
        amount=safe_float(item.get("turnover")),
    )


def _article_fields(item: dict, url_field: str) -> tuple[str, str]:
    title, url = item.get("title"), item.get(url_field)
    if (
        not isinstance(title, str)
        or not title.strip()
        or not isinstance(url, str)
        or not url.lower().startswith(("http://", "https://"))
        or not source_domain(url)
    ):
        raise DataFetchError("fuyao returned an invalid article title or URL")
    return title, url


def _flash_article(item: dict, timestamp_ms: int) -> dict:
    title, url = _article_fields(item, "encoded_url")
    try:
        publish_time = datetime.fromtimestamp(timestamp_ms // 1000, SHANGHAI_TZ).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (OverflowError, OSError, ValueError):
        raise DataFetchError("fuyao flash news returned an invalid timestamp") from None
    summary = item.get("summary")
    return {
        "title": title,
        "url": url,
        "source_domain": source_domain(url),
        "publish_time": publish_time,
        "snippet": summary if isinstance(summary, str) else "",
    }


def _named_board_rows(items: list, tag: str | None) -> list[dict]:
    rows = {}
    for item in items:
        if not isinstance(item, dict):
            raise DataFetchError("fuyao returned an invalid board row")
        thscode = item.get("thscode")
        name = item.get("name")
        row_tag = item.get("type") if "type" in item else tag
        if (
            not isinstance(thscode, str)
            or not re.fullmatch(r"[0-9]{6}\.TI", thscode)
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(row_tag, str)
            or row_tag not in _BOARD_TAGS
            or (tag is not None and row_tag != tag)
        ):
            raise DataFetchError("fuyao returned an invalid board identity or tag")
        code = thscode[:-3]
        row = {"board_code": code, "name": name.strip(), "tag": row_tag}
        if rows.setdefault((code, row_tag), row) != row:
            raise DataFetchError("fuyao returned conflicting board names")
    return list(rows.values())


class FuyaoFetcher(BaseFetcher):
    """Token-backed provider for A-share reference data, financial history, boards and news."""

    name = "FuyaoFetcher"
    priority = int(os.getenv("FUYAO_PRIORITY", "7"))
    supported_markets = {"csi"}
    supported_data_types = (
        DataCapability.STOCK_NEWS
        | DataCapability.NEWS_FLASH
        | DataCapability.ANNOUNCEMENT
        | DataCapability.THS_BOARD_DAILY
        | DataCapability.THS_BOARD_SNAPSHOT
        | DataCapability.FUYAO_BOARD_CATALOG
        | DataCapability.FUYAO_BOARD_CONSTITUENTS
        | DataCapability.FUYAO_STOCK_MEMBERSHIPS
        | DataCapability.STOCK_FINANCIAL_SERIES
        | DataCapability.STOCK_ZT_POOL
        | DataCapability.STOCK_ZT_REASON
        | DataCapability.TRADE_CALENDAR
        | DataCapability.STOCK_LIST
        | DataCapability.STOCK_KLINE
        | DataCapability.INDEX_KLINE
        | DataCapability.STOCK_REALTIME_QUOTE
        | DataCapability.INDEX_REALTIME_QUOTE
        | DataCapability.DRAGON_TIGER
        | DataCapability.DIVIDEND
        | DataCapability.ETF_LIST
        | DataCapability.ETF_REALTIME_QUOTE
        | DataCapability.ETF_KLINE
    )

    def __init__(self) -> None:
        self._token = os.getenv("FUYAO_TOKEN", "").strip()

    def is_available(self) -> bool:
        return bool(self._token)

    def _subclass_unavailable_reason(self) -> str | None:
        return None if self.is_available() else "FUYAO_TOKEN is not set"

    def _normalize_data(self, df, stock_code):
        return df.reindex(columns=STANDARD_COLUMNS)

    def supports_kline(self, period: str, adjust: str, market: str, asset: str) -> bool:
        if market != "csi":
            return False
        if asset == "index":
            return period == "d" and not adjust
        return (
            asset == "stock" and period in _KLINE_INTERVALS and (adjust or "") in _KLINE_ADJUSTMENTS
        )

    def supports_kline_window(self, start_date: str, end_date: str, asset: str) -> bool:
        try:
            start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        except (TypeError, ValueError):
            return False
        today = date.fromisoformat(shanghai_today())
        return _supports_price_window(start, end, today, asset)

    def _request(
        self,
        url: str,
        params: dict,
        label: str,
        *,
        timeout: int = 10,
        empty_on_unknown_thscode: bool = False,
        empty_business_responses: tuple[tuple[int, str], ...] = (),
        empty_business_codes: tuple[int, ...] = (),
    ):
        if not self.is_available():
            raise DataFetchError("FUYAO_TOKEN is not set")
        try:
            response = requests.get(
                url,
                params=params,
                headers={"X-api-key": self._token},
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.Timeout:
            raise DataFetchError(f"fuyao {label} request timed out") from None
        except requests.RequestException:
            raise DataFetchError(f"fuyao {label} request failed") from None

        if response.status_code != 200:
            raise DataFetchError(f"fuyao {label} HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError:
            raise DataFetchError(f"fuyao {label} returned invalid JSON") from None
        code = payload.get("code") if isinstance(payload, dict) else None
        if type(code) is not int:
            raise DataFetchError(f"fuyao {label} returned an invalid response code")
        if (
            empty_on_unknown_thscode
            and code == 1002
            and payload.get("message") == "Unknown thscode"
        ):
            return {"item": []}
        if code != 0:
            if (
                code in empty_business_codes
                or (code, payload.get("message")) in empty_business_responses
            ):
                return _NO_COVERAGE
            raise DataFetchError(f"fuyao {label} business code {code}")

        return payload.get("data")

    def _price_data(self, base_url: str, path: str, params: dict) -> dict:
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        return self._items_data(f"{base_url}/{path}", params, path)

    def _fetch_raw_data(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        frequency: str = "d",
        adjust: str | None = None,
        *,
        asset: str | None = None,
    ) -> pd.DataFrame:
        if asset is None:
            # Manager calls supply the route's asset explicitly. Match its legacy
            # bare-code default for direct callers, and honor a stock suffix.
            code = normalize_stock_code(stock_code)
            index = CSI_INDEX_MAP.get(code)
            asset = "stock"
            if index is not None and stock_code.strip().upper() in (
                code,
                _index_price_symbol(code),
                index[0].upper(),
            ):
                asset = "index"
        if not self.supports_kline(frequency, adjust or "", "csi", asset):
            raise DataFetchError("fuyao does not support this K-line period or adjustment")

        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        today = date.fromisoformat(shanghai_today())
        if not _supports_price_window(start, end, today, asset):
            raise DataFetchError("fuyao K-line window is outside provider coverage")
        if asset == "index":
            symbol = _index_price_symbol(stock_code)
            base_url = f"{_INDEX_URL}/prices"
        else:
            symbol = _stock_price_symbol(stock_code)
            base_url = _STOCK_PRICES_URL

        batch = frequency != "d"
        interval = _KLINE_INTERVALS[frequency]
        params = {
            "thscodes" if batch else "thscode": symbol,
            "interval": interval,
            "start": _shanghai_midnight_ms(start),
            "end": _shanghai_midnight_ms(end + timedelta(days=1)) - 1,
        }
        if asset == "stock":
            params["adjust"] = _KLINE_ADJUSTMENTS[adjust or ""]
        data = self._price_data(base_url, "historical-batch" if batch else "historical", params)
        if (
            data.get("interval", interval) != interval
            or data.get("adjust", params.get("adjust")) != params.get("adjust")
            or data.get("thscode", symbol) != symbol
        ):
            raise DataFetchError("fuyao returned a different K-line series")

        items = data["item"]
        if batch:
            if not items:
                return pd.DataFrame()
            if (
                len(items) != 1
                or not isinstance(items[0], dict)
                or items[0].get("thscode") != symbol
                or not isinstance(items[0].get("item"), list)
            ):
                raise DataFetchError("fuyao returned an invalid K-line group")
            items = items[0]["item"]

        # Upstream may include the whole ending week/month, even when the
        # requested end is earlier than the aggregate bar's label.
        bars = _price_bars(items, start, min(end, today))
        return pd.DataFrame(bars.values())

    def _single_snapshot(self, symbol: str, *, asset: str) -> UnifiedRealtimeQuote | None:
        from ..market_quotes import snapshot_readiness_floor

        base_url = _STOCK_PRICES_URL if asset == "stock" else f"{_INDEX_URL}/prices"
        data = self._price_data(base_url, "snapshot", {"thscodes": symbol})
        items = data["item"]
        if not items:
            return None
        if len(items) != 1:
            raise DataFetchError("fuyao returned more than one quote")
        quote = _snapshot_quote(items[0], symbol, asset=asset)
        if quote is not None:
            now = datetime.now(SHANGHAI_TZ)
            ready = _market_datetime(data.get("timestamp"))
            if ready > now or ready.date() < snapshot_readiness_floor(now).date():
                raise DataFetchError("fuyao quote is outside the latest trading day")
            quote.can_supply_today_bar = (
                ready.date() == now.date() and ready.time() >= A_SHARE_AUCTION_OPEN
            )
        return quote

    def get_realtime_quote(self, stock_code: str) -> UnifiedRealtimeQuote | None:
        return self._single_snapshot(_stock_price_symbol(stock_code), asset="stock")

    def get_index_realtime_quote(self, index_code: str) -> UnifiedRealtimeQuote | None:
        return self._single_snapshot(_index_price_symbol(index_code), asset="index")

    def get_all_etfs(self) -> list[dict]:
        """Read the complete ETF catalog via the asset-filtered ticker list."""
        entries = []
        seen = set()
        overlap = None
        today = date.fromisoformat(shanghai_today())
        while True:
            items = self._items_data(
                _TICKER_LIST_URL,
                {
                    "asset_type": "fund-etf",
                    "limit": _ETF_TICKER_PAGE_SIZE,
                    "offset": max(0, len(seen) - 1),
                },
                "ETF ticker list",
            )["item"]
            if len(items) > _ETF_TICKER_PAGE_SIZE:
                raise DataFetchError("fuyao returned an invalid ETF ticker page")
            if overlap is not None and (not items or items[0] != overlap):
                raise DataFetchError("fuyao ETF ticker pages do not join at the requested offset")
            for item in items[1 if overlap is not None else 0 :]:
                if not isinstance(item, dict) or item.get("asset_type") != "fund-etf":
                    raise DataFetchError("fuyao returned a non-ETF ticker in the ETF catalog")
                entry = etf_catalog_entry(
                    item.get("thscode"), item.get("name"), item.get("exchange")
                )
                key = (entry["code"], entry["exchange"])
                if (
                    item.get("ticker") != entry["code"]
                    or code_to_exchange(entry["code"]) is not None
                    or key in seen
                ):
                    raise DataFetchError("fuyao returned an inconsistent or repeated ETF ticker")
                seen.add(key)
                if _ticker_is_active(item, today):
                    entries.append(entry)
            if len(items) < _ETF_TICKER_PAGE_SIZE:
                break
            overlap = items[-1]
        return entries

    def _fund_market_data(self, path: str, params: dict) -> dict | None:
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        data = self._request(
            f"{_FUND_MARKET_URL}/{path}",
            params,
            f"ETF {path}",
            timeout=20 if path == "historical" else 10,
            empty_business_codes=(3002,),
        )
        if data is _NO_COVERAGE:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("item"), list):
            raise DataFetchError(f"fuyao ETF {path} returned invalid data")
        return data

    def get_etf_quote(self, symbol: str) -> UnifiedRealtimeQuote | None:
        """Read the latest snapshot for one exchange-qualified ETF symbol."""
        thscode = _etf_thscode(symbol)
        data = self._fund_market_data("snapshot", {"thscode": thscode})
        if data is None or not data["item"]:
            return None
        if len(data["item"]) != 1:
            raise DataFetchError("fuyao returned more than one ETF quote")
        item = data["item"][0]
        quote = _snapshot_quote(item, thscode, asset="etf")
        if quote is not None:
            quote.amplitude = safe_float(item.get("price_amplitude_ratio_pct"))
            quote.turnover_rate = safe_float(item.get("turnover_ratio_pct"))
            quote.as_of = _market_datetime(data.get("timestamp"))
        return quote

    def get_etf_kline(self, symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
        """Read the intersection of the requested dates and fuyao's five-year coverage."""
        thscode = _etf_thscode(symbol)
        today = date.fromisoformat(shanghai_today())
        start = max(date.fromisoformat(start_date), _years_after(today, -5))
        end = min(date.fromisoformat(end_date), today)
        if start > end:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        # The timestamp for the inclusive end of the anniversary date would
        # exceed the five-year request limit measured from the start timestamp.
        anniversary = _years_after(start, 5)
        windows = [(start, end)]
        if end >= anniversary:
            windows = [(start, anniversary - timedelta(days=1)), (anniversary, end)]
        bars = {}
        for first, last in windows:
            data = self._fund_market_data(
                "historical",
                {
                    "thscode": thscode,
                    "interval": "1d",
                    "start": _shanghai_midnight_ms(first),
                    "end": _shanghai_midnight_ms(last + timedelta(days=1)) - 1,
                },
            )
            if data is None:
                continue
            if (
                data.get("thscode") != thscode
                or data.get("interval") != "1d"
                or data.get("adjust") is not None
            ):
                raise DataFetchError("fuyao returned mismatched ETF historical data")
            bars.update(_price_bars(data["item"], first, last))
        frame = self._normalize_data(pd.DataFrame(bars[key] for key in sorted(bars)), thscode)
        frame["date"] = pd.to_datetime(frame["date"])
        return frame

    def get_realtime_quotes(self, market: str = "csi") -> list[UnifiedRealtimeQuote]:
        """Return priced quotes only after validating the entire paged universe."""
        from ..market_quotes import snapshot_readiness_floor

        if market != "csi":
            return []

        quotes = []
        page_times = []
        offset = total = 0
        previous_symbol = ""
        while offset == 0 or offset < total:
            data = self._price_data(
                _STOCK_PRICES_URL, "snapshot", {"limit": _SNAPSHOT_PAGE_SIZE, "offset": offset}
            )
            page_total = data.get("total")
            items = data["item"]
            if type(page_total) is not int or page_total <= 0:
                raise DataFetchError("fuyao snapshot returned an invalid market total")
            if offset == 0:
                total = page_total
            if page_total != total or len(items) != min(_SNAPSHOT_PAGE_SIZE, total - offset):
                raise DataFetchError("fuyao snapshot pagination returned an incomplete market")

            page_times.append(_market_datetime(data.get("timestamp")))
            for item in items:
                symbol = item.get("thscode") if isinstance(item, dict) else None
                if (
                    not isinstance(symbol, str)
                    or symbol != _stock_price_symbol(symbol)
                    or symbol <= previous_symbol
                ):
                    raise DataFetchError(
                        "fuyao snapshot returned duplicate or unordered stock codes"
                    )
                previous_symbol = symbol
                quote = _snapshot_quote(item, symbol)
                if quote is not None:
                    quotes.append(quote)
            offset += len(items)

        now = datetime.now(SHANGHAI_TZ)
        oldest = snapshot_readiness_floor(now)
        if any(not oldest <= ready <= now for ready in page_times):
            raise DataFetchError("fuyao snapshot page is outside the current cache session")
        return quotes

    def get_trade_calendar(self) -> list[str]:
        """Fetch the configured A-share calendar range in nonoverlapping year segments."""
        today = date.fromisoformat(shanghai_today())
        try:
            start_year = int(
                os.getenv("TRADE_CALENDAR_START_YEAR")
                or os.getenv("MYQUANT_CALENDAR_START_YEAR")
                or str(_A_SHARE_HISTORY_START.year)
            )
            end_year = int(os.getenv("TRADE_CALENDAR_END_YEAR") or str(today.year))
            start = max(date(start_year, 1, 1), _A_SHARE_HISTORY_START)
            end = date(end_year, 12, 31)
        except ValueError:
            raise DataFetchError("fuyao trade calendar has an invalid configured year") from None
        required_start = max(start, trade_calendar.FIRST_A_SHARE_TRADE_DATE)
        required_end = min(end, today)
        if required_end < required_start:
            raise DataFetchError("fuyao trade calendar has an invalid configured range")

        days: set[date] = set()
        while start <= end:
            segment_end = date(min(start.year + 9, end_year), 12, 31)
            data = self._request(
                _CALENDAR_URL,
                {
                    "start_date": start.strftime("%Y%m%d"),
                    "end_date": segment_end.strftime("%Y%m%d"),
                },
                "trade calendar",
            )
            items = data.get("item") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise DataFetchError("fuyao returned an invalid calendar segment")
            days.update(_calendar_date(item, start, segment_end) for item in items)
            if segment_end == end:
                break
            start = segment_end + timedelta(days=1)

        ordered = sorted(days)
        if (
            not ordered
            or ordered[0] > required_start + _MAX_CALENDAR_GAP
            or (
                required_start == trade_calendar.FIRST_A_SHARE_TRADE_DATE
                and ordered[0] != required_start
            )
            or ordered[-1] < required_end - _MAX_CALENDAR_GAP
            or any(b - a > _MAX_CALENDAR_GAP for a, b in zip(ordered, ordered[1:], strict=False))
        ):
            raise DataFetchError("fuyao returned incomplete trade calendar coverage")
        return [day.isoformat() for day in ordered]

    def get_all_stocks(self, market: str = "cn") -> list[dict]:
        """Fetch an entire active A-share ticker snapshot before returning any rows."""
        if market not in ("csi", "cn"):
            return []

        today = date.fromisoformat(shanghai_today())
        rows = []
        seen = set()
        overlap = None
        while True:
            data = self._request(
                _TICKER_LIST_URL,
                {
                    "asset_type": "a-share",
                    "offset": max(0, len(seen) - 1),
                    "limit": _TICKER_PAGE_SIZE,
                },
                "A-share ticker list",
            )
            items = data.get("item") if isinstance(data, dict) else None
            if not isinstance(items, list) or len(items) > _TICKER_PAGE_SIZE:
                raise DataFetchError("fuyao returned an invalid ticker list page")
            # Re-read the last row to check that the next page joins at the
            # expected offset. The upstream timestamp is not a snapshot ID.
            if overlap is not None and (not items or items[0] != overlap):
                raise DataFetchError("fuyao ticker list pages do not join at the requested offset")

            for item in items[1 if overlap is not None else 0 :]:
                stock, active = _a_share_ticker(item, today)
                code = stock["code"]
                if code in seen:
                    raise DataFetchError("fuyao ticker list contains a repeated stock code")
                seen.add(code)
                if active:
                    rows.append(stock)
            if len(items) < _TICKER_PAGE_SIZE:
                break
            overlap = items[-1]

        if {row["exchange"] for row in rows} != _A_SHARE_EXCHANGES:
            raise DataFetchError("fuyao ticker list does not cover SH, SZ and BJ")
        return sorted(rows, key=lambda row: row["code"])

    def _read_limit_pool(self, pool_type: str, day: str) -> dict[str, dict]:
        """Collect a complete, consistently paginated pool keyed by canonical code."""
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        endpoint = _LIMIT_POOL_PATHS.get(pool_type)
        if endpoint is None:
            raise DataFetchError(f"fuyao does not support pool type {pool_type!r}")
        try:
            date_ms = _shanghai_midnight_ms(datetime.strptime(day, "%Y-%m-%d").date())
        except (ValueError, OverflowError, OSError):
            raise DataFetchError("fuyao limit pools require a YYYY-MM-DD date") from None

        size = _LIMIT_POOL_PAGE_SIZE
        page = 1
        total = None
        stocks: dict[str, dict] = {}
        while True:
            data = self._request(
                f"{_SPECIAL_DATA_URL}/{endpoint}",
                {"date_ms": date_ms, "page": page, "size": size},
                endpoint,
            )
            if not isinstance(data, dict):
                raise DataFetchError(f"fuyao {endpoint} returned invalid data on page {page}")
            pagination = data.get("pagination")
            items = data.get("item")
            if (
                not isinstance(pagination, dict)
                or not isinstance(items, list)
                or any(
                    type(pagination.get(key)) is not int
                    for key in ("total", "pages", "size", "page")
                )
            ):
                raise DataFetchError(f"fuyao {endpoint} returned invalid pagination on page {page}")
            page_total = pagination["total"]
            pages = pagination["pages"]
            if total is None:
                total = page_total
            if (
                page_total < 0
                or page_total != total
                or pagination["page"] != page
                or pagination["size"] != size
                or pages != (total + size - 1) // size
                or len(items) != min(size, total - len(stocks))
            ):
                raise DataFetchError(f"fuyao {endpoint} returned inconsistent page {page}")

            for item in items:
                if not isinstance(item, dict):
                    raise DataFetchError(
                        f"fuyao {endpoint} returned an invalid stock on page {page}"
                    )
                symbol = item.get("thscode") or item.get("ticker")
                code = normalize_stock_code(symbol) if isinstance(symbol, str) else ""
                if not re.fullmatch(r"[0-9]{6}", code) or code in stocks:
                    raise DataFetchError(
                        f"fuyao {endpoint} returned an invalid or duplicate stock code on page {page}"
                    )
                stocks[code] = item
            if page >= pages:
                return stocks
            page += 1

    def get_zt_pool(self, pool_type: str, date: str) -> list[dict]:
        """Return the complete limit-up, limit-down or failed limit-up pool for date."""
        return [
            {**_limit_stock(code, item), **_limit_pool_fields(pool_type, item)}
            for code, item in self._read_limit_pool(pool_type, date).items()
        ]

    def get_zt_reason(self, date: str) -> list[dict]:
        """Project the complete limit-up pool into per-stock reasons for date."""
        return [
            {
                **_limit_stock(code, item),
                **_limit_up_fields(item),
                "reason": _limit_text(item.get("limit_up_reason")),
            }
            for code, item in self._read_limit_pool("zt", date).items()
        ]

    def get_daily_dragon_tiger(
        self, trade_date: str = "", min_net_buy: float | None = None
    ) -> dict:
        """Return one row per listing record in the unpaginated market-wide board."""
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")

        today = date.fromisoformat(shanghai_today())
        earliest = _years_after(today, -1)
        params = {"board_type": "all"}
        if trade_date:
            try:
                requested_day = date.fromisoformat(trade_date)
            except ValueError:
                raise DataFetchError("fuyao dragon-tiger-list requires a YYYY-MM-DD date") from None
            if requested_day.isoformat() != trade_date:
                raise DataFetchError("fuyao dragon-tiger-list requires a YYYY-MM-DD date")
            if not earliest <= requested_day <= today:
                raise DataFetchError("trade_date is outside fuyao's one-year date window")
            params["date"] = trade_date

        data = self._request(
            f"{_SPECIAL_DATA_URL}/{_DRAGON_TIGER_PATH}", params, _DRAGON_TIGER_PATH
        )
        if not isinstance(data, dict):
            raise DataFetchError("fuyao dragon-tiger-list returned invalid data")
        if data.get("board_type") != "all":
            raise DataFetchError("fuyao dragon-tiger-list returned invalid board_type")

        actual_date = data.get("trade_date")
        try:
            actual_day = date.fromisoformat(actual_date)
        except (TypeError, ValueError):
            raise DataFetchError("fuyao dragon-tiger-list returned invalid trade_date") from None
        if (
            actual_day.isoformat() != actual_date
            or not earliest <= actual_day <= today
            or actual_day.weekday() >= 5
            or (trade_date and actual_date != trade_date)
        ):
            raise DataFetchError("fuyao dragon-tiger-list returned unexpected trade_date")

        items = data.get("stock_items")
        if not isinstance(items, list):
            raise DataFetchError("fuyao dragon-tiger-list returned invalid stock_items")
        stocks = [_dragon_tiger_stock(item) for item in items]
        counts = (data.get("count"), data.get("stock_count"))
        if any(type(count) is not int for count in counts) or counts != (
            len(stocks),
            len({stock["code"] for stock in stocks}),
        ):
            raise DataFetchError("fuyao dragon-tiger-list returned inconsistent record counts")
        if min_net_buy is not None and stocks:
            stocks = [stock for stock in stocks if stock["net_buy_wan"] >= min_net_buy]
            if not stocks:
                raise DataFetchError("fuyao dragon-tiger-list: no records match min_net_buy")
        for stock in stocks:
            stock["net_buy_wan"] = round(stock["net_buy_wan"], 1)
        return {"date": actual_date, "total": len(stocks), "stocks": stocks}

    def get_dividend(self, code: str, page_size: int = 20) -> list[dict]:
        """Serve the requested history only when its distributions are pure cash."""
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        try:
            thscode = _stock_thscode(code)
        except ValueError:
            return []
        data = self._request(
            _ADJUSTMENT_FACTORS_URL,
            {"thscode": thscode},
            "adjustment factors",
            empty_business_responses=(
                (1002, f"Unknown thscode: {thscode}"),
                (3002, f"No adjustment events for thscode={thscode}"),
            ),
        )
        if data is _NO_COVERAGE:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("item"), list):
            raise DataFetchError("fuyao returned invalid adjustment factor data")
        ticker = thscode.split(".")[0]
        if data.get("thscode") != thscode or data.get("ticker") != ticker:
            raise DataFetchError("fuyao returned an inconsistent adjustment factor symbol")

        today = date.fromisoformat(shanghai_today())
        events: dict[date, list[tuple[float, float]]] = {}
        for item in data["item"]:
            if not isinstance(item, dict) or item.get("ticker") != ticker:
                raise DataFetchError("fuyao returned an invalid adjustment factor row")
            timestamp = item.get("ex_date_ms")
            day = _local_date(timestamp)
            if day < _A_SHARE_HISTORY_START or timestamp != _shanghai_midnight_ms(day):
                raise DataFetchError("fuyao returned an invalid ex-dividend date")
            cash = _dividend_amount(item.get("dividend_per_share"))
            shares = _dividend_amount(item.get("per_share_bonus"))
            if day < today:
                events.setdefault(day, []).append((cash, shares))

        records = []
        limit = max(1, min(page_size, 100))
        for day in sorted(events, reverse=True):
            rows = events[day]
            # Rights issues can appear with both fields explicitly zero.
            if not any(cash or shares for cash, shares in rows):
                continue
            if len(rows) != 1:
                raise DataFetchError(
                    "fuyao returned multiple adjustment factors on a dividend date"
                )
            cash, shares = rows[0]
            # The factor combines stock dividends and capital transfers. Skipping it
            # would silently replace an unrepresentable distribution with an older one.
            if shares > 0:
                raise DataFetchError("fuyao cannot separate stock dividends and capital transfers")
            records.append(
                {
                    "date": day.isoformat(),
                    "bonus_rmb": cash,
                    "transfer_ratio": 0.0,
                    "bonus_ratio": 0.0,
                    "plan": "实施",
                }
            )
            if len(records) == limit:
                break
        return records

    def get_financial_history(
        self, code: str, start_date: str | None = None, end_date: str | None = None
    ) -> list[dict]:
        """Read a single-quarter income history with inclusive report-period bounds."""
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        thscode = _stock_thscode(code)
        today = date.fromisoformat(shanghai_today())
        start = (
            max(date.fromisoformat(start_date), _A_SHARE_HISTORY_START)
            if start_date
            else _A_SHARE_HISTORY_START
        )
        end = min(date.fromisoformat(end_date), today) if end_date else today
        if end < start:
            return []

        def income_items(window: dict) -> list:
            data = self._request(
                _INCOME_URL,
                {"thscode": thscode, "period": "quarterly", **window},
                "financial income",
                empty_on_unknown_thscode=True,
            )
            if not isinstance(data, dict) or not isinstance(data.get("item"), list):
                raise DataFetchError("fuyao returned invalid financial income data")
            return data["item"]

        has_window = start_date is not None or end_date is not None
        if has_window:
            items = []
            # A YoY base can itself need the previous cumulative report.
            cursor = max(_A_SHARE_HISTORY_START, start - timedelta(days=5 * 92))
            while cursor <= end:
                # The upstream accepts both inclusive bounds, at most 10 years apart.
                last = min(end, cursor + timedelta(days=3650))
                items.extend(
                    income_items(
                        {
                            "start": _shanghai_midnight_ms(cursor),
                            "end": _shanghai_midnight_ms(last),
                        }
                    )
                )
                cursor = last + timedelta(days=1)
        else:
            items = income_items({"limit": 20})

        quarters = _income_quarters(items, thscode, today)
        _add_income_growth(quarters)
        records = [
            row
            for row in quarters.values()
            if start.isoformat() <= row["report_date"] <= end.isoformat()
        ]
        if not has_window:
            records = records[-12:]
        if not any(row[field] is not None for row in records for field in _FINANCIAL_AMOUNTS):
            return []  # Let the legacy source try when no single-quarter amounts are usable.
        return records

    def _items_data(self, url: str, params: dict, label: str) -> dict:
        data = self._request(url, params, label)
        if not isinstance(data, dict) or not isinstance(data.get("item"), list):
            raise DataFetchError(f"fuyao {label} returned invalid data")
        return data

    def _index_data(self, path: str, params: dict, label: str) -> dict:
        return self._items_data(f"{_INDEX_URL}/{path}", params, f"board {label}")

    def _relationship_data(self, path: str, params: dict, label: str) -> dict:
        # Explorer can instantiate a provider outside the manager.
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        return self._index_data(path, params, label)

    def get_fuyao_board_catalog(self, tag: str = "cn_concept") -> list[dict]:
        """Read the fuyao catalog for a single tag, with no THS cache writes."""
        if tag not in _BOARD_TAGS:
            raise ValueError(f"Unknown fuyao board tag: {tag!r}")
        data = self._relationship_data("catalog/ths-index-list", {"tag": tag}, "catalog")
        return _named_board_rows(data["item"], tag)

    def get_fuyao_board_constituents(self, board_code: str) -> list[dict]:
        """Read the raw components of one fuyao .TI index."""
        if not re.fullmatch(r"[0-9]{6}", board_code):
            raise ValueError("Expected a six-digit THS public board code")
        thscode = f"{board_code}.TI"
        data = self._relationship_data(
            "constituents/ths-stock-list", {"thscode": thscode}, "constituents"
        )
        if data.get("thscode", thscode) != thscode:
            raise DataFetchError("fuyao returned constituents for a different board")

        rows = {}
        for item in data["item"]:
            if not isinstance(item, dict):
                raise DataFetchError("fuyao returned an invalid constituent")
            symbol, name, ticker = item.get("thscode"), item.get("name"), item.get("ticker")
            if not isinstance(symbol, str) or not isinstance(name, str) or not name.strip():
                raise DataFetchError("fuyao returned an invalid constituent")
            try:
                expected = _stock_thscode(symbol)
            except ValueError:
                raise DataFetchError("fuyao returned an invalid constituent stock code") from None
            code, exchange = expected.split(".")
            if symbol != expected or ticker != code:
                raise DataFetchError("fuyao returned inconsistent constituent stock codes")
            rows.setdefault(
                code, {"stock_code": code, "stock_name": name.strip(), "exchange": exchange}
            )
        return list(rows.values())

    def get_fuyao_stock_memberships(self, stock_codes: str, tag: str | None = None) -> list[dict]:
        """Reverse lookup for comma-separated stock symbols, in first-seen order."""
        if tag is not None and tag not in _BOARD_TAGS:
            raise ValueError(f"Unknown fuyao board tag: {tag!r}")
        symbols = list(dict.fromkeys(_stock_thscode(code) for code in stock_codes.split(",")))
        groups = []
        for start in range(0, len(symbols), _REVERSE_BATCH_SIZE):
            batch = symbols[start : start + _REVERSE_BATCH_SIZE]
            params = {"thscode": ",".join(batch)}
            if tag is not None:
                params["type"] = tag
            data = self._relationship_data(
                "constituents/ths-index-list-by-stock", params, "stock memberships"
            )
            by_symbol = {}
            for group in data["item"]:
                symbol = group.get("thscode") if isinstance(group, dict) else None
                if not isinstance(symbol, str) or symbol not in batch or symbol in by_symbol:
                    raise DataFetchError("fuyao returned an unexpected or duplicate stock group")
                items = group.get("index_list")
                if not isinstance(items, list) or any(
                    not isinstance(item, dict) or "type" not in item for item in items
                ):
                    raise DataFetchError("fuyao returned an invalid stock group")
                by_symbol[symbol] = _named_board_rows(items, tag)
            if len(by_symbol) != len(batch):
                raise DataFetchError("fuyao omitted a requested stock group")
            groups.extend(
                {"stock_code": symbol.split(".")[0], "boards": by_symbol[symbol]}
                for symbol in batch
            )
        return groups

    def get_board_history(
        self,
        board_code: str,
        frequency: str = "d",
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        days: int = 30,
    ) -> list[dict]:
        from .ths_fetcher import _resolve_ths_date_range

        if (frequency or "d").lower() != "d":
            return []
        start, end = _resolve_ths_date_range(start_date, end_date, days)
        today = date.fromisoformat(shanghai_today())
        oldest = _years_after(today, -5)
        if (
            not oldest <= start <= end <= today
            or board.get_mapped_ths_board_name(board_code) is None
        ):
            return []
        thscode = f"{board_code}.TI"
        data = self._index_data(
            "prices/historical",
            {
                "thscode": thscode,
                "interval": "1d",
                "start": _shanghai_midnight_ms(start),
                "end": _shanghai_midnight_ms(end + timedelta(days=1)) - 1,
            },
            "historical",
        )
        if data.get("thscode", thscode) != thscode or data.get("interval", "1d") != "1d":
            raise DataFetchError("fuyao returned a different series")
        rows = _price_bars(data["item"], start, end, require_turnover=True)
        if not rows:
            return []
        sessions = trade_calendar.cached_trade_dates_in_range(start.isoformat(), end.isoformat())
        if not sessions.issubset(rows):
            raise DataFetchError("fuyao daily bars omit a cached trading session")
        return [{**rows[key], "frequency": "d"} for key in sorted(rows)]

    def get_board_realtime(self, board_code: str) -> dict | None:
        board_name = board.get_mapped_ths_board_name(board_code)
        if board_name is None:
            return None
        thscode = f"{board_code}.TI"
        data = self._index_data("prices/snapshot", {"thscodes": thscode}, "snapshot")
        items = data["item"]
        if len(items) != 1 or not isinstance(items[0], dict) or items[0].get("thscode") != thscode:
            return None
        day = _local_date(data.get("timestamp")).isoformat()
        today = shanghai_today()
        if day != today and day != trade_calendar.get_covered_trade_date_on_or_before(today):
            raise DataFetchError("fuyao board snapshot is outside the latest session")
        item = items[0]
        return {
            "board_code": board_code,
            "board_name": board_name,
            "price": _number(item, "last_price"),
            "open": _number(item, "open_price"),
            "high": _number(item, "high_price"),
            "low": _number(item, "low_price"),
            "prev_close": _number(item, "prev_price"),
            "change_amount": _number(item, "price_change"),
            "change_pct": _number(item, "price_change_ratio_pct"),
            # Match the THS internal quote contract used by all three consumers.
            "volume": int(_number(item, "volume") // 1_000_000),
            "amount": _number(item, "turnover") / 100_000_000,
        }

    def _fetch_news_page(self, thscode: str, offset: str, size: int) -> dict:
        page = self._request(
            _STOCK_NEWS_URL, {"thscode": thscode, "offset": offset, "size": size}, "stock news"
        )
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("items"), list)
            or not isinstance(page.get("has_more"), bool)
        ):
            raise DataFetchError("fuyao stock news returned an invalid page")
        return page

    def _news_list(self, url: str, params: dict, label: str) -> dict:
        if not self.is_enabled():
            raise DataFetchError(f"fuyao disabled by {self.enabled_env_var()}=false")
        data = self._request(url, params, label)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise DataFetchError(f"fuyao {label} returned an invalid page")
        if any(not isinstance(item, dict) for item in data["items"]):
            raise DataFetchError(f"fuyao {label} returned an invalid item")
        return data

    def fetch_flash_news(self, limit: int = 50) -> list[dict]:
        """Return the latest unique flash items across all six public columns."""
        try:
            limit = min(int(limit), 200)
        except (TypeError, ValueError):
            raise DataFetchError("fuyao flash news limit must be an integer") from None
        if limit < 1:
            raise DataFetchError("fuyao flash news limit must be positive")

        # Unread columns go first. After that, advance whichever column can
        # still contribute the newest unseen item, using its last timestamp.
        pending = dict.fromkeys(_FLASH_TAGS, ("0", math.inf))
        seen_cursors: dict[int, set[str]] = {tag: {"0"} for tag in _FLASH_TAGS}
        by_id: dict[str, tuple[int, dict]] = {}
        for _ in range(_MAX_NEWS_PAGES):
            tag = max(pending, key=lambda tag: pending[tag][1])
            cursor, boundary = pending[tag]
            data = self._news_list(_FLASH_URL, {"tag_id": tag, "seq": cursor}, "flash news")
            if not data["items"]:
                del pending[tag]
            else:
                for item in data["items"]:
                    timestamp = item.get("create_time_ms")
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or not item_id:
                        raise DataFetchError("fuyao flash news returned an invalid ID")
                    if type(timestamp) is not int or timestamp > boundary:
                        raise DataFetchError("fuyao flash news returned an invalid timestamp order")
                    boundary = timestamp
                    previous = by_id.get(item_id)
                    if previous is None or timestamp > previous[0]:
                        by_id[item_id] = timestamp, _flash_article(item, timestamp)

                next_cursor = data["items"][-1].get("seq")
                if (
                    not isinstance(next_cursor, str)
                    or not re.fullmatch(r"[0-9]+", next_cursor)
                    or next_cursor in seen_cursors[tag]
                ):
                    raise DataFetchError("fuyao flash news pagination cursor did not advance")
                seen_cursors[tag].add(next_cursor)
                pending[tag] = next_cursor, boundary

            newest = sorted(by_id.values(), key=lambda entry: entry[0], reverse=True)[:limit]
            if not pending or (
                len(newest) == limit and all(t <= newest[-1][0] for _, t in pending.values())
            ):
                return [article for _, article in newest]
        raise DataFetchError("fuyao flash news exceeded the page limit")

    def get_announcements(self, code: str, page_size: int = 30) -> list[dict]:
        """Return up to page_size unique notices in upstream order."""
        try:
            thscode = _stock_thscode(code)
        except ValueError:
            return []
        try:
            page_size = max(1, min(int(page_size), 100))
        except (TypeError, ValueError):
            page_size = 30

        cursor = "0"
        seen_cursors: set[str] = set()
        by_seq: dict[str, dict] = {}
        for _ in range(_MAX_NEWS_PAGES):
            seen_cursors.add(cursor)
            data = self._news_list(
                _NOTICE_URL,
                {"thscode": thscode, "classify": "all", "ctime": cursor, "limit": page_size},
                "announcements",
            )
            if not data["items"]:
                return list(by_seq.values())
            for item in data["items"]:
                seq = item.get("seq")
                if not isinstance(seq, str) or not seq:
                    raise DataFetchError("fuyao announcements returned an invalid sequence")
                if seq in by_seq:
                    continue
                title, url = _article_fields(item, "pc_url")
                notice_type, published = item.get("type"), item.get("date")
                by_seq[seq] = {
                    "title": title,
                    "type": notice_type if isinstance(notice_type, str) else "",
                    "date": published if isinstance(published, str) else "",
                    "url": url,
                    "raw_url": "",
                }
                if len(by_seq) == page_size:
                    return list(by_seq.values())
            cursor = data.get("next_ctime")
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen_cursors:
                raise DataFetchError("fuyao announcements pagination cursor did not advance")
        raise DataFetchError("fuyao announcements exceeded the page limit")

    def get_stock_news(self, stock_code: str, limit: int = 20) -> list[dict]:
        """Return up to limit unique items in upstream order, or raise on a failed page."""
        if not self.is_available():
            raise DataFetchError("FUYAO_TOKEN is not set")
        code = normalize_stock_code(stock_code)
        exchange = code_to_exchange(code)
        if exchange is None:
            return []
        thscode = f"{code}.{exchange}"
        try:
            limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            limit = 20

        offset = "first"
        seen_offsets: set[str] = set()
        seen_ids: set[str] = set()
        news: list[dict] = []
        for _ in range(_MAX_NEWS_PAGES):
            seen_offsets.add(offset)
            page = self._fetch_news_page(thscode, offset, limit)
            for item in page["items"]:
                item_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id:
                    raise DataFetchError("fuyao stock news item has an invalid ID")
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                news.append(self._normalize_news_item(item))
                if len(news) == limit:
                    return news
            if not page["has_more"]:
                return news
            offset = page.get("offset")
            if not isinstance(offset, str) or not offset or offset in seen_offsets:
                raise DataFetchError("fuyao stock news pagination cursor did not advance")
        raise DataFetchError("fuyao stock news exceeded the page limit")

    @staticmethod
    def _normalize_news_item(item: dict) -> dict:
        title = item.get("title")
        url = item.get("jump_url")
        publisher = item.get("source")
        summary = item.get("summary")
        if not isinstance(title, str) or not isinstance(url, str):
            raise DataFetchError("fuyao stock news item has an invalid title or URL")

        publish_time = ""
        timestamp_ms = item.get("publish_time_ms")
        if timestamp_ms is not None:
            if type(timestamp_ms) is not int:
                raise DataFetchError("fuyao stock news item has an invalid timestamp")
            try:
                publish_time = datetime.fromtimestamp(timestamp_ms // 1000, SHANGHAI_TZ).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            except (OverflowError, OSError, ValueError):
                raise DataFetchError("fuyao stock news item has an invalid timestamp") from None
        return {
            "title": title,
            "url": url,
            "source_domain": source_domain(url),
            "media_name": publisher if isinstance(publisher, str) else "",
            "publish_time": publish_time,
            "publish_date": publish_time[:10],
            "summary": summary if isinstance(summary, str) else "",
        }
