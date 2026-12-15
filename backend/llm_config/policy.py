"""Auto-routing policy (vault ``llm_auto_policy``).

One switch (``mode``) chooses manual or auto for every task: chat turns,
background jobs and API-submitted tasks. A conversation or an API call can
override it (llm_config/context.py). embed and rerank are never auto.

Stored fields beyond the user's own settings are filled from defaults on
read: the four starter routing profiles, the sensitivity -> data-zone map
and the per-class defaults the engine uses (auto.CLASS_DEFAULTS).
``version`` goes up on every write and is part of the route cache key.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any

from llm_config.models import (
    NEVER_AUTO, TASK_CLASSES, AutoPolicy, ClassPolicy, RouteEntry, RoutingProfile,
)

logger = logging.getLogger(__name__)

POLICY_KEY = "llm_auto_policy"

DEFAULT_PROFILES: dict[str, dict[str, Any]] = {
    "balanced": {"label": "Balanced",
                 "weights": {"quality": 3, "local": 2, "cost": 2, "speed": 1, "reliability": 1}},
    "frugal": {"label": "Frugal",
               "weights": {"cost": 4, "local": 3, "quality": 1, "reliability": 1},
               "max_cost_per_call": 0.02},
    "private": {"label": "Private",
                "weights": {"local": 4, "quality": 2, "reliability": 1},
                "zones": ["local"]},
    "urgent": {"label": "Urgent",
               "weights": {"speed": 4, "quality": 3, "reliability": 2, "cost": 0}},
}

# public and internal: any zone; confidential: local + cloud endpoints you
# mark trusted (data_zone "trusted_cloud"); restricted: local only.
DEFAULT_SENSITIVITY_ZONES: dict[str, list[str]] = {
    "public": ["local", "trusted_cloud", "public_cloud"],
    "internal": ["local", "trusted_cloud", "public_cloud"],
    "confidential": ["local", "trusted_cloud"],
    "restricted": ["local"],
}

# Classes that start pins_only (the chat router would otherwise start
# sending turns there once auto mode gives them candidates).
PINS_ONLY_DEFAULT = ("quick", "long_context")

_lock = threading.Lock()
_cache: tuple[str, AutoPolicy] | None = None


def _vault():
    from secrets.vault import get_vault
    return get_vault()


def _with_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    data = dict(raw or {})
    profiles = {k: dict(v) for k, v in DEFAULT_PROFILES.items()}
    profiles.update(data.get("profiles") or {})
    data["profiles"] = profiles
    zones = {k: list(v) for k, v in DEFAULT_SENSITIVITY_ZONES.items()}
    zones.update(data.get("sensitivity_zones") or {})
    data["sensitivity_zones"] = zones
    classes = dict(data.get("classes") or {})
    for c in PINS_ONLY_DEFAULT:
        classes.setdefault(c, {"pins_only": True})
    data["classes"] = classes
    return data


def get_policy() -> AutoPolicy:
    """Current policy with defaults filled in (cached on the stored text)."""
    global _cache
    raw = _vault().get_secret(POLICY_KEY) or "{}"
    cached = _cache
    if cached and cached[0] == raw:
        return cached[1]
    try:
        stored = json.loads(raw)
        if not isinstance(stored, dict):
            stored = {}
    except json.JSONDecodeError:
        logger.warning("llm_auto_policy corrupt; using defaults (manual mode)")
        stored = {}
    try:
        pol = AutoPolicy.model_validate(_with_defaults(stored))
    except Exception:
        logger.exception("llm_auto_policy invalid; using defaults (manual mode)")
        pol = AutoPolicy.model_validate(_with_defaults({}))
    _cache = (raw, pol)
    return pol


def _validate(pol: AutoPolicy) -> None:
    for name in NEVER_AUTO:
        if name in pol.classes:
            raise ValueError(f"{name} is never auto-routed (switching it corrupts stored vectors); "
                             "remove it from classes")
    for name, prof in pol.profiles.items():
        if any(w < 0 for w in prof.weights.values()):
            raise ValueError(f"profile {name!r}: weights must be >= 0")
    for cls, cp in pol.classes.items():
        if cp.profile and cp.profile not in pol.profiles:
            raise ValueError(f"class {cls!r} uses unknown profile {cp.profile!r}")
        limit = TASK_CLASSES[cls]["max_entries"]
        if len(cp.pins) > limit:
            raise ValueError(f"{cls!r} allows at most {limit} pinned model(s)")
    for jt, p in pol.job_types.items():
        if p.profile and p.profile not in pol.profiles:
            raise ValueError(f"job type {jt!r} uses unknown profile {p.profile!r}")
    for sens in ("public", "internal", "confidential", "restricted"):
        if sens not in pol.sensitivity_zones:
            raise ValueError(f"sensitivity_zones is missing {sens!r}")


def set_policy(update: dict[str, Any], *, replace: bool = False) -> AutoPolicy:
    """Merge ``update`` (top-level keys; ``classes``, ``profiles`` and
    ``job_types`` merge per entry, None deletes one) into the policy, or
    replace it. Seeds pins from the manual routes the first time auto or
    shadow mode is turned on. Raises ValueError."""
    with _lock:
        cur = get_policy().dump()
        if replace:
            data = dict(update)
        else:
            data = dict(cur)
            for k, v in update.items():
                if k in ("classes", "profiles", "job_types") and isinstance(v, dict):
                    merged = dict(data.get(k) or {})
                    for name, entry in v.items():
                        if entry is None:
                            merged.pop(name, None)
                        else:
                            merged[name] = entry
                    data[k] = merged
                elif k == "global" and isinstance(v, dict):
                    data["global"] = {**(data.get("global") or {}), **v}
                else:
                    data[k] = v
        data.pop("version", None)
        for name in NEVER_AUTO:
            if (data.get("classes") or {}).get(name) is not None:
                raise ValueError(f"{name} is never auto-routed (switching it corrupts stored vectors)")
        pol = AutoPolicy.model_validate(_with_defaults(data))
        _validate(pol)
        seeded = bool(cur.get("pins_seeded")) or bool(data.get("pins_seeded"))
        out = pol.dump()
        if (pol.mode == "auto" or pol.shadow) and not seeded:
            out["classes"] = _seed_pins(out.get("classes") or {})
            seeded = True
        out["pins_seeded"] = seeded
        out["version"] = int(cur.get("version") or 0) + 1
        _vault().set_secret(POLICY_KEY, json.dumps(out))
    _changed()
    return get_policy()


def seed_pins(force: bool = True) -> AutoPolicy:
    """(Re)copy each class's current manual route into its pins."""
    with _lock:
        cur = get_policy().dump()
        cur["classes"] = _seed_pins(cur.get("classes") or {}, force=force)
        cur["pins_seeded"] = True
        cur["version"] = int(cur.get("version") or 0) + 1
        _vault().set_secret(POLICY_KEY, json.dumps(cur))
    _changed()
    return get_policy()


def _seed_pins(classes: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Each class's current manual route becomes its pins, so turning auto
    on changes nothing until you remove pins. Classes that inherit (code,
    extract, summarize) get the inherited route; classes that are never
    inherited into (quick, long_context, vision, image_gen) get their own."""
    from llm_config.store import _manual_route, get_routes
    routes = get_routes()
    out = {k: dict(v) for k, v in classes.items()}
    for cls in TASK_CLASSES:
        if cls in NEVER_AUTO:
            continue
        entry = out.setdefault(cls, {})
        if entry.get("pins") and not force:
            continue
        if cls in ("quick", "long_context", "vision", "image_gen"):
            pins = routes.get(cls) or []
        else:
            pins = [{"endpoint": r.endpoint_name, "model": r.model} for r in _manual_route(cls)]
        entry["pins"] = [RouteEntry(**p).model_dump() for p in pins]
    return out


def class_policy(task_class: str) -> ClassPolicy:
    return get_policy().classes.get(task_class) or ClassPolicy()


def profile(name: str) -> RoutingProfile | None:
    return get_policy().profiles.get(name)


def _changed() -> None:
    try:
        from models.provider import reset_provider
        reset_provider()
    except Exception:
        logger.debug("reset_provider after policy change failed", exc_info=True)
