"""Shared JSON requests and DataFetchError translation for requests-based fetchers."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import requests

_UA_POOL: tuple[str, ...] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
)


def random_ua() -> str:
    """Return a random UA from the pool. Cheap (random.choice on 4 entries)."""
    return random.choice(_UA_POOL)


def _request_json(
    request: Callable[..., requests.Response],
    url: str,
    timeout: int,
    headers: dict | None,
    timeout_action: str,
    **payload: Any,
) -> Any:
    # Local import avoids a circular import during provider initialization.
    from ..base import DataFetchError

    request_headers = {"User-Agent": random_ua()}
    if headers:
        request_headers.update(headers)

    response = None
    try:
        response = request(url, headers=request_headers, timeout=timeout, **payload)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.Timeout as exc:
        raise DataFetchError(f"Timeout {timeout_action} {url}: {exc}") from exc
    except requests.exceptions.HTTPError as exc:
        status = getattr(response, "status_code", "?")
        raise DataFetchError(f"HTTP {status} from {url}: {exc}") from exc
    except requests.exceptions.RequestException as exc:
        raise DataFetchError(f"Request failed for {url}: {exc}") from exc
    except (ValueError, TypeError) as exc:
        raise DataFetchError(f"Invalid JSON from {url}: {exc}") from exc


def json_get(
    url: str,
    params: dict | None = None,
    *,
    timeout: int = 10,
    headers: dict | None = None,
) -> Any:
    """GET a JSON response using optional query parameters."""
    return _request_json(requests.get, url, timeout, headers, "fetching", params=params)


def json_post(
    url: str,
    json_body: Any,
    *,
    timeout: int = 10,
    headers: dict | None = None,
) -> Any:
    """POST a JSON body and return the parsed JSON response."""
    return _request_json(requests.post, url, timeout, headers, "posting to", json=json_body)


__all__ = ["json_get", "json_post", "random_ua"]
