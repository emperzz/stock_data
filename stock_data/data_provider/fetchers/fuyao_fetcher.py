"""Fuyao stock news timeline REST API fetcher."""

import os
from datetime import datetime

import requests

from ..base import BaseFetcher, DataCapability, DataFetchError
from ..utils.market_time import SHANGHAI_TZ
from ..utils.normalize import code_to_exchange, normalize_stock_code
from ..utils.url_helpers import source_domain

_STOCK_NEWS_URL = "https://fuyao.aicubes.cn/api/news/stock/timeline-list"
_MAX_NEWS_PAGES = 100


class FuyaoFetcher(BaseFetcher):
    """Token-backed provider for per-stock news."""

    name = "FuyaoFetcher"
    priority = int(os.getenv("FUYAO_PRIORITY", "7"))
    supported_markets = {"csi"}
    supported_data_types = DataCapability.STOCK_NEWS

    def __init__(self) -> None:
        self._token = os.getenv("FUYAO_TOKEN", "").strip()

    def is_available(self) -> bool:
        return bool(self._token)

    def _subclass_unavailable_reason(self) -> str | None:
        return None if self.is_available() else "FUYAO_TOKEN is not set"

    def _normalize_data(self, df, stock_code):
        raise DataFetchError("FuyaoFetcher does not support historical K-line data")

    def _fetch_news_page(self, thscode: str, offset: str, size: int) -> dict:
        try:
            response = requests.get(
                _STOCK_NEWS_URL,
                params={"thscode": thscode, "offset": offset, "size": size},
                headers={"X-api-key": self._token},
                timeout=10,
                allow_redirects=False,
            )
        except requests.Timeout:
            raise DataFetchError("Fuyao stock news request timed out") from None
        except requests.RequestException:
            raise DataFetchError("Fuyao stock news request failed") from None

        if response.status_code != 200:
            raise DataFetchError(f"Fuyao stock news HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError:
            raise DataFetchError("Fuyao stock news returned invalid JSON") from None
        code = payload.get("code") if isinstance(payload, dict) else None
        if type(code) is not int:
            raise DataFetchError("Fuyao stock news returned an invalid response code")
        if code != 0:
            raise DataFetchError(f"Fuyao stock news business code {code}")

        page = payload.get("data")
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("items"), list)
            or not isinstance(page.get("has_more"), bool)
        ):
            raise DataFetchError("Fuyao stock news returned an invalid page")
        return page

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
                    raise DataFetchError("Fuyao stock news item has an invalid ID")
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
                raise DataFetchError("Fuyao stock news pagination cursor did not advance")
        raise DataFetchError("Fuyao stock news exceeded the page limit")

    @staticmethod
    def _normalize_news_item(item: dict) -> dict:
        title = item.get("title")
        url = item.get("jump_url")
        publisher = item.get("source")
        summary = item.get("summary")
        if not isinstance(title, str) or not isinstance(url, str):
            raise DataFetchError("Fuyao stock news item has an invalid title or URL")

        publish_time = ""
        timestamp_ms = item.get("publish_time_ms")
        if timestamp_ms is not None:
            if type(timestamp_ms) is not int:
                raise DataFetchError("Fuyao stock news item has an invalid timestamp")
            try:
                publish_time = datetime.fromtimestamp(timestamp_ms // 1000, SHANGHAI_TZ).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            except (OverflowError, OSError, ValueError):
                raise DataFetchError("Fuyao stock news item has an invalid timestamp") from None
        return {
            "title": title,
            "url": url,
            "source_domain": source_domain(url),
            "media_name": publisher if isinstance(publisher, str) else "",
            "publish_time": publish_time,
            "publish_date": publish_time[:10],
            "summary": summary if isinstance(summary, str) else "",
        }
