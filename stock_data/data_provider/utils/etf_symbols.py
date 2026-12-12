"""Normalize ETF identities using exchange declarations from the ETF catalog."""

import re

from ..base import DataFetchError
from .normalize import normalize_stock_code

_ETF_ALIAS = re.compile(r"(?:SH|SZ)?[0-9]{6}|[0-9]{6}\.(?:SH|SS|SZ)")


def parse_etf_symbol(symbol: str) -> tuple[str, str | None]:
    """Return the canonical digits and any exchange explicitly named by the caller."""
    symbol = symbol.strip().upper()
    if not _ETF_ALIAS.fullmatch(symbol):
        raise ValueError("ETF code must be six digits with an optional SH or SZ exchange")
    code = normalize_stock_code(symbol)
    if symbol.startswith(("SH", "SZ")):
        return code, symbol[:2]
    _, _, suffix = symbol.partition(".")
    return code, ("SH" if suffix == "SS" else suffix) or None


def etf_catalog_entry(symbol: object, name: object, exchange: object) -> dict[str, str]:
    if not all(isinstance(value, str) for value in (symbol, name, exchange)):
        raise DataFetchError("ETF catalog returned incomplete identity fields")
    exchange = exchange.strip().upper()
    try:
        code, declared = parse_etf_symbol(symbol)
    except ValueError as exc:
        raise DataFetchError("ETF catalog returned an invalid code") from exc
    if exchange not in ("SH", "SZ") or (declared and declared != exchange) or not name.strip():
        raise DataFetchError("ETF catalog returned an inconsistent identity")
    return {"code": code, "name": name.strip(), "exchange": exchange}
