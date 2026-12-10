"""fuyao REST adapter for news, announcements, board prices and board relationships.

Index catalog accepts one tag per call. Constituents use a public .TI code.
Reverse relationships use at most 100 exchange-suffixed stocks per request
and return a separate group for every requested stock, including empty groups.
Flash news combines six public columns, paging each with its last item's seq.
A-share announcements use the full exchange-suffixed code and opaque next_ctime.
"""

import math
import os
import re
from datetime import date, datetime, time, timedelta

import requests

from ..base import BaseFetcher, DataCapability, DataFetchError
from ..persistence import board, trade_calendar
from ..utils.market_time import SHANGHAI_TZ, shanghai_today
from ..utils.normalize import code_to_exchange, normalize_stock_code
from ..utils.url_helpers import source_domain

_STOCK_NEWS_URL = "https://fuyao.aicubes.cn/api/news/stock/timeline-list"
_FLASH_URL = "https://fuyao.aicubes.cn/api/news/flash/list"
_NOTICE_URL = "https://fuyao.aicubes.cn/api/news/notice/list"
_INDEX_URL = "https://fuyao.aicubes.cn/api/a-share-index"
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


def _local_date(timestamp_ms: int) -> date:
    if type(timestamp_ms) is not int:
        raise DataFetchError("fuyao returned an invalid market timestamp")
    try:
        return datetime.fromtimestamp(timestamp_ms // 1000, SHANGHAI_TZ).date()
    except (OverflowError, OSError, ValueError):
        raise DataFetchError("fuyao returned an invalid market timestamp") from None


def _number(item: dict, field: str) -> int | float:
    value = item.get(field)
    if type(value) not in (int, float) or not math.isfinite(value):
        raise DataFetchError(f"fuyao returned invalid {field}")
    if field.endswith("_price") and value <= 0:
        raise DataFetchError(f"fuyao returned nonpositive {field}")
    if field in ("volume", "turnover") and value < 0:
        raise DataFetchError(f"fuyao returned negative {field}")
    return value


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
    """Token-backed provider for news, announcements and THS board data."""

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
    )

    def __init__(self) -> None:
        self._token = os.getenv("FUYAO_TOKEN", "").strip()

    def is_available(self) -> bool:
        return bool(self._token)

    def _subclass_unavailable_reason(self) -> str | None:
        return None if self.is_available() else "FUYAO_TOKEN is not set"

    def _normalize_data(self, df, stock_code):
        raise DataFetchError("FuyaoFetcher does not support historical K-line data")

    def _request(self, url: str, params: dict, label: str):
        if not self.is_available():
            raise DataFetchError("FUYAO_TOKEN is not set")
        try:
            response = requests.get(
                url,
                params=params,
                headers={"X-api-key": self._token},
                timeout=10,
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
        if code != 0:
            raise DataFetchError(f"fuyao {label} business code {code}")

        return payload.get("data")

    def _index_data(self, path: str, params: dict, label: str) -> dict:
        data = self._request(f"{_INDEX_URL}/{path}", params, f"board {label}")
        if not isinstance(data, dict) or not isinstance(data.get("item"), list):
            raise DataFetchError(f"fuyao board {label} returned invalid data")
        return data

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
        try:
            oldest = today.replace(year=today.year - 5)
        except ValueError:  # February 29 in the query year
            oldest = today.replace(year=today.year - 5, day=28)
        if (
            not oldest <= start <= end <= today
            or board.get_mapped_ths_board_name(board_code) is None
        ):
            return []
        thscode = f"{board_code}.TI"
        start_at = datetime.combine(start, time.min, SHANGHAI_TZ)
        next_day = datetime.combine(end + timedelta(days=1), time.min, SHANGHAI_TZ)
        data = self._index_data(
            "prices/historical",
            {
                "thscode": thscode,
                "interval": "1d",
                "start": int(start_at.timestamp()) * 1000,
                "end": int(next_day.timestamp()) * 1000 - 1,
            },
            "historical",
        )
        if data.get("thscode", thscode) != thscode or data.get("interval", "1d") != "1d":
            raise DataFetchError("fuyao returned a different series")
        rows = {}
        for item in data["item"]:
            day = _local_date(item.get("date_ms") if isinstance(item, dict) else None)
            if not start <= day <= end:
                continue
            key = day.isoformat()
            if key in rows:
                raise DataFetchError("fuyao returned duplicate daily bars")
            rows[key] = {
                "date": key,
                "frequency": "d",
                "open": _number(item, "open_price"),
                "high": _number(item, "high_price"),
                "low": _number(item, "low_price"),
                "close": _number(item, "close_price"),
                "volume": _number(item, "volume"),
                "amount": _number(item, "turnover"),
            }
        if not rows:
            return []
        sessions = trade_calendar.cached_trade_dates_in_range(start.isoformat(), end.isoformat())
        if not sessions.issubset(rows):
            raise DataFetchError("fuyao daily bars omit a cached trading session")
        return [rows[key] for key in sorted(rows)]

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
