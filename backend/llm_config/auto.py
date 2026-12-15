"""Policy engine: build a task class's route from the model registry.

``build()`` is a pure function of (class, hints, registry snapshot, policy,
usage stats): pins first, then filters (each counts what it dropped and
why), then a score per candidate from the routing profile's weights, then
fallbacks spread across endpoints. Same inputs, same route.

``resolve_chain()`` is the seam store.resolve_route() calls in auto mode:
it gathers the inputs, memoizes per (class, hints, versions), logs one
route_resolutions row per build and turns the route into ResolvedRoles.
When nothing is opted in yet it serves the class's manual route (limited
to the data zones the call's sensitivity allows); when the sensitivity
leaves no model at all it raises RouteBlocked instead of sending the call
somewhere it may not go.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from llm_config.models import (
    NEVER_AUTO, TASK_CLASSES, TIERS, AutoPolicy, ClassPolicy, RouteHints, RoutingProfile,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_ENTRIES = 3
PREFER_BONUS = 2.0
STATS_EPOCH_S = 900            # usage stats re-read every 15 minutes
TYPICAL_CALL = (2000.0, 500.0)  # prompt, completion tokens when the log has none
ALL_ZONES = ("local", "trusted_cloud", "public_cloud")

# Auto-mode defaults per class; ClassPolicy fields override them.
CLASS_DEFAULTS: dict[str, dict[str, Any]] = {
    "agent": {"target_tier": "frontier", "min_tier": "standard", "profile": "balanced"},
    "code": {"target_tier": "frontier", "profile": "balanced"},
    "quick": {"target_tier": "fast", "profile": "balanced"},
    "long_context": {"target_tier": None, "profile": "balanced", "rank_by_window": True},
    "extract": {"target_tier": "fast", "profile": "frugal"},
    "summarize": {"target_tier": "standard", "profile": "frugal"},
    "vision": {"target_tier": "standard", "profile": "balanced"},
    "image_gen": {"target_tier": None, "profile": "balanced"},
}


class RouteBlocked(RuntimeError):
    """The call's sensitivity (or a hard limit) leaves no model it may use."""

    def __init__(self, task_class: str, hints: RouteHints, reason: str):
        self.task_class = task_class
        self.hints = hints
        self.reason = reason
        super().__init__(
            f"No model may take this {TASK_CLASSES[task_class]['label']} call: {reason}. "
            f"The call's sensitivity is {hints.sensitivity!r}; opt in a model in an allowed "
            "data zone (Settings > LLMs > Model registry) or lower the sensitivity.")


@dataclass
class Resolution:
    id: str
    task_class: str
    profile: str
    hints: dict
    route: list[dict] = field(default_factory=list)       # [{endpoint, model, reason}]
    scores: list[dict] = field(default_factory=list)      # ranked candidates with factors
    excluded: dict[str, int] = field(default_factory=dict)
    zones: list[str] = field(default_factory=list)
    blocked: str | None = None
    fallback: str | None = None                           # "manual" when the manual route served

    def public(self) -> dict:
        return dict(self.__dict__)


# ── Helpers ──────────────────────────────────────────────────────

def _matches(pattern: str, endpoint: str, model: str) -> bool:
    if "/" in pattern:
        ep, _, m = pattern.partition("/")
        if ep == endpoint and (m == "*" or m == model):
            return True
    return pattern == model


def _any_match(patterns: list[str], endpoint: str, model: str) -> bool:
    return any(_matches(p, endpoint, model) for p in patterns)


def _tier_idx(t: str | None) -> int | None:
    return TIERS.index(t) if t in TIERS else None


def choose_profile(task_class: str, hints: RouteHints, policy: AutoPolicy) -> str:
    if hints.profile and hints.profile in policy.profiles:
        return hints.profile
    if hints.sensitivity == "restricted" and "private" in policy.profiles:
        return "private"
    if hints.urgency == "urgent" and "urgent" in policy.profiles:
        return "urgent"
    cp = policy.classes.get(task_class)
    if cp and cp.profile and cp.profile in policy.profiles:
        return cp.profile
    name = CLASS_DEFAULTS.get(task_class, {}).get("profile", "balanced")
    return name if name in policy.profiles else next(iter(policy.profiles), "balanced")


def allowed_zones(hints: RouteHints, policy: AutoPolicy, prof: RoutingProfile | None) -> list[str]:
    zones = list(policy.sensitivity_zones.get(hints.sensitivity) or ["local"])
    if prof and prof.zones is not None:
        zones = [z for z in zones if z in prof.zones]
    return zones


def _zone_ok(row: dict, zones: list[str], prof: RoutingProfile | None, policy: AutoPolicy) -> str | None:
    """None when the row may receive the call, else the reason."""
    if row["data_zone"] not in zones:
        return "data zone not allowed"
    if prof and prof.jurisdictions is not None and row.get("jurisdiction") not in prof.jurisdictions:
        return "jurisdiction not allowed"
    if (policy.global_.local_only or (prof and prof.local_only)) and row["locality"] != "local":
        return "cloud endpoint (local only)"
    return None


def _not_chat_model(task_class: str, row: dict) -> bool:
    p = row["profile"]
    if task_class == "image_gen":
        return False
    if p.embedding or "rerank" in row["model"].lower():
        return True
    return p.image_gen and not p.tools and task_class != "vision"


def _typical_cost(row: dict, avgs: tuple[float, float]) -> float | None:
    p = row["profile"]
    if p.cost_in is None and p.cost_out is None:
        return 0.0 if row["locality"] == "local" else None
    return (avgs[0] * (p.cost_in or 0) + avgs[1] * (p.cost_out or 0)) / 1_000_000


def _cost_score(c: float | None) -> float:
    if c is None:
        return 0.5
    for limit, score in ((0.0, 1.0), (0.001, 0.85), (0.01, 0.6), (0.05, 0.35), (0.2, 0.15)):
        if c <= limit:
            return score
    return 0.0


def _speed_score(st: dict | None) -> float:
    p50 = (st or {}).get("p50_ms")
    if p50 is None:
        return 0.5
    for limit, score in ((1500, 1.0), (4000, 0.75), (10000, 0.5), (30000, 0.25)):
        if p50 < limit:
            return score
    return 0.0


def _reliability_score(st: dict | None) -> float:
    if not st or st.get("calls", 0) < 5:
        return 0.75
    r = st.get("error_rate") or 0.0
    for limit, score in ((0.02, 1.0), (0.10, 0.6), (0.25, 0.3)):
        if r < limit:
            return score
    return 0.0


def _at_limit(row: dict, st: dict | None) -> bool:
    if row.get("rate_limited"):
        return True
    p = row["profile"]
    st = st or {}
    if p.rpm and st.get("calls_1m", 0) >= p.rpm:
        return True
    return bool(p.tpm and st.get("tokens_1m", 0) >= p.tpm)


# ── The engine ───────────────────────────────────────────────────

def build(task_class: str, hints: RouteHints, rows: list[dict], policy: AutoPolicy,
          stats: dict[tuple[str, str], dict] | None = None,
          token_avgs: dict[str, tuple[float, float]] | None = None) -> Resolution:
    """The route for one class and set of hints. Pure: no I/O."""
    if task_class in NEVER_AUTO:
        raise ValueError(f"{task_class} is never auto-routed")
    stats = stats or {}
    cp: ClassPolicy = policy.classes.get(task_class) or ClassPolicy()
    defaults = CLASS_DEFAULTS.get(task_class, {})
    prof_name = choose_profile(task_class, hints, policy)
    prof = policy.profiles.get(prof_name)
    zones = allowed_zones(hints, policy, prof)
    need = TASK_CLASSES[task_class]["requires"]
    limit = min(cp.max_entries or DEFAULT_MAX_ENTRIES, TASK_CLASSES[task_class]["max_entries"])
    avgs = (token_avgs or {}).get(task_class) or TYPICAL_CALL
    min_window = int(hints.est_tokens / 0.75) if hints.est_tokens else 0
    g = policy.global_
    res = Resolution(id=uuid.uuid4().hex[:12], task_class=task_class, profile=prof_name,
                     hints=hints.public(), zones=zones)
    excluded = res.excluded

    def drop(reason: str) -> None:
        excluded[reason] = excluded.get(reason, 0) + 1

    def hard_fail(row: dict) -> str | None:
        """Checks that hold for pins too."""
        p = row["profile"]
        if row.get("explicit_opt_out"):
            return "switched off"
        if not row["present"]:
            return "not present"
        if need and not getattr(p, need, False):
            return f"missing capability: {need.replace('_', ' ')}"
        if hints.need_vision and not p.vision:
            return "no vision"
        if min_window and p.context_window and p.context_window < min_window:
            return "context window too small"
        if row["endpoint"] in g.skip_endpoints or _any_match(g.skip_models, row["endpoint"], row["model"]):
            return "skipped"
        return _zone_ok(row, zones, prof, policy)

    by_key = {(r["endpoint"], r["model"]): r for r in rows}
    route: list[dict] = []

    # 1. Pins
    for pin in cp.pins:
        row = by_key.get((pin.endpoint, pin.model))
        if row is None:
            drop("pin skipped: endpoint removed")
            continue
        why = hard_fail(row)
        if why:
            drop(f"pin skipped: {why}")
            continue
        if len(route) < limit and not any(e["endpoint"] == row["endpoint"] and e["model"] == row["model"]
                                          for e in route):
            route.append({"endpoint": row["endpoint"], "model": row["model"], "reason": "pinned"})
    if cp.pins_only:
        res.route = route
        return res

    # 2. Filters
    tier_floor = max((_tier_idx(t) for t in (cp.min_tier, prof.min_tier if prof else None,
                                              defaults.get("min_tier")) if t), default=None)
    cost_ceiling = min((c for c in (g.max_cost_out_per_mtok, prof.max_cost_out_per_mtok if prof else None)
                        if c is not None), default=None)
    pinned = {(e["endpoint"], e["model"]) for e in route}
    cands: list[dict] = []
    for row in sorted(rows, key=lambda r: (r["endpoint"], r["model"])):
        key = (row["endpoint"], row["model"])
        if key in pinned:
            continue
        p = row["profile"]
        if not row["present"]:
            drop("not present")
            continue
        if not row["opted_in"]:
            drop("not opted in")
            continue
        if _not_chat_model(task_class, row):
            drop("not a chat model")
            continue
        why = hard_fail(row)
        if why:
            drop(why)
            continue
        if defaults.get("rank_by_window") and not p.context_window:
            drop("context window unknown")
            continue
        if p.source == "unknown" and not g.allow_unverified:
            drop("unverified profile")
            continue
        if cp.allow and not _any_match(cp.allow, *key):
            drop("not on the class allow list")
            continue
        if _any_match(cp.deny, *key):
            drop("on the class deny list")
            continue
        if cost_ceiling is not None and p.cost_out is not None and p.cost_out > cost_ceiling:
            drop("over the cost ceiling")
            continue
        if prof and prof.max_cost_per_call is not None:
            c = _typical_cost(row, avgs)
            if c is not None and c > prof.max_cost_per_call:
                drop("over the per-call cost limit")
                continue
        if tier_floor is not None and (_tier_idx(p.tier) or 0) < tier_floor:
            drop("below the minimum tier")
            continue
        cands.append(row)

    # 3. Rank
    weights = dict(prof.weights) if prof else {}
    target = _tier_idx(cp.target_tier or defaults.get("target_tier"))
    max_window = max((r["profile"].context_window or 0 for r in cands), default=0) or 1
    scored: list[tuple[float, dict, dict]] = []
    for row in cands:
        p = row["profile"]
        st = stats.get((row["endpoint"], row["model"]))
        if defaults.get("rank_by_window"):
            quality = round((p.context_window or 0) / max_window, 2)
        elif target is None:
            quality = 0.5
        else:
            quality = 1 - abs((_tier_idx(p.tier) or 1) - target) / 2
        factors = {
            "quality": quality,
            "cost": _cost_score(_typical_cost(row, avgs)),
            "local": (1.0 if row.get("loaded") else 0.8) if row["locality"] == "local" else 0.0,
            "speed": _speed_score(st),
            "reliability": _reliability_score(st),
        }
        total = sum(weights.get(k, 0) * v for k, v in factors.items())
        if defaults.get("rank_by_window"):
            total += 10 * quality     # window size first
        bonus = PREFER_BONUS if _any_match(cp.prefer, row["endpoint"], row["model"]) else 0.0
        total = round(total + bonus, 3)
        scored.append((total, row, {**factors, "prefer": bonus}))
    scored.sort(key=lambda t: (-t[0], t[1]["endpoint"], t[1]["model"]))
    res.scores = [{"endpoint": r["endpoint"], "model": r["model"], "total": s, "factors": f,
                   "down": bool(r.get("down")), "at_limit": _at_limit(r, stats.get((r["endpoint"], r["model"])))}
                  for s, r, f in scored]

    # Down endpoints and models at their rate limit go last (demoted, not dropped).
    healthy = [x for x in res.scores if not (x["down"] or x["at_limit"])]
    demoted = [x for x in res.scores if x["down"] or x["at_limit"]]

    # 4. Spread fallbacks across endpoints
    used = {e["endpoint"] for e in route}
    pool = list(healthy)
    while pool and len(route) < limit:
        pick = next((x for x in pool if x["endpoint"] not in used), pool[0])
        pool.remove(pick)
        used.add(pick["endpoint"])
        route.append({"endpoint": pick["endpoint"], "model": pick["model"],
                      "reason": _reason(pick, prof_name, first=not route)})
    for x in demoted:
        if len(route) >= limit:
            break
        route.append({"endpoint": x["endpoint"], "model": x["model"],
                      "reason": "demoted: " + ("endpoint down" if x["down"] else "at its rate limit")})
    res.route = route
    return res


def _reason(x: dict, profile: str, *, first: bool) -> str:
    f = x["factors"]
    best = max((k for k in ("quality", "cost", "local", "speed", "reliability")), key=lambda k: f[k])
    lead = "top score" if first else "fallback"
    extra = ", preferred" if f.get("prefer") else ""
    return f"{lead} {x['total']} under {profile} (best on {best}{extra})"


# ── Impure wrapper: inputs, memo, logging ────────────────────────

_memo: dict[tuple, tuple[Resolution, list]] = {}
_memo_lock = threading.Lock()


def _stats_epoch() -> int:
    return int(time.time() // STATS_EPOCH_S)


_stats_cache: dict[int, tuple[dict, dict]] = {}


def _usage_inputs() -> tuple[dict, dict]:
    ep = _stats_epoch()
    hit = _stats_cache.get(ep)
    if hit is None:
        from llm_config import usage
        try:
            hit = (usage.model_stats(24.0), usage.class_token_averages())
        except Exception:
            logger.debug("usage stats unavailable", exc_info=True)
            hit = ({}, {})
        _stats_cache.clear()
        _stats_cache[ep] = hit
    return hit


def _rows_with_pins(task_class: str, policy: AutoPolicy) -> list[dict]:
    """Registry snapshot plus rows for pinned models the registry hasn't
    seen (a model typed into a route by hand), so a pin always counts."""
    from llm_config import registry, store
    rows = list(registry.snapshot())
    have = {(r["endpoint"], r["model"]) for r in rows}
    cp = policy.classes.get(task_class)
    missing = [p for p in (cp.pins if cp else []) if (p.endpoint, p.model) not in have]
    if missing:
        eps = {e.name: e for e in store.list_endpoints()}
        for p in missing:
            ep = eps.get(p.endpoint)
            if ep is None:
                continue
            rows.append({
                "endpoint": p.endpoint, "model": p.model, "present": True, "loaded": False,
                "opted_in": False, "auto": None, "explicit_opt_out": False,
                "locality": store.effective_locality(ep), "data_zone": store.effective_data_zone(ep),
                "jurisdiction": ep.jurisdiction, "profile": store.get_profile(p.endpoint, p.model),
                "down": registry.is_down(p.endpoint), "rate_limited": False,
            })
    return rows


def signature(task_class: str, hints: RouteHints | None) -> tuple:
    from llm_config import registry
    from llm_config.policy import get_policy
    h = hints or _default_hints(task_class)
    return (task_class, get_policy().version, registry.snapshot_key(), _stats_epoch(), h.key())


def _default_hints(task_class: str) -> RouteHints:
    from llm_config import context
    return context.hints_for(task_class)


def resolve(task_class: str, hints: RouteHints | None = None, *, shadow: bool = False,
            log: bool = True) -> tuple[Resolution, list]:
    """(Resolution, [ResolvedRole]) for a call, memoized per signature."""
    from llm_config import store
    from llm_config.policy import get_policy
    hints = hints or _default_hints(task_class)
    key = (shadow,) + signature(task_class, hints)
    with _memo_lock:
        hit = _memo.get(key)
    if hit is not None:
        return hit
    policy = get_policy()
    stats, avgs = _usage_inputs()
    res = build(task_class, hints, _rows_with_pins(task_class, policy), policy, stats, avgs)
    chain = store.entries_to_resolved(res.route)
    if not chain:
        restricted = set(res.zones) != set(ALL_ZONES)
        fallback = _manual_fallback(task_class, res, policy)
        if fallback:
            chain = fallback
            res.fallback = "manual"
            res.route = [{"endpoint": r.endpoint_name, "model": r.model,
                          "reason": "nothing opted in passed; your manual route"} for r in chain]
        elif restricted:
            res.blocked = ("no model in an allowed data zone (" + ", ".join(res.zones or ["none"]) + ")")
    if log:
        from llm_config import usage
        usage.record_resolution(
            resolution_id=res.id, task_class=task_class, mode="auto", shadow=shadow,
            profile=res.profile, hints=res.hints,
            route=[{k: e[k] for k in ("endpoint", "model", "reason")} for e in res.route],
            scores=res.scores, excluded=res.excluded, blocked=res.blocked)
    if log:     # a preview must not stop the real build from being logged
        with _memo_lock:
            if len(_memo) > 512:
                _memo.clear()
            _memo[key] = (res, chain)
    return res, chain


def _manual_fallback(task_class: str, res: Resolution, policy: AutoPolicy) -> list:
    """The class's manual route, limited to the allowed zones. quick and
    long_context use only their own entries (inheriting agent's route would
    make the chat router start sending turns there)."""
    from llm_config import store
    if task_class in ("quick", "long_context"):
        chain = store.entries_to_resolved(store.get_routes().get(task_class) or [])
    else:
        chain = store._manual_route(task_class)
    if not chain:
        return []
    prof = policy.profiles.get(res.profile)
    eps = {e.name: e for e in store.list_endpoints()}
    out = []
    for r in chain:
        ep = eps.get(r.endpoint_name)
        if ep is None:
            continue
        row = {"data_zone": store.effective_data_zone(ep), "locality": store.effective_locality(ep),
               "jurisdiction": ep.jurisdiction}
        if _zone_ok(row, res.zones, prof, policy) is None:
            out.append(r)
    return out


def resolve_chain(task_class: str, hints: RouteHints | None = None) -> list:
    """store.resolve_route() in auto mode. Raises RouteBlocked."""
    res, chain = resolve(task_class, hints)
    if res.blocked:
        raise RouteBlocked(task_class, hints or _default_hints(task_class), res.blocked)
    return chain


def last_resolution_id(task_class: str, hints: RouteHints | None = None) -> str | None:
    try:
        return resolve(task_class, hints)[0].id
    except Exception:
        return None


def maybe_shadow(task_class: str, hints: RouteHints | None, chain: list) -> None:
    """Manual mode with shadow on: log what auto would have built."""
    from llm_config.policy import get_policy
    if task_class in NEVER_AUTO or not get_policy().shadow:
        return
    resolve(task_class, hints, shadow=True)


def preview(task_class: str, hints: RouteHints | None = None, *, profile: str | None = None) -> dict:
    """What the engine would build now, without logging it. ``profile``
    tries another routing profile."""
    from dataclasses import replace
    hints = hints or _default_hints(task_class)
    if profile:
        hints = replace(hints, profile=profile)
    res, _chain = resolve(task_class, hints, log=False)
    out = res.public()
    out["mode"] = _mode_now(task_class)
    return out


def _mode_now(task_class: str) -> str:
    from llm_config import context
    return context.effective_mode(task_class)[0]


def clear_cache() -> None:
    with _memo_lock:
        _memo.clear()
    _stats_cache.clear()
