"""Per-call routing context for auto mode.

Auto routing needs to know more about a call than its task class: whether
the conversation or API call chose manual or auto, and how sensitive or
urgent the work is. Rather than thread that through every call site, the
chat turn and the job worker set a ``RoutingContext`` for the work they
run; ``get_provider_for`` (and anything it spawns, since asyncio tasks copy
the context) reads it.

Precedence, most specific first: the API call / conversation (this
context), then the job type default, then the class default, then the
policy's ``default_sensitivity`` ("internal").
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Iterator

from llm_config.models import NEVER_AUTO, SENSITIVITIES, URGENCIES, RouteHints


@dataclass(frozen=True)
class RoutingContext:
    mode: str | None = None          # "auto" | "manual" | None (= global setting)
    mode_source: str = "global"      # global | chat | api
    sensitivity: str | None = None
    urgency: str | None = None
    profile: str | None = None
    job_type: str | None = None

    def public(self) -> dict:
        return {"mode": self.mode, "mode_source": self.mode_source,
                "sensitivity": self.sensitivity, "urgency": self.urgency,
                "profile": self.profile, "job_type": self.job_type}


_current: ContextVar[RoutingContext | None] = ContextVar("routing_context", default=None)


def current() -> RoutingContext | None:
    return _current.get()


@contextlib.contextmanager
def use(ctx: RoutingContext | None) -> Iterator[None]:
    token = _current.set(ctx)
    try:
        yield
    finally:
        _current.reset(token)


def set_for_task(ctx: RoutingContext | None):
    """Set without a with-block (returns the reset token)."""
    return _current.set(ctx)


def reset(token) -> None:
    _current.reset(token)


def validate_block(block: dict | None, *, source: str) -> RoutingContext | None:
    """An API call's / conversation's routing block -> RoutingContext.
    Raises ValueError on unknown keys or values."""
    if not block:
        return None
    if not isinstance(block, dict):
        raise ValueError("routing must be an object")
    allowed = {"mode", "sensitivity", "urgency", "profile"}
    extra = set(block) - allowed
    if extra:
        raise ValueError(f"unknown routing field(s): {', '.join(sorted(extra))}")
    mode = block.get("mode")
    if mode not in (None, "auto", "manual"):
        raise ValueError("routing.mode must be auto or manual")
    sens = block.get("sensitivity")
    if sens is not None and sens not in SENSITIVITIES:
        raise ValueError(f"routing.sensitivity must be one of {', '.join(SENSITIVITIES)}")
    urg = block.get("urgency")
    if urg is not None and urg not in URGENCIES:
        raise ValueError(f"routing.urgency must be one of {', '.join(URGENCIES)}")
    prof = block.get("profile")
    if prof is not None:
        from llm_config.policy import get_policy
        if prof not in get_policy().profiles:
            raise ValueError(f"unknown routing profile {prof!r}")
    return RoutingContext(mode=mode, mode_source=source, sensitivity=sens,
                          urgency=urg, profile=prof)


def effective_mode(task_class: str) -> tuple[str, str]:
    """(mode, source) for a call of ``task_class`` now. embed and rerank
    are always manual."""
    if task_class in NEVER_AUTO:
        return "manual", "fixed"
    ctx = current()
    if ctx is not None and ctx.mode in ("auto", "manual"):
        return ctx.mode, ctx.mode_source
    from llm_config.policy import get_policy
    return get_policy().mode, "global"


def hints_for(task_class: str, *, est_tokens: int | None = None,
              need_vision: bool = False) -> RouteHints:
    """RouteHints for a call of ``task_class`` under the current context."""
    from llm_config.policy import get_policy
    pol = get_policy()
    ctx = current() or RoutingContext()
    cls = pol.classes.get(task_class)
    jt = pol.job_types.get(ctx.job_type) if ctx.job_type else None
    sensitivity = (ctx.sensitivity
                   or (jt.sensitivity if jt else None)
                   or (cls.sensitivity if cls else None)
                   or pol.default_sensitivity)
    urgency = (ctx.urgency
               or (jt.urgency if jt else None)
               or (cls.urgency if cls else None)
               or ("background" if ctx.job_type else "normal"))
    profile = ctx.profile or (jt.profile if jt else None)
    return RouteHints(est_tokens=est_tokens, need_vision=need_vision,
                      sensitivity=sensitivity, urgency=urgency, profile=profile)


def with_job(ctx: RoutingContext | None, job_type: str) -> RoutingContext:
    base = ctx or RoutingContext(mode_source="global")
    return replace(base, job_type=job_type)
