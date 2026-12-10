"""Board endpoints (concept / industry / index / special) + ZT/DT/ZBGC pools.

``source`` query parameter is REQUIRED and selects the fetcher:
- ``ths``: ThsFetcher primary, ZzshareFetcher for platecode backfill
  (internal merge, public surface tagged source='ths').
- ``eastmoney``: EastMoneyFetcher (akshare EM backend). Supports
  concept + industry only — no index/special classification upstream.
- ``zhitu``: ZhituFetcher (zhituapi.com).

Each source has its own board classification system; failover between
sources is intentionally not supported (different code systems).
"""

import logging
from datetime import date as date_cls
from datetime import datetime
from typing import Literal

from fastapi import HTTPException, Path, Query

from ...data_provider.base import DataFetchError
from ...data_provider.constants import BOARD_KLINE_DEFAULT_DAYS_BY_FREQ
from ...data_provider.core.types import safe_float, safe_int
from ...data_provider.persistence import board as stock_board_cache
from ...data_provider.persistence import trade_calendar
from .._helpers import stock_boards
from ..cache import (
    cache_endpoint,
    cached_lookup,
    cached_store,
    get_board_news_cache,
    get_board_surges_cache,
    get_pools_cache,
    get_reasons_cache,
    is_cache_enabled,
    make_board_news_cache_key,
    make_board_surges_cache_key,
    make_pools_cache_key,
    make_reasons_cache_key,
)
from ..endpoint_meta import endpoint_meta
from ..schemas import (
    BoardInfo,
    BoardKlineResponse,
    BoardListResponse,
    BoardNewsItem,
    BoardNewsResponse,
    BoardQuoteResponse,
    BoardRelationshipRow,
    BoardRelationshipsRequest,
    BoardRelationshipsResponse,
    BoardStockInfo,
    BoardStocksResponse,
    BoardSurgeItem,
    BoardSurgesResponse,
    ErrorResponse,
    FuyaoBoardCatalogResponse,
    FuyaoBoardConstituentsResponse,
    FuyaoBoardEntry,
    FuyaoBoardTag,
    FuyaoConstituent,
    FuyaoStockMembershipGroup,
    FuyaoStockMembershipsResponse,
    KLineData,
    StockBoardInfo,
    StockBoardsResponse,
    ZTPoolResponse,
    ZTPoolStock,
    ZTReasonResponse,
    ZTReasonStock,
)
from ._router import router
from .errors import map_errors
from .helpers import get_manager

logger = logging.getLogger(__name__)


# Canonical source/type sets — single source of truth in persistence.board
_SOURCES = stock_board_cache.VALID_SOURCES
_TYPES = stock_board_cache.VALID_BOARD_TYPES


def _fuyao_board_entry(row: dict) -> FuyaoBoardEntry:
    return FuyaoBoardEntry(
        code=row["board_code"],
        name=row["name"],
        tag=row["tag"],
        ths_cid=stock_board_cache.match_fuyao_board(row),
    )


@router.get("/boards/fuyao/catalog", response_model=FuyaoBoardCatalogResponse, tags=["boards"])
@endpoint_meta(
    summary="fuyao 板块目录对账",
    markets=["csi"],
    capabilities=["FUYAO_BOARD_CATALOG"],
)
@map_errors
def get_fuyao_board_catalog(tag: FuyaoBoardTag = "cn_concept") -> FuyaoBoardCatalogResponse:
    """Read one catalog tag and report which rows match local THS metadata."""
    rows = get_manager().get_fuyao_board_catalog(tag)
    return FuyaoBoardCatalogResponse(boards=[_fuyao_board_entry(row) for row in rows])


@router.get(
    "/boards/fuyao/{board_code}/stocks",
    response_model=FuyaoBoardConstituentsResponse,
    tags=["boards"],
)
@endpoint_meta(
    summary="fuyao 已映射板块成分股",
    markets=["csi"],
    capabilities=["FUYAO_BOARD_CONSTITUENTS"],
)
@map_errors
def get_fuyao_board_constituents(
    board_code: str = Path(pattern=r"^[0-9]{6}$", description="THS public platecode"),
    board_type: Literal["concept", "industry"] = Query(...),
) -> FuyaoBoardConstituentsResponse:
    """Read constituents for a board whose current fuyao catalog row matches THS."""
    manager = get_manager()
    tag = stock_board_cache.FUYAO_TAG_BY_THS_TYPE[board_type]
    match = next(
        (row for row in manager.get_fuyao_board_catalog(tag) if row["board_code"] == board_code),
        None,
    )
    if match is None or stock_board_cache.match_fuyao_board(match) is None:
        return FuyaoBoardConstituentsResponse(
            board_code=board_code, board_type=board_type, status="unmapped", stocks=[]
        )

    rows = manager.get_fuyao_board_constituents(board_code)
    return FuyaoBoardConstituentsResponse(
        board_code=board_code,
        board_type=board_type,
        status="returned" if rows else "empty",
        stocks=[
            FuyaoConstituent(
                code=row["stock_code"], name=row["stock_name"], exchange=row["exchange"]
            )
            for row in rows
        ],
    )


@router.get(
    "/boards/fuyao/stock-memberships",
    response_model=FuyaoStockMembershipsResponse,
    tags=["boards"],
)
@endpoint_meta(
    summary="fuyao 个股所属板块反查",
    markets=["csi"],
    capabilities=["FUYAO_STOCK_MEMBERSHIPS"],
)
@map_errors
def get_fuyao_stock_memberships(
    stock_codes: str = Query(..., min_length=1, description="Comma-separated A-share symbols"),
    tag: FuyaoBoardTag | None = None,
) -> FuyaoStockMembershipsResponse:
    """Read grouped fuyao memberships and return only rows that match local THS."""
    groups = []
    for group in get_manager().get_fuyao_stock_memberships(stock_codes, tag):
        entries = [_fuyao_board_entry(row) for row in group["boards"]]
        matched = [entry for entry in entries if entry.ths_cid is not None]
        omitted = len(entries) - len(matched)
        groups.append(
            FuyaoStockMembershipGroup(
                stock_code=group["stock_code"],
                status="partial" if omitted else "returned" if matched else "empty",
                omitted_count=omitted,
                boards=matched,
            )
        )
    return FuyaoStockMembershipsResponse(groups=groups)


def _to_board_infos(rows: list[dict]) -> list[BoardInfo]:
    """Map board row dicts to the public ``BoardInfo`` shape.

    The response boundary for ``/boards``: internal rows carry
    ``board_code`` / ``board_type`` (spec §5.1), the public model exposes
    ``code`` / ``type``. Every code path — fresh fetcher rows, cache hits,
    and the all-types fan-out — goes through here, so the two field sets
    cannot drift.
    """
    return [
        BoardInfo(
            code=b["board_code"],
            name=b["name"],
            type=b.get("board_type"),
            price=b.get("price"),
            change_pct=b.get("change_pct"),
            change_amount=b.get("change_amount"),
            volume=b.get("volume"),
            amount=b.get("amount"),
            amount_unit=b.get("amount_unit"),
            turnover_pct=b.get("turnover_rate"),
            total_mv=b.get("total_mv"),
            net_inflow=b.get("net_inflow"),
            up_count=b.get("up_count"),
            down_count=b.get("down_count"),
            leading_stock=b.get("leading_stock"),
            leading_stock_price=b.get("leading_stock_price"),
            leading_stock_pct=b.get("leading_stock_pct"),
        )
        for b in rows
    ]


def _build_board_stock_info(s: dict) -> BoardStockInfo:
    """Map a persistence row to BoardStockInfo."""
    return BoardStockInfo(
        code=s.get("stock_code", ""),
        name=s.get("stock_name", ""),
        price=s.get("price"),
        # 2026-07-30 新增 (4 fields, populated by suffix fillup from
        # /stocks quote cache; THS top-50 rows stay None — THS 14
        # columns don't include them).
        open=s.get("open"),
        high=s.get("high"),
        low=s.get("low"),
        prev_close=s.get("prev_close"),
        change_pct=s.get("change_pct"),
        change_amount=s.get("change_amount"),
        volume=s.get("volume"),
        amount=s.get("amount"),
        turnover_pct=s.get("turnover_rate"),
        # 2026-07-13 新增投影 (THS 14 列 6 字段)
        change_speed=s.get("change_speed"),
        volume_ratio=s.get("volume_ratio"),
        # 2026-07-30: amplitude → amplitude_pct (BoardStockInfo field rename).
        # Fetcher dicts still use upstream key "amplitude" (THS column 9,
        # or helper-computed by _project_unified_quote_to_dict). Read the
        # upstream key; write into the renamed model field.
        amplitude_pct=s.get("amplitude"),
        free_float_shares=s.get("free_float_shares"),
        float_market_cap=s.get("float_market_cap"),
        pe_ratio=s.get("pe_ratio"),
    )


def _resolve_source(source: str) -> str:
    """Validate the source name; raise HTTPException(400) on invalid.

    No aliasing: ``source=ths`` is now served directly by ThsFetcher
    (added 2026-07-08). The historical ``ths → zzshare`` alias that
    existed when ThsFetcher had no forward board listing has been
    removed; each source label is now a first-class citizen on this
    endpoint. zzshare remains a valid label too (ZzshareFetcher still
    owns its own upstream path).
    """
    if source not in _SOURCES:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_source",
                "message": f"Unknown source '{source}'. Valid sources: {sorted(_SOURCES)}",
            },
        )
    return source


# ──────────────────────────────────────────────────────────────────────────
# board-history source routing — aliases ``zzshare`` → ``ths``.
# Different from `_resolve_source` (board-list endpoints): THS as a
# board K-line source routes to ThsFetcher (different code system,
# different upstream from zzshare's plates_list). The board-list
# endpoint also accepts `source=ths` directly (no alias) as of
# 2026-07-08, since ThsFetcher now has a forward board listing.
# Only the board-history route still aliases `zzshare → ths`,
# because zzshare's `plate_kline` upstream only supports 883957
# 同花顺全A and therefore ZzshareFetcher has no K-line
# implementation. Both `source=zzshare` and `source=ths` are served
# by ThsFetcher here, preserving backward compat for existing
# callers.
# ──────────────────────────────────────────────────────────────────────────
_BOARD_HISTORY_VALID_SOURCES: tuple[str, ...] = ("ths", "eastmoney")


def _resolve_board_history_source(source: str) -> str:
    """Validate `source` for the board-history route. No aliasing.

    zzshare's ``plate_kline`` upstream only supports 883957 (同花顺全A); all
    concept / industry / special codes return empty. ZzshareFetcher therefore
    has no `get_board_history` implementation, so ``?source=zzshare`` is a
    400 — it must NOT be aliased to ``ths``, which would silently serve one
    source's data under another source's label (spec §2 D2).

    Raises HTTPException(400) on invalid source. The set of valid sources
    is intentionally narrower than `_SOURCES` (board-list): THS is exposed
    here because ThsFetcher has a board K-line implementation, and EastMoney
    is exposed because EastMoneyFetcher has a multi-frequency implementation.
    Zhitu does not expose a board K-line endpoint and is therefore excluded.
    """
    if source not in _BOARD_HISTORY_VALID_SOURCES:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_source",
                "message": (
                    f"Unknown source '{source}'. "
                    f"Valid sources: {list(_BOARD_HISTORY_VALID_SOURCES)}"
                ),
            },
        )
    return source


# ──────────────────────────────────────────────────────────────────────────
# board-stocks source validation — `zzshare` is no longer a valid label here.
# zzshare is not (yet) a first-class source on /boards/{code}/stocks: the
# Literal in get_board_stocks restricts to ("ths", "eastmoney", "zhitu"), so
# the route returns 422 before _resolve_source runs. It is no longer invoked
# internally either — the cross-source include_quote fallback was deleted
# 2026-09-11 (spec §2 D2).
# ──────────────────────────────────────────────────────────────────────────


# Inclusive day-count cap for board-history queries. Mirrors
# ``EastMoneyFetcher.get_board_history``'s hard lmt=800 ceiling —
# past that, push2his auto-escalates klt from daily→weekly→monthly.
# When start_date..end_date exceeds this, the fetcher would silently
# return only the 800 most-recent bars (post-fetch date filter
# trims the older half of the requested range), so we fail fast at
# the route layer with a clear 400 + pagination guidance instead.
_MAX_BOARD_HISTORY_DAYS = 800


def _validate_board_history_date_range(
    start_date: str | None,
    end_date: str | None,
) -> None:
    """Cap start_date..end_date at ``_MAX_BOARD_HISTORY_DAYS``.

    Raises:
        HTTPException(400): inclusive day count exceeds the cap.
            Malformed or reversed date bounds are deferred to the
            fetcher (which raises ``ValueError`` → 400 via
            ``@map_errors``); this helper only checks the width.
    """
    if not (start_date and end_date):
        return
    try:
        s = datetime.strptime(start_date, "%Y-%m-%d").date()
        e = datetime.strptime(end_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return  # malformed dates are the fetcher's problem (ValueError → 400)
    if s > e:
        return  # reversed dates are the fetcher's problem
    width = (e - s).days + 1
    if width > _MAX_BOARD_HISTORY_DAYS:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "date_range_too_wide",
                "message": (
                    f"Date range width ({width} days) exceeds the "
                    f"{_MAX_BOARD_HISTORY_DAYS}-day cap (mirrors push2his "
                    f"lmt=800). Narrow the range or paginate."
                ),
            },
        )


def _resolve_type(board_type: str) -> str:
    """Validate type parameter."""
    if board_type not in _TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_type",
                "message": f"Unknown type '{board_type}'. Valid types: {sorted(_TYPES)}",
            },
        )
    return board_type


def _resolve_type_optional(board_type: str | None) -> str | None:
    """Validate type parameter when provided; allow ``None`` (means: all types)."""
    if board_type is None:
        return None
    return _resolve_type(board_type)


def _parse_stock_boards_source_csv(raw: str | None) -> list[str]:
    """Parse ?source= for /stocks/{code}/boards. No aliasing.

    ``zzshare`` is a first-class label here (spec §2 D1). It used to be
    aliased to ``ths`` on the grounds that "zzshare has no reverse-lookup
    upstream" — true, but the alias meant every entry came back labelled
    ``source='ths'``, and the 115k zzshare membership rows were unreachable
    through the very label that names them.

    Omitting ``?source=`` now aggregates EVERY source in ``VALID_SOURCES``
    (4), so zzshare's membership is included by default (spec §13 #7).

    Args:
        raw: User-supplied ?source= value (may be None or comma-separated).

    Returns:
        List of source names in user-requested order, deduplicated.

    Raises:
        HTTPException(400): any source is not in the valid set. Error detail
            lists the valid sources.
    """
    valid_set = stock_board_cache.VALID_SOURCES
    if not raw:
        return list(valid_set)
    out: list[str] = []
    for s in raw.split(","):
        s = s.strip()
        if not s:
            continue
        if s not in valid_set:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_source",
                    "message": (
                        f"Unknown stock-boards source {s!r}. "
                        f"Valid sources: {list(valid_set)}"
                    ),
                },
            )
        if s not in out:
            out.append(s)
    return out


@router.get(
    "/boards",
    response_model=BoardListResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid source/type/subtype"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块清单 (ths/eastmoney/zhitu; ths 内部合并 zzshare 补 platecode) — ?source=zzshare 已下线",
    markets=["csi"],
    capabilities=["STOCK_BOARD"],
)
@map_errors
def list_boards(
    type: Literal["concept", "industry", "index", "special"] | None = Query(
        None,
        description=(
            "Board type. Omit to return all types "
            "(concept / industry / index / special) for the given source."
        ),
    ),
    source: Literal["ths", "zzshare", "eastmoney", "zhitu"] = Query(
        ..., description="Data source (REQUIRED). 'zzshare' was unified under 'ths' on 2026-07-08."
    ),
    subtype: str | None = Query(
        None,
        description=(
            "Source-specific subtype. Validated per (source, type) pair. "
            "Omit to return all subtypes for the type. "
            "When ``type`` is also omitted, ``subtype`` is ignored (no type to validate against)."
        ),
    ),
    include_quote: bool = Query(False, description="Include realtime quote fields"),
    sort_by: Literal["change_pct", "volume", "amount", "price"] | None = Query(
        None, description="Sort by field (requires include_quote=true)"
    ),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort order"),
    limit: int | None = Query(None, ge=1, le=500, description="Max number of items (default: all)"),
    refresh: bool = Query(False, description="Force fetch latest from upstream"),
) -> BoardListResponse:
    """Get list of concept / industry / index / special boards.

    When ``type`` is omitted, the response contains boards of every type
    supported by the source. Subtypes are filtered per-type internally; if
    the caller also passes ``subtype``, the validation requires a ``type``
    (subtype is source×type-scoped) — the request is rejected with 400.
    """
    source = _resolve_source(source)
    _resolve_type_optional(type)

    # subtype without type is ambiguous (each type has its own subtype set).
    if type is None and subtype is not None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_combination",
                "message": (
                    "subtype requires a 'type' filter (subtype is scoped per "
                    "type). Either provide type= or omit subtype=."
                ),
            },
        )

    # subtype validation — early failure before manager invocation
    if type is not None:
        # Reject unsupported source×type pairs with 400 (e.g. zzshare no
        # longer exposes type=special — folded into concept on 2026-07-07).
        # Without this, the fetcher would silently return [].
        stock_board_cache._validate_type_for_source(source, type)
        stock_board_cache._validate_subtype(source, type, subtype)

    # sort_by requires include_quote (the sort fields are quote fields)
    if sort_by is not None and not include_quote:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_combination",
                "message": "sort_by requires include_quote=true",
            },
        )

    manager = get_manager()

    # Route through the persistence layer so cache hits return origin="persistence"
    # (per CLAUDE.md source-tracking matrix). The persistence module owns the
    # "first call of day / refresh flag / include_quote flag" policy and only
    # delegates to manager.get_all_boards when an upstream call is actually
    # needed. sort_by / limit are still applied here in the route layer so
    # both cache-hit and cache-miss paths share a single post-processing step.
    try:
        boards, origin = stock_board_cache.get_board_list(
            board_type=type,
            source=source,
            refresh=refresh,
            include_quote=include_quote,
            subtype=subtype,
            manager=manager,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"error": "invalid_request", "message": str(e)}
        ) from e

    # Sort
    if sort_by is not None:
        boards = sorted(
            boards,
            key=lambda b: b.get(sort_by) or 0,
            reverse=(sort_order == "desc"),
        )

    # Truncate
    if limit is not None:
        boards = boards[:limit]

    return BoardListResponse(source=origin, data=_to_board_infos(boards))


@router.get(
    "/boards/{board_code}/stocks",
    response_model=BoardStocksResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid source"},
        404: {"model": ErrorResponse, "description": "Board not found"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块成分股 (ths/eastmoney/zhitu; ?source=zzshare 已下线; source=ths&include_quote=false 内部可能走 ZZSHARE primary + THS fallback, 通过 effective_source 字段暴露实际服务 fetcher)",
    markets=["csi"],
    capabilities=["STOCK_BOARD"],
    fetcher_method="get_board_stocks",
)
@map_errors
def get_board_stocks(
    board_code: str = Path(max_length=30, description="Board code"),
    source: Literal["ths", "zzshare", "eastmoney", "zhitu"] = Query(
        ...,
        description=(
            "Data source (REQUIRED). 'zzshare' was unified under 'ths' "
            "on 2026-07-08. Source-routing with one cross-source "
            "fallback: for `source='ths'&include_quote=False` the server "
            "may invoke ZZSHARE first and fall back to THS on empty / "
            "upstream error. The actual fetcher that served the request "
            "is exposed via `BoardStocksResponse.effective_source` — "
            "compare against this `query_source` to detect fallback. "
            "For `source='eastmoney'|'zhitu'` or when `include_quote=True`, "
            "the chosen fetcher is the only one invoked and failures "
            "propagate as 5xx."
        ),
    ),
    include_quote: bool = Query(False, description="Include realtime quote data"),
    refresh: bool = Query(False, description="Force fetch latest from upstream"),
    sort_by: Literal[
        "change_pct",
        "price",
        "turnover_pct",
        "volume_ratio",
        "amplitude",
        "change_amount",
        "change_speed",
        "amount",
        "pe_ratio",
        "float_market_cap",
        "free_float_shares",
    ]
    | None = Query(
        None,
        description=(
            "Sort by field. ONLY effective when include_quote=true. "
            "Defaults to 'change_pct desc' (THS upstream default). "
            "Field code mapping: change_pct=199112, price=10, "
            "turnover_pct=1968584, volume_ratio=1771976, amplitude=526792, "
            "change_amount=264648, change_speed=48, amount=19, "
            "pe_ratio=2034120, float_market_cap=3475914, free_float_shares=407."
        ),
    ),
    sort_order: Literal["asc", "desc"] = Query(
        "desc",
        description="Sort direction. ONLY effective when include_quote=true.",
    ),
    top_n: int = Query(
        50,
        ge=1,
        le=800,
        description=(
            "Max rows to return (default 50). With include_quote=true the "
            "value also selects the tier: <=50 uses the THS AJAX endpoint "
            "(18/18 quote fields, hard-capped at 50 rows by upstream), "
            ">50 switches to the THS F10 full-membership page, where "
            "change_speed / free_float_shares / float_market_cap are always "
            "null (that tier has no such columns). quote_truncated=true "
            "means the result may have been cut off at top_n."
        ),
    ),
) -> BoardStocksResponse:
    """Get stocks belonging to a board.

    Quote fields (price / change_pct / change_amount / volume / amount /
    turnover_pct) come from the upstream fetcher. THS populates them by
    default; eastmoney requires ``?include_quote=true``. Zzshare and
    Zhitu do not emit quote fields at all. When quote data is unavailable,
    affected fields are null in the response — not omitted.
    """
    try:
        source = stock_board_cache.normalize_board_stocks_source(source)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_source", "message": str(e)},
        ) from e

    # Cross-validation: sort_by / sort_order / top_n require
    # (a) source == 'ths' and (b) include_quote == True.
    # Mirrors sibling /boards UX (api/routes/boards.py:327-335) and
    # avoids eastmoney/zhitu TypeError→5xx due to fixed signatures.
    if sort_by is not None or top_n != 50 or sort_order != "desc":
        if source != "ths":
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_combination",
                    "message": (
                        "sort_by / sort_order / top_n are only supported "
                        f"with source='ths'. Got source={source!r}."
                    ),
                },
            )
        if not include_quote:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_combination",
                    "message": (
                        "sort_by / sort_order / top_n require include_quote=true. "
                        "These parameters drive upstream quote fetching; "
                        "without quotes the sort has no defined ordering."
                    ),
                },
            )

    manager = get_manager()
    try:
        # Route through the persistence layer so cache hits return
        # origin="persistence" (per CLAUDE.md source-tracking matrix).
        # refresh=true now actually forces an upstream refresh instead of
        # being silently dropped. ``source`` is plumbed straight through and
        # strictly routed: no cross-source fallback exists any more
        # (spec §2 D2), so ``effective_source`` always equals ``query_source``
        # and only ever distinguishes legs *within* one source
        # (THS AJAX <=50 vs F10 >50).
        stocks, origin, effective_source, reason, quote_truncated, total_in_board = (
            stock_board_cache.get_board_stocks(
                board_code,
                source=source,
                refresh=refresh,
                include_quote=include_quote,
                manager=manager,
                sort_by=sort_by,
                sort_order=sort_order,
                top_n=top_n,
            )
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"error": "invalid_request", "message": str(e)}
        ) from e

    if not stocks:
        # F2 (2026-07-10): when the persistence helper reports
        # reason="cid_unresolved", the THS cid-index cache missed for
        # this board_code. The board may genuinely exist upstream;
        # a force-refresh can warm the index. Return 422 (not 404) so
        # clients can distinguish "board doesn't exist" from
        # "configuration missing" — the latter is fixable by an
        # operator, the former is a hard 404.
        if reason == "cid_unresolved":
            logger.warning(
                f"[boards] /boards/{board_code}/stocks: THS cid not in "
                f"cache; source={source}; returning 422 cid_unresolved"
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "cid_unresolved",
                    "message": (
                        f"THS concept cid for platecode {board_code!r} "
                        f"is not in the local cid-index cache. Pass "
                        f"?refresh=true to force a cid resolution, or "
                        f"check that the board_code is a valid THS "
                        f"concept/industry platecode."
                    ),
                },
            )
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": f"No stocks found for board {board_code}"},
        )

    # Best-effort board name resolution. Delegates to persistence.board's
    # helper which encapsulates the cache-first + fetcher-fallback pattern
    # (review 2026-07-06 finding #10, CLAUDE.md Persistence-Only Routing).
    # The helper swallows DataFetchError / ValueError / AttributeError
    # internally; on any failure it returns None and we fall back to the
    # bare board_code as the name.
    board_name = (
        stock_board_cache.get_board_name_with_fallback(board_code, source, manager=manager)
        or board_code
    )

    stock_list = [_build_board_stock_info(s) for s in stocks]

    # Fetch the board quote separately from member quotes. Only the THS
    # namespace currently supports it. The Manager reports the serving provider.
    quote_source: str | None = None
    quote_error: str | None = None
    quote_data: dict | None = None
    cached_type: str | None = None

    if include_quote:
        # Pre-check: does the user's chosen fetcher implement
        # get_board_realtime? Uses the new manager.get_fetcher() public
        # API (B2) + hasattr probe. Avoids hitting the fetcher just to
        # catch AttributeError.
        try:
            quote_fetcher = manager.get_fetcher(source)
        except ValueError as e:
            # Unknown source — should be unreachable because the route's
            # Literal already 422'd, but defensive.
            quote_error = f"unsupported: {e}"
        else:
            if not hasattr(quote_fetcher, "get_board_realtime"):
                quote_error = "unsupported"
            else:
                # Resolve board_type from the cache (C2). The cache is
                # the source of truth — fetcher's internal fallback is
                # reserved for callers that bypass the route (e.g. Stage 2
                # fetcher-test). On cache miss, surface a clear error.
                cached_metadata = stock_board_cache.get_board_metadata(board_code, "ths")
                if cached_metadata and cached_metadata.get("board_type"):
                    cached_type = cached_metadata["board_type"]
                    try:
                        quote_data, quote_source = manager.get_board_realtime(
                            board_code,
                            source=source,
                            board_type=cached_type,
                        )
                    except DataFetchError as e:
                        quote_error = f"upstream_failed: {e}"
                        logger.warning(
                            f"[boards] realtime quote upstream failed for "
                            f"board {board_code} (source={source}): {e}"
                        )
                    except ValueError as e:
                        # manager.get_board_realtime can raise ValueError
                        # when the fetcher does not implement the method
                        # (B1: pre-check in _with_source). This is a
                        # belt-and-suspenders path — the hasattr check
                        # above should already have caught it.
                        quote_error = f"unsupported: {e}"
                else:
                    quote_error = "board_type_unresolved"

    # Build BoardInfo once (D2). Quote fields are merged on success only.
    board_info_kwargs: dict = {"code": board_code, "name": board_name}
    if cached_type is not None:
        board_info_kwargs["type"] = cached_type
    if quote_data is not None:
        board_info_kwargs.update(
            {
                "price": quote_data.get("price"),
                "change_pct": quote_data.get("change_pct"),
                "change_amount": quote_data.get("change_amount"),
                "volume": quote_data.get("volume"),
                "amount": quote_data.get("amount"),
                "net_inflow": quote_data.get("net_inflow"),
                "up_count": quote_data.get("up_count"),
                "down_count": quote_data.get("down_count"),
            }
        )
    board_info = BoardInfo(**board_info_kwargs)

    return BoardStocksResponse(
        board=board_info,
        stocks=stock_list,
        query_source=source,
        data_source=origin,
        effective_source=effective_source,
        quote_source=quote_source,
        quote_error=quote_error,
        # 2026-07-13 新增 echo — only populate when sort/top_n was
        # explicitly requested, so the response shape stays the same
        # for default requests (mirrors /boards sibling UX contract).
        quote_truncated=quote_truncated,
        quote_top_n=top_n if (sort_by is not None or sort_order != "desc" or top_n != 50) else None,
        quote_sort_by=sort_by,
        quote_sort_order=sort_order
        if (sort_by is not None or sort_order != "desc" or top_n != 50)
        else None,
        quote_total_in_board=total_in_board
        if (sort_by is not None or sort_order != "desc" or top_n != 50) and total_in_board > 0
        else None,
    )


@router.get(
    "/boards/{board_code}/quote",
    response_model=BoardQuoteResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid source"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块实时行情（同花顺完整行情优先，fuyao 基础行情兜底）。",
    markets=["csi"],
    capabilities=["STOCK_BOARD", "THS_BOARD_SNAPSHOT"],
    fetcher_method="get_board_realtime",
)
@map_errors
def get_board_quote(
    board_code: str = Path(max_length=30, description="Board platecode (e.g. 885595)"),
) -> BoardQuoteResponse:
    """Get the THS board quote, with a basic fuyao fallback for mapped boards.

    board_type is sourced from the stock_board cache (single source of
    truth). On cache miss / missing type the route returns 422 with a
    clear ``board_type_unresolved`` error — the fetcher's own fallback
    is reserved for callers that bypass this layer (e.g. /control/fetcher-test).
    """
    manager = get_manager()
    # Look up board_type from the cache; the fetcher trusts the caller's
    # classification (post-2026-07-10: no more "881" magic string). The
    # cache is keyed on (code, source='ths') post-2026-07-20 schema
    # rename (was platecode OR code in the pre-rename schema) — see
    # stock_board_cache.get_board_metadata.
    metadata = stock_board_cache.get_board_metadata(board_code, "ths")
    board_type = metadata.get("board_type") if metadata else None
    if not board_type:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "board_type_unresolved",
                "message": (
                    f"Cannot determine board type for platecode={board_code!r}. "
                    f"The stock_board cache has no row (or no ``type`` column "
                    f"value) for this code. Run the board-list refresh to "
                    f"populate the cache, or pass a valid board_code."
                ),
                "board_code": board_code,
            },
        )
    quote, origin = manager.get_board_realtime(board_code, source="ths", board_type=board_type)
    # THS upstream emits amount in 亿元 (per ths_fetcher.py:1375, 2151); BoardQuoteResponse
    # schema is 元-aligned with the rest of the API surface, so ×1e8 here.
    raw_amount = quote.get("amount")
    return BoardQuoteResponse(
        code=quote.get("board_code") or board_code,
        board_name=quote.get("board_name", ""),
        source=origin,
        price=quote.get("price"),
        change_pct=quote.get("change_pct"),
        change_amount=quote.get("change_amount"),
        open=quote.get("open"),
        high=quote.get("high"),
        low=quote.get("low"),
        prev_close=quote.get("prev_close"),
        volume=quote.get("volume"),
        amount=round(raw_amount * 1e8, 2) if raw_amount is not None else None,
        net_inflow=quote.get("net_inflow"),
        up_count=quote.get("up_count"),
        down_count=quote.get("down_count"),
        rank=quote.get("rank"),
    )


@router.get(
    "/stocks/{stock_code}/boards",
    response_model=StockBoardsResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid source/type/subtype"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="股票所属板块 (ths/eastmoney/zhitu; source=zzshare alias → ths)",
    markets=["csi"],
    capabilities=["STOCK_BOARD"],
    fetcher_method="get_stock_boards",
)
@map_errors
def get_stock_boards(
    stock_code: str = Path(max_length=20, description="Stock code (e.g. 000001)"),
    source: str | None = Query(
        None,
        description=(
            "Comma-separated sources (e.g. 'ths,eastmoney,zhitu'). "
            "'zzshare' is accepted as alias for 'ths' (THS upstream is shared). "
            "Omit for all valid sources."
        ),
    ),
    type: Literal["concept", "industry", "index", "special"] | None = Query(
        None, description="Filter by board type"
    ),
    subtype: str | None = Query(None, description="Filter by source-specific subtype"),
) -> StockBoardsResponse:
    """Get boards a stock belongs to.

    Unified endpoint: single source or multi-source aggregation in one call.
    Reads from stock_board_membership; cold data surfaces in cold_sources.
    Background backfill keeps the THS membership cache warm (env var
    BOARD_BACKFILL_ON_STARTUP=true).

    Per-board quote envelope (change_pct / up_count / down_count /
    limit_up_count / limit_down_count / explain / relevance) is
    live-enriched from ``ThsFetcher.get_stock_boards`` whenever
    ``ths`` is in the requested source list. The fetcher call is
    unconditional for THS requests (even on warm persistence cache) so
    the user always sees fresh quote data:

    - Warm cache: 5 legacy fields from persistence + 7 enrichment fields
      from the live fetcher (60s in-process TTLCache bounds upstream
      QPS, see ``fetch_stock_boards_quote_enrichment`` at
      ``api/_helpers/stock_boards.py``).
    - Cold cache (persistence has no rows for the requested stock,
      typically first query after startup or for a stock backfill
      didn't cover): the live fetcher's full result IS the response
      data — the persistence cache is not written back (per design
      decision 2026-08-30, since the fetcher fires on every THS
      request anyway and writeback would be redundant overhead).

    Other sources (eastmoney / zhitu) do NOT trigger THS fetcher calls
    — enrichment is gated on ``"ths" in normalized_sources``. They
    surface new fields as ``None``.

    Stale-cache semantics (I3 review): the persistence layer is the
    authoritative source for *board membership* (which boards a stock
    belongs to), updated by the startup backfill. Live enrichment is
    the authoritative source for *per-board quote / 解析 data*, refreshed
    every 60s. When the two diverge — e.g. upstream adds a new concept
    board and backfill hasn't run yet, or upstream drops a board and
    backfill hasn't re-run — the response is constructed as follows:
    a new concept (in enrichment, not persistence) is silently dropped
    (warm-cache path merges by persistence row); a dropped concept (in
    persistence, not enrichment) keeps its row but with None enrichment
    fields (merge misses the code). This is per-design: a full refresh
    requires re-running the backfill (``BOARD_BACKFILL_ON_STARTUP=true``).
    """
    normalized_sources = _parse_stock_boards_source_csv(source)

    # Per-source validation. When ``type`` is given we must check it against
    # every requested source — some sources don't expose the type (e.g.
    # zzshare dropped ``special`` on 2026-07-07), and ``_validate_subtype``
    # returns early when subtype is None so it can't catch that case.
    if type is not None:
        for src in normalized_sources:
            stock_board_cache._validate_type_for_source(src, type)
            if subtype is not None:
                stock_board_cache._validate_subtype(src, type, subtype)

    # Single shared helper — same code path for both single and multi source.
    entries, cold_sources, origin = stock_board_cache.get_stock_memberships(
        stock_code=stock_code,
        sources=normalized_sources,
        type=type,
        subtype=subtype,
        manager=get_manager(),
    )

    # Live enrichment for THS-sourced entries. Only the THS upstream exposes
    # the per-concept quote envelope (price_change_ratio_pct / rise_cnt /
    # fall_cnt / up_down_limit_up_num / explain / weight / leading); the
    # persistence layer's stock_board_membership schema has no slot for
    # them. Best-effort: a fetcher failure degrades to no enrichment (the
    # 5 legacy fields still flow through from the cache), surfaced via
    # WARNING so spikes are visible in logs.
    fetcher_full_result: list[dict] | None = None
    enrichment_by_code: dict[str, dict] = {}
    ths_in_source_list = "ths" in normalized_sources
    if ths_in_source_list:
        fetcher_full_result, enrichment_by_code = stock_boards.fetch_stock_boards_quote_enrichment(
            stock_code, get_manager()
        )

    # Identify the THS subset of persistence entries (if any).
    ths_cached_entries = [e for e in entries if e["source"] == "ths"]
    has_ths_warm_cache = bool(ths_cached_entries)

    # Top-level source field:
    # - multi-source → "merged"
    # - single source → origin from helper (persistence / zhitu / "")
    # - THS cold cache served via enrichment → "ths" (enrichment effectively
    #   acted as the source)
    if not has_ths_warm_cache and ths_in_source_list and fetcher_full_result:
        top_source = "ths"
    elif len(normalized_sources) > 1:
        top_source = "merged"
    else:
        top_source = origin

    # Build the response data list. Three branches:
    #
    # 1. has_ths_warm_cache → merge enrichment fields onto existing entries.
    #    Non-THS persistence entries keep their None enrichment fields.
    # 2. !has_ths_warm_cache && ths_in_source_list && fetcher_full_result
    #    → cold-cache fallback: live fetcher result IS the response data
    #    (no persistence writeback; per design 2026-08-30).
    # 3. !has_ths_warm_cache && !ths_in_source_list → persistence entries
    #    flow through as-is (no enrichment possible since ths wasn't
    #    requested). This is the standard "?source=eastmoney" or
    #    "?source=zhitu" path with their own persistence rows.
    data: list[StockBoardInfo] = []

    # Live fetcher rows indexed by board code. Only used to heal persistence
    # rows whose name/type are write-time placeholders (name == code,
    # board_type == "") — see ``merge_live_board_fields`` for why those rows
    # cannot fix themselves.
    live_by_code = {r.get("board_code"): r for r in (fetcher_full_result or [])}

    if has_ths_warm_cache:
        # Warm-cache path: merge the 7 enrichment fields onto each
        # persistence entry whose source == 'ths'. Non-THS entries
        # keep their None enrichment fields.
        for e in entries:
            base = {
                "code": e["board_code"],
                "name": e["name"],
                "type": e.get("board_type", ""),
                "subtype": e.get("subtype", ""),
                "source": e["source"],
            }
            if e["source"] == "ths":
                base = stock_boards.merge_live_board_fields(
                    base,
                    enrichment_by_code.get(e["board_code"]),
                    live_by_code.get(e["board_code"]),
                )
            data.append(StockBoardInfo(**base))
    elif ths_in_source_list and fetcher_full_result:
        # Cold-cache fallback for THS (no persistence writeback): the live
        # fetcher result IS the THS half of the response. We rely on the
        # fetcher's safe_int / safe_float coercion (in
        # ThsFetcher.get_stock_boards) so the 11 fields per entry are already
        # typed correctly.
        #
        # Non-THS persistence entries still flow through. An earlier revision
        # replaced the WHOLE data list with the THS rows, which silently
        # dropped them: with no ths membership seed (the legacy file is all
        # zzshare data), `?source=` omitted went down this branch for every
        # stock and zzshare's rows vanished from the response entirely —
        # found 2026-09-11 by the acceptance checklist.
        for e in entries:
            if e["source"] == "ths":
                # Superseded by the live result below (and in practice
                # unreachable: any ths entry would have taken branch 1).
                continue
            data.append(
                StockBoardInfo(
                    code=e["board_code"],
                    name=e["name"],
                    type=e.get("board_type", ""),
                    subtype=e.get("subtype", ""),
                    source=e["source"],
                )
            )
        for r in fetcher_full_result:
            data.append(
                StockBoardInfo(
                    code=r.get("board_code", ""),
                    name=r.get("name", ""),
                    type=r.get("board_type", ""),
                    subtype=r.get("subtype", ""),
                    source="ths",
                    change_pct=r.get("change_pct"),
                    up_count=r.get("up_count"),
                    down_count=r.get("down_count"),
                    limit_up_count=r.get("limit_up_count"),
                    limit_down_count=r.get("limit_down_count"),
                    explain=r.get("explain"),
                    relevance=r.get("relevance"),
                )
            )
        # THS was effectively served via enrichment (not persistence),
        # so it should NOT be reported as a cold source. Other cold
        # sources stay in cold_sources as-is.
        cold_sources = [s for s in cold_sources if s != "ths"]
    else:
        # Non-THS source or all-source cold cache with no fetcher data:
        # persistence entries flow through unmodified. Enrichment is
        # either impossible (ths not requested) or unavailable (fetcher
        # exception / empty upstream). New enrichment fields stay None.
        for e in entries:
            data.append(
                StockBoardInfo(
                    code=e["board_code"],
                    name=e["name"],
                    type=e.get("board_type", ""),
                    subtype=e.get("subtype", ""),
                    source=e["source"],
                )
            )

    # Apply type / subtype filters (post-merge, in-memory). The persistence
    # helper already filtered the cache-side entries; enrichment-derived
    # entries are filtered here because they bypassed the helper.
    if type is not None:
        data = [d for d in data if d.type == type]
    if subtype is not None:
        data = [d for d in data if d.subtype == subtype]

    return StockBoardsResponse(
        code=stock_code,
        source=top_source,
        data=data,
        cold_sources=cold_sources,
    )


@router.get(
    "/boards/{board_code}/history",
    response_model=BoardKlineResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid source / frequency"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块 K 线（已映射的同花顺板块近五年日线优先使用 fuyao）。",
    markets=["csi"],
    capabilities=["STOCK_BOARD", "THS_BOARD_DAILY"],
    fetcher_method="get_board_history",
)
@map_errors
def get_board_history(
    board_code: str = Path(
        max_length=30,
        description=(
            "Board code (source-specific). Examples: "
            "eastmoney='BK0996'; "
            "ths concept='885595' (platecode); ths industry='881270'. "
            "`source=zzshare` is accepted as a backward-compat alias for `ths`. "
            "For THS, pass the platecode (885xxx / 881xxx)."
        ),
    ),
    source: str = Query(
        ...,
        description=(
            "Data source. One of: ths, eastmoney. "
            "`source=zzshare` is also accepted and aliased to `ths` "
            "(ZzshareFetcher has no K-line implementation — upstream "
            "`plate_kline` only supports 883957 同花顺全A). "
            "Validated by _resolve_board_history_source (400 on unknown)."
        ),
    ),
    frequency: Literal["d", "w", "m", "1m", "5m", "15m", "30m", "60m"] = Query(
        "d",
        description=(
            "K-line frequency. Both `ths` and `eastmoney` accept the full "
            "8-frequency set (d / w / m / 1m / 5m / 15m / 30m / 60m). "
            "Minute-level frequencies have tighter max-span caps (see "
            "_THS_HXKLINE_MAX_SPAN_DAYS / EastMoney fetcher)."
        ),
    ),
    start_date: str | None = Query(None, description="Start date (YYYY-MM-DD)"),
    end_date: str | None = Query(None, description="End date (YYYY-MM-DD)"),
    days: int | None = Query(
        None,
        ge=1,
        le=800,
        description=(
            "Window width in days. Defaults to a frequency-aware value "
            "(d/w/m/30, 1m=800, 5m/15m/30m/60m=30) sized to fit THS's "
            "per-frequency span caps; pass an explicit value to override. "
            "When `start_date` is also given, it ONLY extends the window "
            "further back — passing `start_date=today` is a no-op (you "
            "still get the default `days`-wide window ending today). "
            "Pass `start_date=2020-01-01` if you want a longer history. "
            "The 800 ceiling mirrors EastMoneyFetcher's hard `lmt` cap. "
            "All minute-level frequencies cap at 800 days to match "
            "upstream's 800-bar per-request ceiling."
        ),
    ),
    board_type: Literal["concept", "industry"] | None = Query(
        None,
        description=(
            "Board classification. Auto-detected from the stock_board cache "
            "when omitted (source='ths' only). Pass explicitly to skip "
            "the cache lookup. Ignored by other sources."
        ),
    ),
) -> BoardKlineResponse:
    """Get historical K-line in the selected board namespace."""
    source = _resolve_board_history_source(source)
    # Cap date range width at 800 days. Without this, a request like
    # `start=2015-01-01&end=2024-12-31` would silently return only the
    # 800 most-recent bars (post-fetch filter trims the older half).
    # Fail fast at the route layer with a clear 400 + pagination
    # guidance — see _validate_board_history_date_range.
    _validate_board_history_date_range(start_date, end_date)
    # Frequency-aware default for `days`: minute-level frequencies have
    # a uniform 800-day cap (matching upstream's 800-bar per-request
    # ceiling); daily/weekly/monthly keep 10y. See
    # BOARD_KLINE_DEFAULT_DAYS_BY_FREQ for the per-frequency table.
    if days is None:
        days = BOARD_KLINE_DEFAULT_DAYS_BY_FREQ.get(frequency, 30)
    manager = get_manager()
    rows, origin = manager.get_board_history(
        board_code,
        source=source,
        frequency=frequency,
        start_date=start_date,
        end_date=end_date,
        days=days,
        board_type=board_type,
    )

    # Reshape manager rows (list[dict]) into KLineData list. Defensive —
    # if a fetcher returns a partial row missing required fields, drop it
    # rather than 500ing.
    #
    # Per-row ``frequency`` tag: the fetcher sets ``row["frequency"]`` on
    # each parsed bar (verified 2026-07-14 for THS; EastMoney tags its
    # own rows too). We fall back to the request's ``frequency`` param
    # for fetchers that don't tag, so every bar carries the timeframe
    # the caller asked for — defense-in-depth against wrong-upstream-
    # segment bugs that would otherwise be invisible at the row level.
    allowed_freqs = {"d", "w", "m", "1m", "5m", "15m", "30m", "60m"}
    kline_data: list[KLineData] = []
    for row in rows or []:
        try:
            row_freq = row.get("frequency")
            if row_freq not in allowed_freqs:
                row_freq = frequency  # fallback to request's frequency
            kline_data.append(
                KLineData(
                    date=str(row.get("date", "")),
                    frequency=row_freq,  # NEW: per-bar frequency tag
                    open=safe_float(row.get("open"), 0.0),
                    high=safe_float(row.get("high"), 0.0),
                    low=safe_float(row.get("low"), 0.0),
                    close=safe_float(row.get("close"), 0.0),
                    volume=safe_int(row.get("volume"), 0),
                    amount=_safe_optional_float(row.get("amount")),
                    change_pct=_safe_optional_float(row.get("pct_chg")),
                )
            )
        except (TypeError, ValueError):
            continue

    # Best-effort board name lookup from the cached board list (no extra
    # upstream call). Empty string when not cached.
    board_name = stock_board_cache.get_board_name(board_code, source) or ""

    return BoardKlineResponse(
        code=board_code,
        board_name=board_name,
        period=frequency,
        data=kline_data,
        source=origin,
    )


# ────────────────────────────────────────────────────────────────────────
# Board F10 板块新闻 + 板块炒作周期 (added 2026-07-20 per spec §3.5.2 / §3.5.3)
# ────────────────────────────────────────────────────────────────────────


@router.get(
    "/boards/{board_code}/news",
    response_model=BoardNewsResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Invalid source"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块新闻 (THS news.10jqka.com.cn timeline API, marketId=48). "
    "游标分页无 14 条上限,带 summary。v1 仅 THS 实现,?source=ths 是默认值"
    "(其他 source → 422 由 Literal 保证)。",
    markets=["csi"],
    capabilities=["BOARD_NEWS"],
    fetcher_method="get_board_news",
)
@map_errors
@cache_endpoint(
    lambda *a, **kw: get_board_news_cache(),
    make_board_news_cache_key,
    "board_news",
)
def get_board_news_route(
    board_code: str = Path(max_length=30, description="Board code (e.g. 885914 for 煤炭概念)"),
    limit: int = Query(20, ge=1, le=50, description="Max news items to return (1-50)"),
    source: Literal["ths"] = Query("ths"),
) -> BoardNewsResponse:
    """Get board-level news feed from THS F10 page (source=ths only).

    The ``source`` query param is a Literal['ths'] so FastAPI returns 422
    on any non-ths value; we don't add a manual 400 check on top of that.
    """
    manager = get_manager()
    rows, origin = manager.get_board_news(board_code, source, limit=limit)
    return BoardNewsResponse(
        code=board_code,
        source=origin,
        total=len(rows),
        data=[BoardNewsItem(**r) for r in rows],
    )


@router.get(
    "/boards/{board_code}/surges",
    response_model=BoardSurgesResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Invalid source"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["boards"],
)
@endpoint_meta(
    summary="板块炒作周期 (THS F10 #period section). "
    "v1 仅 THS 实现,?source=ths 是默认值(其他 source → 422 由 Literal 保证)。",
    markets=["csi"],
    capabilities=["BOARD_SURGES"],
    fetcher_method="get_board_surges",
)
@map_errors
@cache_endpoint(
    lambda *a, **kw: get_board_surges_cache(),
    make_board_surges_cache_key,
    "board_surges",
)
def get_board_surges_route(
    board_code: str = Path(max_length=30, description="Board code (e.g. 885914)"),
    limit: int = Query(5, ge=1, le=12, description="Max surge-cycle entries to return (1-12)"),
    source: Literal["ths"] = Query("ths"),
) -> BoardSurgesResponse:
    """Get board-level 炒作周期 (peak speculation cycles) from THS F10 page.

    ``source`` query param is a Literal['ths'] — non-ths values yield 422.
    """
    manager = get_manager()
    rows, origin = manager.get_board_surges(board_code, source, limit=limit)
    return BoardSurgesResponse(
        code=board_code,
        source=origin,
        total=len(rows),
        data=[BoardSurgeItem(**r) for r in rows],
    )


def _safe_optional_float(v):
    """Return None for None / non-numeric, else float(v). Used by the route layer."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@router.get(
    "/zt-pools",
    response_model=ZTPoolResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Invalid pool type"},
        500: {"model": ErrorResponse, "description": "Server error"},
    },
    tags=["zt-pools"],
)
@endpoint_meta(
    summary="涨跌停股池",
    markets=["csi"],
    capabilities=["STOCK_ZT_POOL"],
)
@map_errors
def get_pools(
    type: str = Query(
        ...,
        pattern="^(zt|dt|zbgc)$",
        description="Pool type: zt (涨停) / dt (跌停) / zbgc (炸板)",
    ),
    date: str | None = Query(
        None,
        description=(
            "Pool date (YYYY-MM-DD). If not provided, the server picks the most recent "
            "trade date relative to today: today itself when today is a trade day, "
            "otherwise the latest cached trade date <= today."
        ),
    ),
    refresh: bool = Query(
        False,
        description=(
            "Force refresh from upstream. Bypasses the persistence read, but the "
            "persistence write is still skipped when the resolved date is the "
            "'current trading day' (today AND today is a trade day), to avoid "
            "persisting a partially-formed pool."
        ),
    ),
) -> ZTPoolResponse:
    """Get ZT (涨跌停) pool data for a specific type and date."""
    # Resolve query_date.
    today_str = date_cls.today().strftime("%Y-%m-%d")

    if date:
        query_date = date
    else:
        if trade_calendar.is_trade_date(today_str):
            query_date = today_str
        else:
            resolved = trade_calendar.get_latest_trade_date_on_or_before(today_str)
            # Edge case: trade_calendar table is empty. Fall back to today so
            # the caller gets a clear upstream error rather than a silent 404.
            query_date = resolved or today_str

    # Volatile-data toggle: drives the in-process TTLCache only.
    # The persistence layer computes the same decision internally.
    is_current_day = (query_date == today_str) and trade_calendar.is_trade_date(today_str)

    cache_key = make_pools_cache_key(type, query_date)
    if is_current_day and is_cache_enabled():
        hit = cached_lookup(get_pools_cache, cache_key, "pools")
        if hit is not None:
            return hit

    manager = get_manager()
    stocks, origin, warning = manager.get_zt_pool(
        pool_type=type,
        date=query_date,
        refresh=refresh,
    )

    # An empty pool is a READING, not an error (changed 2026-09-18). When upstream
    # explicitly reports "not a single stock in this pool today", ``total=0`` IS the
    # answer — fall through and build the normal 200 response below.
    #
    # A genuine fetch failure cannot reach this line: ``get_pool()`` raises when
    # upstream fails with no persisted fallback (mapped to 5xx via ``@map_errors``).
    # So the only empty list arriving here is the manager's "empty chain" — the
    # "no errors at all" branch in ``manager.py``, which returns ``source=""``.
    #
    # This used to raise 404, which made "0 limit-down stocks today" indistinguishable
    # from "the dt pool is unavailable". The dt pool is necessarily empty on a broad
    # rally day (2026-09-18 measured: 4163 up / 1205 down / 77 limit-up / 0 limit-down),
    # so the misreading happened almost daily. The downstream dsh-stock-trading plugin
    # reported ``dt_count: null`` and rendered a placeholder — indistinguishable from
    # a real outage.

    actual_date = query_date or stocks[0].get("pool_date", "")

    pool_stocks = [
        ZTPoolStock(
            code=s.get("code", ""),
            name=s.get("name", ""),
            price=s.get("price"),
            change_pct=s.get("change_pct"),
            amount=s.get("amount"),
            circ_mv=s.get("circ_mv"),
            total_mv=s.get("total_mv"),
            turnover_pct=s.get("turnover_rate"),
            lb_count=s.get("lb_count"),
            first_seal_time=s.get("first_seal_time"),
            last_seal_time=s.get("last_seal_time"),
            seal_amount=s.get("seal_amount"),
            seal_count=s.get("seal_count"),
            zt_count=s.get("zt_count"),
        )
        for s in stocks
    ]

    result = ZTPoolResponse(
        date=actual_date,
        type=type,
        total=len(pool_stocks),
        stocks=pool_stocks,
        source=origin,
        warning=warning,
    )

    if is_current_day:
        cached_store(get_pools_cache, cache_key, result)
    return result


@router.get(
    "/zt-reasons",
    response_model=ZTReasonResponse,
    tags=["zt-pools"],
)
@endpoint_meta(
    summary="涨停原因",
    markets=["csi"],
    capabilities=["STOCK_ZT_REASON"],
)
@map_errors
def get_reasons(
    date: str | None = Query(
        None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description=(
            "Pool date (YYYY-MM-DD). If not provided, the server picks the most recent "
            "trade date relative to today: today itself when today is a trade day, "
            "otherwise the latest cached trade date <= today (same resolution "
            "/zt-pools uses). Malformed dates return 422."
        ),
    ),
) -> ZTReasonResponse:
    """Get ZT (涨停) *reasons* — per-stock attribution text + ZT-context fields.

    Powered by ``DataCapability.STOCK_ZT_REASON`` (ZzshareFetcher only,
    upstream ``review_uplimit_reason``). Distinct from /zt-pools: this
    endpoint is built for the "why did this stock hit the limit" use
    case; fields unsupported by zzshare (amount / total_mv /
    first_seal_time / seal_count) are intentionally absent from the
    response shape, and the headline ``reason`` field is added.
    """
    manager = get_manager()

    today_str = date_cls.today().strftime("%Y-%m-%d")

    # Resolve query_date the same way /zt-pools does (see get_pools above).
    # A bare `date or today` would ask zzshare for a weekend/holiday date,
    # get nothing back, and surface as 503 data_unavailable while
    # /zt-pools returned the previous trade day for the same request.
    if date:
        query_date = date
    elif trade_calendar.is_trade_date(today_str):
        query_date = today_str
    else:
        # Edge case: trade_calendar table is empty. Fall back to today so
        # the caller gets a clear upstream error rather than a silent 404.
        query_date = trade_calendar.get_latest_trade_date_on_or_before(today_str) or today_str

    # Volatile-data toggle: same convention as /zt-pools — cache only
    # when the requested date is "today AND a trade day". Historical
    # dates bypass the cache because they're not recomputed.
    is_current_day = (query_date == today_str) and trade_calendar.is_trade_date(today_str)

    cache_key = make_reasons_cache_key(query_date)
    if is_current_day and is_cache_enabled():
        hit = cached_lookup(get_reasons_cache, cache_key, "reasons")
        if hit is not None:
            return hit

    stocks, origin, _warning = manager.get_zt_reasons(date=query_date)

    if not stocks:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "No ZT reasons found"},
        )

    reason_stocks = [
        ZTReasonStock(
            code=s.get("code", ""),
            name=s.get("name", ""),
            price=s.get("price"),
            change_pct=s.get("change_pct"),
            circ_mv=s.get("circ_mv"),
            turnover_rate=s.get("turnover_rate"),
            lb_count=s.get("lb_count"),
            last_seal_time=s.get("last_seal_time"),
            seal_amount=s.get("seal_amount"),
            zt_count=s.get("zt_count"),
            reason=s.get("reason"),
        )
        for s in stocks
    ]

    result = ZTReasonResponse(
        date=query_date,
        type="reason",
        total=len(reason_stocks),
        stocks=reason_stocks,
        source=origin or "",
    )

    if is_current_day:
        cached_store(get_reasons_cache, cache_key, result)
    return result


# ────────────────────────────────────────────────────────────────────────
# Bulk board-stock relationships (added 2026-09-18 per spec §3).
#
# Pure persistence read; no fetcher calls, no caching layer.
# Capabilities=[] because the route is an aggregation over the SQLite
# stock_board_membership table — not a fetcher-routed capability. This
# matches the /agent/* convention (spec §Explorer manifest) and stops
# explorer/manifest.py from enumerating fetcher drill-down entries for
# every STOCK_BOARD-capable fetcher.
# ────────────────────────────────────────────────────────────────────────


@router.post(
    "/boards/relationships",
    response_model=BoardRelationshipsResponse,
    tags=["boards"],
)
@endpoint_meta(
    summary="板块-股票关系 bulk 查询 (persistence 直读; board_codes/stock_codes 任一可空; 若二者皆空返回该 source 全量)",
    markets=["csi"],
    capabilities=[],
)
@map_errors
def post_board_relationships(
    payload: BoardRelationshipsRequest,
) -> BoardRelationshipsResponse:
    """Bulk read of stock_board_membership.

    Reads directly from the SQLite persistence layer via
    ``read_memberships_by_codes`` — no fetcher calls, no caching layer.
    Both ``board_codes`` and ``stock_codes`` may be empty (full snapshot
    for the chosen source); both empty ``[]`` are normalised to ``None``
    before the helper call.

    Sort order comes from the SQL helper: ``ORDER BY board_code,
    stock_code`` (ASC, ASC) so the response is stable across calls.
    """
    rows = stock_board_cache.read_memberships_by_codes(
        board_codes=payload.board_codes or None,
        stock_codes=payload.stock_codes or None,
        source=payload.source,
    )
    return BoardRelationshipsResponse(
        source=payload.source,
        count=len(rows),
        rows=[BoardRelationshipRow(**r) for r in rows],
    )
