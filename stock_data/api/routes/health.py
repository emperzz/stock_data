"""/healthz endpoint.

Mounted at root (k8s/lb convention) rather than under ``/api/v1``. The
``server.py`` entry point includes this router without a prefix.
"""

from fastapi import APIRouter

from ...data_provider.base import BaseFetcher
from ...data_provider.core.types import REALTIME_CIRCUIT_BREAKER
from ..endpoint_meta import endpoint_meta
from ..schemas import HealthResponse, SourceHealth
from .errors import map_errors
from .helpers import get_manager

health_router = APIRouter()


@health_router.get(
    "/healthz",
    response_model=HealthResponse,
    tags=["health"],
)
@endpoint_meta(
    summary="健康检查 + fetcher 断路器状态",
    markets=["csi", "hk", "us"],
    capabilities=[],
)
@map_errors
def health_check(details: bool = False) -> HealthResponse:
    """Health check endpoint.

    Lightweight mode (default): returns overall status for k8s/lb probes.
    Detailed mode (?details=true): returns per-source circuit breaker state
    for AI agents.

    Both modes are READ-ONLY — they use ``CircuitBreaker.snapshot_state()``
    which does not transition states or consume half-open probe budgets, so
    frequent probes cannot starve real fetches.

    Detailed mode enumerates **all** ``BaseFetcher`` subclasses (not just
    registered ones) so missing-config fetchers (Tushare/Zhitu without their
    tokens) are surfaced with ``available: false`` and an
    ``unavailable_reason`` from the fetcher's own logic-driven method.
    k8s/lb probes see the same status as before — only **registered**
    fetchers count toward ``ok/degraded/unhealthy``, so a missing optional
    token doesn't flip the probe to unhealthy.
    """
    registered = {
        f.name: REALTIME_CIRCUIT_BREAKER.snapshot_state(f.name) for f in get_manager().fetchers
    }
    if not any(snap["available"] for snap in registered.values()):
        status = "unhealthy"
    elif any(snap["state"] in ("open", "half_open") for snap in registered.values()):
        status = "degraded"
    else:
        status = "ok"
    if not details:
        return HealthResponse(status=status)

    sources = {
        name: SourceHealth(
            name=name,
            state=snap["state"],
            available=snap["available"],
            last_success_time=snap["last_success_time"] or None,
            last_failure_time=snap["last_failure_time"] or None,
            failure_count=snap["failures"],
        )
        for name, snap in registered.items()
    }
    source_states: list[SourceHealth] = []
    stack: list[type[BaseFetcher]] = list(BaseFetcher.__subclasses__())
    while stack:
        fetcher_cls = stack.pop()
        stack.extend(fetcher_cls.__subclasses__())
        name = fetcher_cls.name
        if name in sources:
            source_states.append(sources.pop(name))
        else:
            source_states.append(_unregistered_health(fetcher_cls))
    source_states.extend(sources.values())
    return HealthResponse(status=status, sources=source_states)


def _unregistered_health(fetcher_cls: type[BaseFetcher]) -> SourceHealth:
    name = fetcher_cls.name
    if not fetcher_cls.is_enabled():
        return SourceHealth(
            name=name,
            state="closed",
            available=False,
            unavailable_reason=f"disabled by {fetcher_cls.enabled_env_var()}=false",
        )
    try:
        instance = fetcher_cls()
    except Exception:
        return SourceHealth(
            name=name,
            state="closed",
            available=False,
            unavailable_reason=f"{name} could not be instantiated",
        )
    available = bool(instance.is_available())
    return SourceHealth(
        name=name,
        state="closed",
        available=available,
        unavailable_reason=None if available else instance.unavailable_reason(),
    )
