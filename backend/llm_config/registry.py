"""Model registry for auto routing (data/db/llm_registry.db).

What every saved endpoint serves right now and whether auto routing may use
it. Probing an endpoint (on save, at startup, on a schedule and from the
Refresh button) upserts one row per model it lists; a model it stops
listing is kept with present=0 so its opt-in survives a restart of the
server. Capabilities, size and prices live in the layered model profile
(store.get_profile); this module only holds presence, opt-in and health.

Opt-in (who auto routing may pick):
  * an endpoint is a gate: nothing on it is used until it is opted in
    (SavedEndpoint.opted_in);
  * on an opted-in endpoint a model is used when its own switch says so
    (``auto`` 1/0), else when it was admitted — every model present when
    the endpoint was opted in, plus later ones when the endpoint admits new
    models (local endpoints by default, cloud ones never by default).

Health (in memory, reset on restart): three retryable failures in a row
take an endpoint down for two minutes; the next call after that is a
trial. A 429 marks only that model rate-limited (Retry-After or a minute).
A 404 that names the model marks it missing until the next refresh.
Health only demotes candidates in auto routing, it never removes them.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from config import get_settings

logger = logging.getLogger(__name__)

DOWN_AFTER = 3            # consecutive retryable failures
DOWN_SECONDS = 120.0
RATE_LIMIT_DEFAULT = 60.0

_ready_paths: set[str] = set()
_lock = threading.Lock()


def _connect():
    from db_utils import apply_sqlite_pragmas, ClosingConnection
    settings = get_settings()
    settings.db_dir.mkdir(parents=True, exist_ok=True)
    path = str(settings.db_dir / "llm_registry.db")
    conn = sqlite3.connect(path)
    apply_sqlite_pragmas(conn)
    if path not in _ready_paths:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS registry_models (
                endpoint TEXT NOT NULL,
                model TEXT NOT NULL,
                present INTEGER NOT NULL DEFAULT 1,
                first_seen REAL NOT NULL,
                last_seen REAL,
                loaded INTEGER NOT NULL DEFAULT 0,
                admitted INTEGER NOT NULL DEFAULT 0,
                auto INTEGER,
                missing_reason TEXT,
                PRIMARY KEY (endpoint, model)
            );
            CREATE TABLE IF NOT EXISTS endpoint_health (
                endpoint TEXT PRIMARY KEY,
                last_probe REAL,
                probe_ok INTEGER,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS registry_meta (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            );
        """)
        conn.commit()
        _ready_paths.add(path)
    return ClosingConnection(conn)  # type: ignore


# ── Versions (the auto-route cache key) ──────────────────────────

_versions = {"registry": None, "health": 0}


def registry_version() -> int:
    v = _versions["registry"]
    if v is None:
        with _connect() as conn:
            row = conn.execute("SELECT value FROM registry_meta WHERE key='registry_version'").fetchone()
        v = _versions["registry"] = int(row[0]) if row else 0
    return v


def _bump_registry(conn) -> None:
    v = registry_version() + 1
    conn.execute("INSERT INTO registry_meta(key, value) VALUES('registry_version', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (v,))
    _versions["registry"] = v


def health_version() -> int:
    _tick_health()
    return _versions["health"]


# ── Rows ─────────────────────────────────────────────────────────

@dataclass
class RegistryModel:
    endpoint: str
    model: str
    present: bool
    first_seen: float
    last_seen: float | None
    loaded: bool
    admitted: bool
    auto: bool | None
    missing_reason: str | None = None
    opted_in: bool = False          # effective: may auto routing use it
    endpoint_opted_in: bool = False

    def public(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _row(r) -> RegistryModel:
    return RegistryModel(
        endpoint=r[0], model=r[1], present=bool(r[2]), first_seen=r[3], last_seen=r[4],
        loaded=bool(r[5]), admitted=bool(r[6]), auto=None if r[7] is None else bool(r[7]),
        missing_reason=r[8],
    )


def effective_opt_in(row: RegistryModel, endpoint_opted_in: bool) -> bool:
    if not endpoint_opted_in:
        return False
    return row.auto if row.auto is not None else row.admitted


def list_models(endpoint: str | None = None) -> list[RegistryModel]:
    from llm_config import store
    eps = {e.name: e for e in store.list_endpoints()}
    with _connect() as conn:
        q = ("SELECT endpoint, model, present, first_seen, last_seen, loaded, admitted, auto, "
             "missing_reason FROM registry_models")
        args: tuple = ()
        if endpoint:
            q += " WHERE endpoint = ?"
            args = (endpoint,)
        rows = [_row(r) for r in conn.execute(q + " ORDER BY endpoint, model", args)]
    out = []
    for r in rows:
        ep = eps.get(r.endpoint)
        if ep is None:
            continue
        r.endpoint_opted_in = bool(ep.opted_in)
        r.opted_in = effective_opt_in(r, r.endpoint_opted_in)
        out.append(r)
    return out


def get_model(endpoint: str, model: str) -> RegistryModel | None:
    for r in list_models(endpoint):
        if r.model == model:
            return r
    return None


def _changed() -> None:
    _snapshot_cache.clear()
    try:
        from models.provider import reset_provider
        reset_provider()
    except Exception:
        logger.debug("reset_provider after registry change failed", exc_info=True)


def set_opt_in(endpoint: str, model: str, value: bool | None) -> RegistryModel:
    """Per-model switch: True / False, or None to follow the endpoint
    (admitted or not). Turning a model on opts its endpoint in too (without
    admitting the endpoint's other models)."""
    from llm_config import store
    if endpoint not in {e.name for e in store.list_endpoints()}:
        raise KeyError(endpoint)
    now = time.time()
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO registry_models(endpoint, model, present, first_seen, last_seen, auto) "
            "VALUES(?, ?, 1, ?, ?, ?) ON CONFLICT(endpoint, model) DO UPDATE SET auto=excluded.auto",
            (endpoint, model, now, now, None if value is None else int(value)))
        _bump_registry(conn)
        conn.commit()
    if value:
        ep = next(e for e in store.list_endpoints() if e.name == endpoint)
        if not ep.opted_in:
            store.update_endpoint_routing(endpoint, {"opted_in": True})
    _changed()
    row = get_model(endpoint, model)
    assert row is not None
    return row


def opt_in_endpoint(endpoint: str, on: bool) -> int:
    """Opt a whole endpoint in (admitting every model it lists now) or out.
    Per-model switches stay as they are. Returns the admitted count."""
    from llm_config import store
    store.update_endpoint_routing(endpoint, {"opted_in": on})
    n = 0
    with _lock, _connect() as conn:
        if on:
            n = conn.execute("UPDATE registry_models SET admitted = 1 WHERE endpoint = ? AND present = 1",
                             (endpoint,)).rowcount
        _bump_registry(conn)
        conn.commit()
    _changed()
    return n


def bulk(action: str, *, endpoint: str | None = None,
         max_cost_out_per_mtok: float | None = None) -> int:
    """opt_in / opt_out / reset (back to following the endpoint) for every
    present model, optionally on one endpoint and/or only models whose
    output price is above ``max_cost_out_per_mtok`` (unknown prices are
    left alone). Returns the number of models changed."""
    from llm_config import store
    if action not in ("opt_in", "opt_out", "reset"):
        raise ValueError(f"unknown action {action!r}")
    rows = [r for r in list_models(endpoint) if r.present]
    if max_cost_out_per_mtok is not None:
        profs = store.all_profiles([(r.endpoint, r.model) for r in rows])
        rows = [r for r in rows if (profs[(r.endpoint, r.model)][0].cost_out or 0) > max_cost_out_per_mtok
                and profs[(r.endpoint, r.model)][0].cost_out is not None]
    value = {"opt_in": 1, "opt_out": 0, "reset": None}[action]
    with _lock, _connect() as conn:
        for r in rows:
            conn.execute("UPDATE registry_models SET auto = ? WHERE endpoint = ? AND model = ?",
                         (value, r.endpoint, r.model))
        _bump_registry(conn)
        conn.commit()
    if action == "opt_in":
        for name in {r.endpoint for r in rows}:
            ep = next((e for e in store.list_endpoints() if e.name == name), None)
            if ep and not ep.opted_in:
                store.update_endpoint_routing(name, {"opted_in": True})
    _changed()
    return len(rows)


def forget_endpoint(endpoint: str) -> None:
    with _lock, _connect() as conn:
        conn.execute("DELETE FROM registry_models WHERE endpoint = ?", (endpoint,))
        conn.execute("DELETE FROM endpoint_health WHERE endpoint = ?", (endpoint,))
        _bump_registry(conn)
        conn.commit()
    _health.pop(endpoint, None)
    _changed()


# ── Refresh ──────────────────────────────────────────────────────

async def refresh(endpoint: str | None = None) -> dict[str, dict[str, Any]]:
    """Probe saved endpoints (all, or one) and update the registry and the
    advertised profiles. Returns per endpoint:
    {ok, models, advertised, added, gone, error}."""
    from llm_config import probe as _probe, store
    out: dict[str, dict[str, Any]] = {}
    for ep in store.list_endpoints():
        if endpoint and ep.name != endpoint:
            continue
        try:
            res = await _probe.probe_models(base_url=ep.base_url, api_type=ep.api_type,
                                            api_key=store.get_endpoint_api_key(ep.name) or "")
        except Exception as e:
            res = _probe.ProbeResult(ok=False, error=str(e) or type(e).__name__,
                                     base_url=ep.base_url, api_type=ep.api_type)
        out[ep.name] = apply_probe(ep, res, notify=False)
    _changed()
    return out


async def refresh_loop(hours: float) -> None:
    """Refresh every endpoint now, then every ``hours`` (0 = only once).
    Failures are logged and never end the loop."""
    import asyncio
    while True:
        try:
            await refresh()
        except Exception:
            logger.warning("model registry refresh failed", exc_info=True)
        if not hours or hours <= 0:
            return
        await asyncio.sleep(max(60.0, float(hours) * 3600))


def apply_probe(ep, res, *, notify: bool = True) -> dict[str, Any]:
    """Record one probe result: advertised capabilities, registry rows,
    loaded models and probe health. Returns {ok, models, advertised,
    added, gone, error}."""
    from llm_config import store
    if not res.ok:
        logger.info("registry refresh for %s failed: %s", ep.name, res.error)
        _record_probe(ep.name, ok=False, error=res.error)
        out = {"ok": False, "models": 0, "advertised": 0, "added": [], "gone": [], "error": res.error}
    else:
        advertised = store.record_advertised(ep.name, res.capabilities)
        added, gone = _upsert(ep, list(res.models), res.loaded)
        _record_probe(ep.name, ok=True)
        out = {"ok": True, "models": len(res.models), "advertised": advertised,
               "added": added, "gone": gone, "error": None}
    if notify:
        _changed()
    return out


def _upsert(ep, models: list[str], loaded: list[str] | None) -> tuple[list[str], list[str]]:
    from llm_config import store
    now = time.time()
    admit_new = int(bool(ep.opted_in) and store.effective_admit_new(ep))
    listed = set(models)
    with _lock, _connect() as conn:
        have = {r[0]: bool(r[1]) for r in conn.execute(
            "SELECT model, present FROM registry_models WHERE endpoint = ?", (ep.name,))}
        added = sorted(m for m in listed if m not in have)
        gone = sorted(m for m, present in have.items() if present and m not in listed)
        back = sorted(m for m, present in have.items() if not present and m in listed)
        for m in added:
            conn.execute(
                "INSERT INTO registry_models(endpoint, model, present, first_seen, last_seen, admitted) "
                "VALUES(?, ?, 1, ?, ?, ?)", (ep.name, m, now, now, admit_new))
        conn.execute(
            f"UPDATE registry_models SET present = 1, last_seen = ?, missing_reason = NULL "
            f"WHERE endpoint = ? AND model IN ({','.join('?' * len(listed)) or 'NULL'})",
            (now, ep.name, *listed))
        for m in gone:
            conn.execute("UPDATE registry_models SET present = 0, missing_reason = ? "
                         "WHERE endpoint = ? AND model = ?", ("no longer listed by the endpoint", ep.name, m))
        loaded_changed = False
        if loaded is not None:
            ls = set(loaded)
            for m, was in conn.execute("SELECT model, loaded FROM registry_models WHERE endpoint = ?",
                                       (ep.name,)).fetchall():
                now_loaded = int(m in ls)
                if now_loaded != was:
                    loaded_changed = True
                    conn.execute("UPDATE registry_models SET loaded = ? WHERE endpoint = ? AND model = ?",
                                 (now_loaded, ep.name, m))
        if added or gone or back or loaded_changed:
            _bump_registry(conn)
        conn.commit()
    return added, gone


def _record_probe(endpoint: str, *, ok: bool, error: str | None = None) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO endpoint_health(endpoint, last_probe, probe_ok, last_error) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(endpoint) DO UPDATE SET last_probe=excluded.last_probe, "
            "probe_ok=excluded.probe_ok, last_error=COALESCE(excluded.last_error, endpoint_health.last_error)",
            (endpoint, time.time(), int(ok), (error or "")[:300] or None))
        conn.commit()
    if ok:
        _mark_up(endpoint)
    else:
        h = _health.setdefault(endpoint, _Health())
        h.last_error = error
        _go_down(endpoint, h)


def probe_status() -> dict[str, dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT endpoint, last_probe, probe_ok, last_error FROM endpoint_health").fetchall()
    return {r[0]: {"last_probe": r[1], "probe_ok": None if r[2] is None else bool(r[2]),
                   "last_error": r[3]} for r in rows}


# ── Health (circuit breaker, rate limits) ────────────────────────

@dataclass
class _Health:
    state: str = "up"                 # up | down | half_open
    failures: int = 0
    down_until: float = 0.0
    last_ok: float | None = None
    last_error: str | None = None
    rate_limited: dict[str, float] = field(default_factory=dict)   # model -> until
    limits: dict[str, dict] = field(default_factory=dict)          # model -> header values


_health: dict[str, _Health] = {}


def _bump_health() -> None:
    _versions["health"] += 1
    _snapshot_cache.clear()


def _tick_health() -> None:
    """Move expired breakers to half_open and drop expired rate limits."""
    now = time.monotonic()
    for h in _health.values():
        if h.state == "down" and now >= h.down_until:
            h.state = "half_open"
            _bump_health()
        expired = [m for m, until in h.rate_limited.items() if now >= until]
        for m in expired:
            del h.rate_limited[m]
        if expired:
            _bump_health()


def _go_down(endpoint: str, h: _Health) -> None:
    was = h.state
    h.state = "down"
    h.down_until = time.monotonic() + DOWN_SECONDS
    if was != "down":
        logger.warning("endpoint %s marked down for %ds (%s)", endpoint, DOWN_SECONDS, h.last_error)
        _bump_health()


def _mark_up(endpoint: str) -> None:
    h = _health.setdefault(endpoint, _Health())
    h.failures = 0
    h.last_ok = time.time()
    if h.state != "up":
        h.state = "up"
        _bump_health()


def _retry_after(headers: dict | None) -> float:
    try:
        v = float((headers or {}).get("retry-after") or 0)
        return max(1.0, min(v, 3600.0)) if v else RATE_LIMIT_DEFAULT
    except (TypeError, ValueError):
        return RATE_LIMIT_DEFAULT


def record_call(endpoint: str, model: str, *, ok: bool, status: Any = None,
                error: str | None = None, headers: dict | None = None) -> None:
    """Feed one call's outcome into the health state. Best-effort."""
    try:
        h = _health.setdefault(endpoint, _Health())
        if headers:
            _record_limits(h, model, headers)
        if ok:
            _mark_up(endpoint)
            if h.rate_limited.pop(model, None) is not None:
                _bump_health()
            return
        h.last_error = f"{status or ''} {error or ''}".strip()[:300] or None
        code = None
        try:
            code = int(status)
        except (TypeError, ValueError):
            pass
        if code == 429:
            h.rate_limited[model] = time.monotonic() + _retry_after(headers)
            _bump_health()
            return
        if code == 404 and error and model in error:
            _mark_missing(endpoint, model, "the endpoint answered 404 for this model")
            return
        if status == "network" or (code is not None and (code >= 500 or code in (408, 425))):
            h.failures += 1
            if h.state == "half_open" or h.failures >= DOWN_AFTER:
                _go_down(endpoint, h)
    except Exception:
        logger.debug("registry.record_call failed", exc_info=True)


def _record_limits(h: _Health, model: str, headers: dict) -> None:
    keep = {}
    for k in ("x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
              "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens",
              "anthropic-ratelimit-requests-limit", "anthropic-ratelimit-tokens-limit"):
        v = headers.get(k)
        if v is not None:
            try:
                keep[k] = int(float(v))
            except (TypeError, ValueError):
                pass
    if keep:
        h.limits[model] = keep


def _mark_missing(endpoint: str, model: str, reason: str) -> None:
    with _lock, _connect() as conn:
        cur = conn.execute("UPDATE registry_models SET present = 0, missing_reason = ? "
                           "WHERE endpoint = ? AND model = ? AND present = 1", (reason, endpoint, model))
        if cur.rowcount:
            _bump_registry(conn)
        conn.commit()
    _snapshot_cache.clear()


def health(endpoint: str) -> dict[str, Any]:
    _tick_health()
    h = _health.get(endpoint) or _Health()
    now = time.monotonic()
    return {"state": h.state, "failures": h.failures,
            "down_for_s": max(0, int(h.down_until - now)) if h.state == "down" else 0,
            "last_ok": h.last_ok, "last_error": h.last_error,
            "rate_limited": sorted(h.rate_limited), "limits": dict(h.limits)}


def is_down(endpoint: str) -> bool:
    _tick_health()
    h = _health.get(endpoint)
    return bool(h and h.state == "down")


def is_rate_limited(endpoint: str, model: str) -> bool:
    _tick_health()
    h = _health.get(endpoint)
    return bool(h and model in h.rate_limited)


def reset_health() -> None:
    """Tests and the Refresh button."""
    _health.clear()
    _bump_health()


# ── Snapshot for the policy engine ───────────────────────────────

_snapshot_cache: dict[Any, Any] = {}


def invalidate() -> None:
    _snapshot_cache.clear()


def _vault_fingerprint() -> tuple:
    """Endpoints and profiles live in the vault; their raw strings are a
    cheap fingerprint (the vault caches reads)."""
    from secrets.vault import get_vault
    from llm_config import store
    v = get_vault()
    return tuple(v.get_secret(k) or "" for k in (store.ENDPOINTS_KEY, store.PROFILES_KEY,
                                                 store.ADVERTISED_KEY))


def snapshot_key() -> tuple:
    return (registry_version(), health_version(), hash(_vault_fingerprint()))


def snapshot() -> list[dict[str, Any]]:
    """Every registry model joined with its endpoint and layered profile:
    the policy engine's whole input besides the policy itself."""
    key = snapshot_key()
    hit = _snapshot_cache.get(key)
    if hit is not None:
        return hit
    from llm_config import store
    eps = {e.name: e for e in store.list_endpoints()}
    rows = list_models()
    profs = store.all_profiles([(r.endpoint, r.model) for r in rows])
    out = []
    for r in rows:
        ep = eps[r.endpoint]
        prof, _src = profs[(r.endpoint, r.model)]
        out.append({
            "endpoint": r.endpoint, "model": r.model, "present": r.present,
            "loaded": r.loaded, "opted_in": r.opted_in, "auto": r.auto,
            "explicit_opt_out": r.auto is False,
            "locality": store.effective_locality(ep),
            "data_zone": store.effective_data_zone(ep),
            "jurisdiction": ep.jurisdiction,
            "profile": prof,
            "down": is_down(r.endpoint),
            "rate_limited": is_rate_limited(r.endpoint, r.model),
        })
    _snapshot_cache.clear()
    _snapshot_cache[key] = out
    return out
