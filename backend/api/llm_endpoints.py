"""LLM endpoints + role mapping API.

Routes (mounted under /api/llm by main.py):
  GET    /endpoints              list saved endpoints
  POST   /endpoints              create or update
  DELETE /endpoints/{name}       delete (also unbinds any roles using it)
  GET    /roles                  read role mapping
  PUT    /roles                  replace role mapping (full set in body)
  POST   /probe                  probe models for an endpoint
                                 (either by saved name, or ad-hoc tuple)
  GET    /task-classes           task-class metadata (labels, requirements)
  GET    /routes                 routing table + profiles + warnings
  PUT    /routes                 replace routing table
  GET    /profile                capability profile for one endpoint/model
  PUT    /profiles               save user-edited capability profiles
  DELETE /profiles               revert one profile to the built-in guess
  GET    /usage?hours=24         per-class/model call stats (+ estimated spend)

Auto routing (llm_config/registry.py, auto.py, policy.py):
  PATCH  /endpoints/{name}/routing  locality, data zone, jurisdiction, opt-in, admit_new
  GET    /registry               every model on every endpoint, opt-in, health
  POST   /registry/refresh       probe endpoints now
  PUT    /registry/model         one model's opt-in switch (true/false/null)
  POST   /registry/bulk          opt in/out/reset many models
  GET    /auto-policy            the auto-routing policy (with defaults)
  PUT    /auto-policy            merge (or replace) policy settings
  POST   /auto-policy/seed-pins  copy the manual routes into pins again
  GET    /auto/preview           the route auto mode would build now
  GET    /auto/resolutions       the route-resolution log
"""
from __future__ import annotations
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from llm_config import probe as _probe
from llm_config.models import (
    EndpointWithKey, ProfilesPayload, ROLES, RoleMappingPayload, RoutesPayload,
    TASK_CLASSES,
)
from llm_config.store import (
    delete_endpoint, delete_profile, get_endpoint_api_key, get_profile,
    get_role_mapping, get_routes, list_endpoints, route_warnings,
    save_endpoint, set_profiles, set_role_mapping, set_routes,
)
from models.provider import reset_provider

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/llm/endpoints")
async def get_endpoints() -> dict[str, Any]:
    eps = list_endpoints()
    return {"endpoints": [e.model_dump() for e in eps]}


@router.post("/llm/endpoints")
async def create_or_update_endpoint(payload: EndpointWithKey) -> dict[str, Any]:
    try:
        ep = save_endpoint(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    reset_provider()
    # List its models in the registry (best-effort, in the background).
    from llm_config import registry
    from utils.background import spawn
    spawn(registry.refresh(ep.name), name=f"llm-registry-refresh-{ep.name}")
    return ep.model_dump()


@router.delete("/llm/endpoints/{name}")
async def remove_endpoint(name: str) -> dict[str, str]:
    delete_endpoint(name)
    reset_provider()
    return {"status": "deleted", "name": name}


@router.get("/llm/roles")
async def get_roles() -> dict[str, Any]:
    rm = get_role_mapping()
    # Always return one entry per role so the UI can render the full table.
    full = {}
    for role in ROLES:
        full[role] = rm.get(role) or {"endpoint": "", "model": ""}
    return {"roles": full}


@router.put("/llm/roles")
async def update_roles(payload: RoleMappingPayload) -> dict[str, Any]:
    try:
        set_role_mapping(payload.roles)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    reset_provider()
    return await get_roles()


class ProbeRequest(BaseModel):
    """One of:
      - endpoint_name: probe a saved endpoint (uses its stored key)
      - {base_url, api_type, api_key}: ad-hoc probe (no save needed)
    """
    endpoint_name: str | None = None
    base_url: str | None = None
    api_type: str | None = None
    api_key: str | None = None


@router.post("/llm/probe")
async def probe_endpoint(req: ProbeRequest) -> dict[str, Any]:
    if req.endpoint_name:
        eps = {e.name: e for e in list_endpoints()}
        ep = eps.get(req.endpoint_name)
        if ep is None:
            raise HTTPException(status_code=404, detail=f"unknown endpoint {req.endpoint_name!r}")
        api_key = get_endpoint_api_key(req.endpoint_name) or ""
        result = await _probe.probe_models(
            base_url=ep.base_url, api_type=ep.api_type, api_key=api_key,
        )
        # What the server says about each model feeds its profile and the
        # model registry (a failed probe also marks the endpoint down).
        from llm_config import registry
        registry.apply_probe(ep, result)
    else:
        if not (req.base_url and req.api_type):
            raise HTTPException(status_code=400, detail="base_url and api_type required for ad-hoc probe")
        result = await _probe.probe_models(
            base_url=req.base_url, api_type=req.api_type, api_key=req.api_key or "",
        )
    return {
        "ok": result.ok, "models": result.models, "error": result.error,
        "base_url": result.base_url, "api_type": result.api_type,
        "capabilities": result.capabilities, "loaded": result.loaded,
    }


# ── Task-class routing ────────────────────────────────────────────

@router.get("/llm/task-classes")
async def get_task_classes() -> dict[str, Any]:
    return {"task_classes": [{"id": k, **v} for k, v in TASK_CLASSES.items()]}


def _routes_view() -> dict[str, Any]:
    routes = get_routes()
    profiles: dict[str, Any] = {}
    for entries in routes.values():
        for e in entries:
            key = f"{e['endpoint']}/{e['model']}"
            if key not in profiles:
                profiles[key] = get_profile(e["endpoint"], e["model"]).model_dump()
    return {"routes": routes, "profiles": profiles, "warnings": route_warnings(routes)}


@router.get("/llm/routes")
async def read_routes() -> dict[str, Any]:
    return _routes_view()


@router.put("/llm/routes")
async def update_routes(payload: RoutesPayload) -> dict[str, Any]:
    try:
        set_routes(payload.routes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    reset_provider()
    return _routes_view()


@router.get("/llm/profile")
async def read_profile(endpoint: str, model: str) -> dict[str, Any]:
    return get_profile(endpoint, model).model_dump()


@router.put("/llm/profiles")
async def update_profiles(payload: ProfilesPayload) -> dict[str, Any]:
    try:
        set_profiles(payload.profiles)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    reset_provider()
    return _routes_view()


@router.delete("/llm/profiles")
async def revert_profile(endpoint: str, model: str) -> dict[str, Any]:
    delete_profile(endpoint, model)
    return _routes_view()


@router.get("/llm/usage")
async def read_usage(hours: float = 24.0) -> dict[str, Any]:
    from llm_config.usage import spend, summary
    hours = max(0.1, min(hours, 24 * 30))
    out = summary(hours)
    try:
        out["spend"] = spend(hours)
    except Exception as e:      # spend is an estimate; never break usage
        logger.debug("spend estimate failed: %s", e)
    return out


# ── Chat router (per-turn model selection) ──────────────────────────

class RouterConfigPayload(BaseModel):
    enabled: bool | None = None
    classifier: bool | None = None
    quick_max_chars: int | None = None
    sticky_turns: int | None = None


def _router_view() -> dict[str, Any]:
    from llm_config import router as chat_router
    from llm_config.models import TASK_CLASSES
    classes = []
    for cls in chat_router.CHAT_CLASSES:
        if cls == "agent":
            entry = chat_router._agent_primary()
            usable, why = (entry is not None), ("" if entry else "no agent model configured")
        else:
            entry = chat_router._own_primary(cls)
            usable, why = chat_router._usable(cls, need_vision=(cls == "vision"))
        classes.append({
            "name": cls, "label": TASK_CLASSES[cls]["label"], "usable": usable,
            "reason": why, "model": (entry or {}).get("model", ""),
            "endpoint": (entry or {}).get("endpoint", ""),
        })
    return {"config": chat_router.get_config(), "classes": classes}


@router.get("/llm/router")
async def read_router() -> dict[str, Any]:
    return _router_view()


@router.put("/llm/router")
async def update_router(payload: RouterConfigPayload) -> dict[str, Any]:
    from llm_config import router as chat_router
    try:
        chat_router.set_config(payload.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _router_view()


@router.get("/llm/router/decisions")
async def read_router_decisions(hours: float = 24.0) -> dict[str, Any]:
    from llm_config.usage import decision_summary
    return decision_summary(max(0.1, min(hours, 24 * 30)))


# ── Routing tuning (phase 3) ────────────────────────────────────────

class RouterFeedbackPayload(BaseModel):
    decision_id: str
    rating: int  # 1 = good, -1 = bad, 0 = clear


class SimulatePayload(BaseModel):
    patch: dict[str, Any]
    days: float = 14


class ApplyRecommendationPayload(BaseModel):
    id: str
    hours: float = 24 * 7


def _hours(h: float) -> float:
    return max(1.0, min(h, 24 * 30))


@router.post("/llm/router/feedback")
async def router_feedback(payload: RouterFeedbackPayload) -> dict[str, Any]:
    from llm_config.usage import set_rating
    if payload.rating not in (-1, 0, 1):
        raise HTTPException(status_code=400, detail="rating must be -1, 0 or 1")
    if not set_rating(payload.decision_id, payload.rating):
        raise HTTPException(status_code=404, detail="unknown decision (older than 30 days?)")
    return {"ok": True}


@router.get("/llm/router/tuning")
async def router_tuning(hours: float = 24 * 7) -> dict[str, Any]:
    from llm_config import tuning
    h = _hours(hours)
    return {"stats": tuning.stats(h), "recommendations": tuning.recommendations(h)}


@router.post("/llm/router/simulate")
async def router_simulate(payload: SimulatePayload) -> dict[str, Any]:
    from llm_config import tuning
    try:
        return await tuning.simulate(payload.patch, days=max(1.0, min(payload.days, 30)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/llm/router/apply")
async def router_apply(payload: ApplyRecommendationPayload) -> dict[str, Any]:
    from llm_config import tuning
    try:
        rec = tuning.apply_recommendation(payload.id, _hours(payload.hours))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"applied": rec, "router": _router_view()}


# ── Auto routing ──────────────────────────────────────────────────

class EndpointRoutingPayload(BaseModel):
    """Only the fields sent change; null clears one back to its default."""
    locality: str | None = None
    data_zone: str | None = None
    jurisdiction: str | None = None
    opted_in: bool | None = None
    admit_new: bool | None = None


def _endpoint_view(ep) -> dict[str, Any]:
    from llm_config import registry, store
    return {
        "name": ep.name, "base_url": ep.base_url, "api_type": ep.api_type,
        "locality": ep.locality, "data_zone": ep.data_zone, "jurisdiction": ep.jurisdiction,
        "opted_in": ep.opted_in, "admit_new": ep.admit_new,
        "effective": {"locality": store.effective_locality(ep),
                      "data_zone": store.effective_data_zone(ep),
                      "admit_new": store.effective_admit_new(ep)},
        "health": registry.health(ep.name),
    }


@router.patch("/llm/endpoints/{name}/routing")
async def update_endpoint_routing(name: str, payload: EndpointRoutingPayload) -> dict[str, Any]:
    from llm_config import registry, store
    fields = {k: getattr(payload, k) for k in payload.model_fields_set}
    opted = fields.pop("opted_in", None) if "opted_in" in fields else None
    try:
        if fields:
            store.update_endpoint_routing(name, fields)
        if "opted_in" in payload.model_fields_set:
            registry.opt_in_endpoint(name, bool(opted))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown endpoint {name!r}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    reset_provider()
    ep = next(e for e in list_endpoints() if e.name == name)
    return _endpoint_view(ep)


@router.get("/llm/registry")
async def read_registry() -> dict[str, Any]:
    from llm_config import registry, store, usage
    rows = registry.list_models()
    profs = store.all_profiles([(r.endpoint, r.model) for r in rows])
    try:
        stats = usage.model_stats(24.0)
    except Exception:
        stats = {}
    probes = registry.probe_status()
    models = []
    for r in rows:
        prof, sources = profs[(r.endpoint, r.model)]
        st = stats.get((r.endpoint, r.model)) or {}
        h = registry.health(r.endpoint)
        models.append({
            **r.public(), "profile": prof.model_dump(), "sources": sources,
            "rate_limited": r.model in h["rate_limited"], "limits": h["limits"].get(r.model),
            "stats_24h": {k: st.get(k) for k in ("calls", "error_rate", "p50_ms", "tokens_per_s")},
        })
    endpoints = []
    for ep in list_endpoints():
        v = _endpoint_view(ep)
        v["probe"] = probes.get(ep.name)
        endpoints.append(v)
    return {"models": models, "endpoints": endpoints,
            "registry_version": registry.registry_version()}


class RegistryRefreshPayload(BaseModel):
    endpoint: str | None = None


@router.post("/llm/registry/refresh")
async def refresh_registry(payload: RegistryRefreshPayload | None = None) -> dict[str, Any]:
    from llm_config import registry
    name = payload.endpoint if payload else None
    if name and name not in {e.name for e in list_endpoints()}:
        raise HTTPException(status_code=404, detail=f"unknown endpoint {name!r}")
    return {"results": await registry.refresh(name)}


class ModelOptInPayload(BaseModel):
    endpoint: str
    model: str
    opted_in: bool | None   # null = follow the endpoint


@router.put("/llm/registry/model")
async def set_model_opt_in(payload: ModelOptInPayload) -> dict[str, Any]:
    from llm_config import registry
    try:
        row = registry.set_opt_in(payload.endpoint, payload.model, payload.opted_in)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown endpoint {payload.endpoint!r}")
    return row.public()


class RegistryBulkPayload(BaseModel):
    action: str                       # opt_in | opt_out | reset
    endpoint: str | None = None
    max_cost_out_per_mtok: float | None = None   # only models priced above this


@router.post("/llm/registry/bulk")
async def registry_bulk(payload: RegistryBulkPayload) -> dict[str, Any]:
    from llm_config import registry
    try:
        n = registry.bulk(payload.action, endpoint=payload.endpoint,
                          max_cost_out_per_mtok=payload.max_cost_out_per_mtok)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"changed": n}


def _policy_view() -> dict[str, Any]:
    from llm_config import auto
    from llm_config.models import NEVER_AUTO
    from llm_config.policy import get_policy
    return {"policy": get_policy().dump(), "class_defaults": auto.CLASS_DEFAULTS,
            "never_auto": list(NEVER_AUTO)}


@router.get("/llm/auto-policy")
async def read_auto_policy() -> dict[str, Any]:
    return _policy_view()


class AutoPolicyPayload(BaseModel):
    update: dict[str, Any]
    replace: bool = False


@router.put("/llm/auto-policy")
async def update_auto_policy(payload: AutoPolicyPayload) -> dict[str, Any]:
    from llm_config.policy import set_policy
    try:
        set_policy(payload.update, replace=payload.replace)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:      # pydantic validation
        raise HTTPException(status_code=400, detail=str(e))
    return _policy_view()


@router.post("/llm/auto-policy/seed-pins")
async def reseed_pins() -> dict[str, Any]:
    from llm_config.policy import seed_pins
    seed_pins(force=True)
    return _policy_view()


@router.get("/llm/auto/preview")
async def auto_preview(task_class: str = "agent", sensitivity: str | None = None,
                       urgency: str | None = None, profile: str | None = None,
                       est_tokens: int | None = None, need_vision: bool = False) -> dict[str, Any]:
    from dataclasses import replace
    from llm_config import auto, context
    from llm_config.models import NEVER_AUTO, SENSITIVITIES, URGENCIES
    if task_class not in TASK_CLASSES:
        raise HTTPException(status_code=400, detail=f"unknown task class {task_class!r}")
    if task_class in NEVER_AUTO:
        raise HTTPException(status_code=400, detail=f"{task_class} is never auto-routed")
    if sensitivity and sensitivity not in SENSITIVITIES:
        raise HTTPException(status_code=400, detail="unknown sensitivity")
    if urgency and urgency not in URGENCIES:
        raise HTTPException(status_code=400, detail="unknown urgency")
    hints = context.hints_for(task_class, est_tokens=est_tokens, need_vision=need_vision)
    if sensitivity:
        hints = replace(hints, sensitivity=sensitivity)
    if urgency:
        hints = replace(hints, urgency=urgency)
    return auto.preview(task_class, hints, profile=profile)


@router.get("/llm/auto/resolutions")
async def auto_resolutions(hours: float = 24.0, task_class: str | None = None,
                           shadow: bool | None = None, limit: int = 100) -> dict[str, Any]:
    from llm_config.usage import resolutions
    return {"resolutions": resolutions(max(0.1, min(hours, 24 * 30)), task_class=task_class,
                                       shadow=shadow, limit=limit)}
