"""Per-call LLM routing log (data/db/llm_calls.db).

One row per attempt — a call that falls back writes one failed row per
skipped model plus the final one. This is the evidence base for tuning
routes (and for a later per-turn router): latency, error rate and token
use per task class and model.
"""
from __future__ import annotations

import logging
import sqlite3
import statistics
import time
from typing import Any

from config import get_settings

logger = logging.getLogger(__name__)

RETENTION_DAYS = 30

# Outcome of a routed chat turn — what phase-3 tuning learns from.
_DECISION_OUTCOME_COLUMNS = (
    ("decision_id", "TEXT"),
    ("latency_ms", "INTEGER"),
    ("iterations", "INTEGER"),
    ("tool_calls", "INTEGER"),
    ("tool_errors", "INTEGER"),
    ("truncated", "INTEGER"),
    ("stream_error", "INTEGER"),
    ("corrected", "INTEGER DEFAULT 0"),
    ("rating", "INTEGER"),
)
_last_prune = 0.0
_ready_paths: set[str] = set()


def _connect():
    from db_utils import apply_sqlite_pragmas, ClosingConnection
    settings = get_settings()
    settings.db_dir.mkdir(parents=True, exist_ok=True)
    path = str(settings.db_dir / "llm_calls.db")
    conn = sqlite3.connect(path)
    apply_sqlite_pragmas(conn)
    if path not in _ready_paths:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS llm_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                task_class TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                model TEXT NOT NULL,
                operation TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                ok INTEGER NOT NULL,
                status TEXT,
                error TEXT,
                latency_ms INTEGER,
                prompt_tokens INTEGER,
                completion_tokens INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls(ts);
            CREATE TABLE IF NOT EXISTS route_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                session_id TEXT,
                task_class TEXT NOT NULL,
                rule TEXT NOT NULL,
                reason TEXT,
                endpoint TEXT,
                model TEXT,
                served_model TEXT,
                message_chars INTEGER,
                est_tokens INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_route_decisions_ts ON route_decisions(ts);
            CREATE TABLE IF NOT EXISTS route_resolutions (
                id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                task_class TEXT NOT NULL,
                mode TEXT NOT NULL,
                shadow INTEGER NOT NULL DEFAULT 0,
                profile TEXT,
                hints_json TEXT,
                route_json TEXT,
                scores_json TEXT,
                excluded_json TEXT,
                blocked TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_route_resolutions_ts ON route_resolutions(ts);
        """)
        # Auto routing: which resolution served a call / a turn.
        for table in ("llm_calls", "route_decisions"):
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if "resolution_id" not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN resolution_id TEXT")
        # Phase 3 outcome columns (added to existing DBs in place).
        have = {r[1] for r in conn.execute("PRAGMA table_info(route_decisions)")}
        for col, typ in _DECISION_OUTCOME_COLUMNS:
            if col not in have:
                conn.execute(f"ALTER TABLE route_decisions ADD COLUMN {col} {typ}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_route_decisions_did ON route_decisions(decision_id)")
        conn.commit()
        _ready_paths.add(path)
    return ClosingConnection(conn)  # type: ignore


def record(
    *, task_class: str, endpoint: str, model: str, operation: str, attempt: int,
    ok: bool, latency_ms: int, status: str | None = None, error: str | None = None,
    prompt_tokens: int | None = None, completion_tokens: int | None = None,
    resolution_id: str | None = None,
) -> None:
    """Best-effort — logging must never break an LLM call."""
    global _last_prune
    try:
        now = time.time()
        with _connect() as conn:
            conn.execute(
                """INSERT INTO llm_calls (ts, task_class, endpoint, model, operation,
                       attempt, ok, status, error, latency_ms, prompt_tokens, completion_tokens,
                       resolution_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now, task_class, endpoint, model, operation, attempt, int(ok),
                 status, (error or "")[:300] or None, latency_ms, prompt_tokens, completion_tokens,
                 resolution_id),
            )
            if now - _last_prune > 3600:
                conn.execute("DELETE FROM llm_calls WHERE ts < ?", (now - RETENTION_DAYS * 86400,))
                conn.execute("DELETE FROM route_decisions WHERE ts < ?", (now - RETENTION_DAYS * 86400,))
                conn.execute("DELETE FROM route_resolutions WHERE ts < ?", (now - RETENTION_DAYS * 86400,))
                _last_prune = now
            conn.commit()
    except Exception:
        logger.debug("llm usage record failed", exc_info=True)


def summary(hours: float = 24.0) -> dict[str, Any]:
    """Per (task_class, endpoint, model) stats over the last ``hours``."""
    since = time.time() - hours * 3600
    with _connect() as conn:
        rows = conn.execute(
            """SELECT task_class, endpoint, model, attempt, ok, status, error,
                      latency_ms, prompt_tokens, completion_tokens
               FROM llm_calls WHERE ts >= ?""",
            (since,),
        ).fetchall()
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for (cls, ep, model, attempt, ok, status, error, lat, pt, ct) in rows:
        g = groups.setdefault((cls, ep, model), {
            "task_class": cls, "endpoint": ep, "model": model,
            "calls": 0, "errors": 0, "served_as_fallback": 0,
            "latencies": [], "prompt_tokens": 0, "completion_tokens": 0,
            "last_error": None,
        })
        g["calls"] += 1
        if ok:
            if attempt > 0:
                g["served_as_fallback"] += 1
            if lat is not None:
                g["latencies"].append(lat)
        else:
            g["errors"] += 1
            g["last_error"] = f"{status or ''} {error or ''}".strip() or None
        g["prompt_tokens"] += pt or 0
        g["completion_tokens"] += ct or 0
    out = []
    for g in groups.values():
        lats = g.pop("latencies")
        g["p50_ms"] = int(statistics.median(lats)) if lats else None
        g["p95_ms"] = int(sorted(lats)[max(0, int(len(lats) * 0.95) - 1)]) if lats else None
        out.append(g)
    out.sort(key=lambda g: (g["task_class"], -g["calls"]))
    return {"hours": hours, "rows": out}


def record_decision(
    *, session_id: str | None, task_class: str, rule: str, reason: str,
    endpoint: str = "", model: str = "", served_model: str | None = None,
    message_chars: int = 0, est_tokens: int = 0, decision_id: str | None = None,
    outcome: dict[str, Any] | None = None, resolution_id: str | None = None,
) -> None:
    """One row per routed chat turn (best-effort). ``outcome`` carries
    latency_ms, iterations, tool_calls, tool_errors, truncated, stream_error."""
    o = outcome or {}
    try:
        with _connect() as conn:
            conn.execute(
                """INSERT INTO route_decisions (ts, session_id, task_class, rule, reason,
                       endpoint, model, served_model, message_chars, est_tokens,
                       decision_id, latency_ms, iterations, tool_calls, tool_errors,
                       truncated, stream_error, resolution_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (time.time(), session_id, task_class, rule, (reason or "")[:300],
                 endpoint, model, served_model, message_chars, est_tokens,
                 decision_id, o.get("latency_ms"), o.get("iterations"), o.get("tool_calls"),
                 o.get("tool_errors"), int(bool(o.get("truncated"))), int(bool(o.get("stream_error"))),
                 resolution_id),
            )
            conn.commit()
    except Exception:
        logger.debug("route decision record failed", exc_info=True)


def mark_corrected(decision_id: str) -> None:
    """The user's next move said the routed turn went wrong."""
    try:
        with _connect() as conn:
            conn.execute("UPDATE route_decisions SET corrected = 1 WHERE decision_id = ?", (decision_id,))
            conn.commit()
    except Exception:
        logger.debug("mark_corrected failed", exc_info=True)


def set_rating(decision_id: str, rating: int) -> bool:
    """Thumbs up (1) / down (-1) / clear (0) from the chat UI."""
    with _connect() as conn:
        cur = conn.execute("UPDATE route_decisions SET rating = ? WHERE decision_id = ?",
                           (rating or None, decision_id))
        conn.commit()
        return cur.rowcount > 0


def decision_rows(hours: float = 24.0 * 7) -> list[dict[str, Any]]:
    """Raw routed-turn rows (with outcomes) for tuning."""
    since = time.time() - hours * 3600
    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM route_decisions WHERE ts >= ? ORDER BY ts", (since,)
        ).fetchall()
    return [dict(r) for r in rows]


def decision_summary(hours: float = 24.0) -> dict[str, Any]:
    """Chat-router decisions grouped by (task_class, rule) over ``hours``."""
    since = time.time() - hours * 3600
    with _connect() as conn:
        rows = conn.execute(
            """SELECT task_class, rule, COUNT(*), MAX(ts),
                      SUM(CASE WHEN served_model IS NOT NULL AND served_model != model THEN 1 ELSE 0 END)
               FROM route_decisions WHERE ts >= ?
               GROUP BY task_class, rule ORDER BY COUNT(*) DESC""",
            (since,),
        ).fetchall()
    return {"hours": hours, "rows": [
        {"task_class": c, "rule": r, "turns": n, "last_ts": ts, "fell_back": fb or 0}
        for c, r, n, ts, fb in rows
    ]}


# ── Auto routing ─────────────────────────────────────────────────

def record_resolution(*, resolution_id: str, task_class: str, mode: str, shadow: bool,
                      profile: str | None, hints: dict, route: list[dict], scores: list[dict],
                      excluded: dict, blocked: str | None = None) -> None:
    """One row each time the policy engine builds a route (not per call)."""
    import json
    try:
        with _connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO route_resolutions (id, ts, task_class, mode, shadow, profile,
                       hints_json, route_json, scores_json, excluded_json, blocked)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (resolution_id, time.time(), task_class, mode, int(shadow), profile,
                 json.dumps(hints), json.dumps(route), json.dumps(scores[:20]),
                 json.dumps(excluded), blocked),
            )
            conn.commit()
    except Exception:
        logger.debug("route resolution record failed", exc_info=True)


def resolutions(hours: float = 24.0, *, task_class: str | None = None,
                shadow: bool | None = None, limit: int = 200) -> list[dict[str, Any]]:
    import json
    since = time.time() - hours * 3600
    q = "SELECT * FROM route_resolutions WHERE ts >= ?"
    args: list[Any] = [since]
    if task_class:
        q += " AND task_class = ?"
        args.append(task_class)
    if shadow is not None:
        q += " AND shadow = ?"
        args.append(int(shadow))
    q += " ORDER BY ts DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    for r in rows:
        for k in ("hints_json", "route_json", "scores_json", "excluded_json"):
            r[k.removesuffix("_json")] = json.loads(r.pop(k) or "null")
        r["shadow"] = bool(r["shadow"])
    return rows


def model_stats(hours: float = 24.0) -> dict[tuple[str, str], dict[str, Any]]:
    """Per (endpoint, model) over ``hours``: calls, error rate, p50 latency,
    output tokens per second, average tokens per call and the last
    minute's calls and tokens (rate-limit headroom). The policy engine's
    speed, reliability and cost inputs."""
    now = time.time()
    since = now - hours * 3600
    with _connect() as conn:
        rows = conn.execute(
            """SELECT endpoint, model, ok, status, latency_ms, prompt_tokens, completion_tokens, ts
               FROM llm_calls WHERE ts >= ?""", (since,)).fetchall()
    acc: dict[tuple[str, str], dict[str, Any]] = {}
    for ep, model, ok, status, lat, pt, ct, ts in rows:
        a = acc.setdefault((ep, model), {"calls": 0, "errors": 0, "lat": [], "tps": [],
                                         "pt": 0, "ct": 0, "ok_calls": 0,
                                         "calls_1m": 0, "tokens_1m": 0})
        a["calls"] += 1
        if ts >= now - 60:
            a["calls_1m"] += 1
            a["tokens_1m"] += (pt or 0) + (ct or 0)
        if not ok:
            # rate limits say nothing about the model's reliability
            if str(status) != "429":
                a["errors"] += 1
            continue
        a["ok_calls"] += 1
        a["pt"] += pt or 0
        a["ct"] += ct or 0
        if lat:
            a["lat"].append(lat)
            if ct:
                a["tps"].append(ct / (lat / 1000))
    out = {}
    for k, a in acc.items():
        n = a["ok_calls"]
        out[k] = {
            "calls": a["calls"], "errors": a["errors"],
            "error_rate": a["errors"] / a["calls"] if a["calls"] else 0.0,
            "p50_ms": int(statistics.median(a["lat"])) if a["lat"] else None,
            "tokens_per_s": round(statistics.median(a["tps"]), 1) if a["tps"] else None,
            "avg_prompt_tokens": a["pt"] / n if n else None,
            "avg_completion_tokens": a["ct"] / n if n else None,
            "calls_1m": a["calls_1m"], "tokens_1m": a["tokens_1m"],
        }
    return out


def class_token_averages(hours: float = 24.0 * 7) -> dict[str, tuple[float, float]]:
    """task_class -> (avg prompt tokens, avg completion tokens) for
    successful calls: the "typical call" the cost factor prices."""
    since = time.time() - hours * 3600
    with _connect() as conn:
        rows = conn.execute(
            """SELECT task_class, AVG(prompt_tokens), AVG(completion_tokens)
               FROM llm_calls WHERE ts >= ? AND ok = 1 AND prompt_tokens IS NOT NULL
               GROUP BY task_class""", (since,)).fetchall()
    return {c: (float(p or 0), float(o or 0)) for c, p, o in rows}


def spend(hours: float = 24.0) -> dict[str, Any]:
    """Estimated spend from token counts and each model's profile prices,
    per class, per model and per day. Models with no price count as
    unpriced (their calls are listed, their cost is not guessed)."""
    from llm_config import store
    since = time.time() - hours * 3600
    with _connect() as conn:
        rows = conn.execute(
            """SELECT task_class, endpoint, model, date(ts, 'unixepoch', 'localtime'),
                      COUNT(*), SUM(COALESCE(prompt_tokens, 0)), SUM(COALESCE(completion_tokens, 0))
               FROM llm_calls WHERE ts >= ? GROUP BY 1, 2, 3, 4""", (since,)).fetchall()
    profs = store.all_profiles(sorted({(ep, m) for _, ep, m, *_ in rows}))
    by_class: dict[str, float] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_day: dict[str, float] = {}
    total = 0.0
    unpriced_calls = 0
    for cls, ep, model, day, n, pt, ct in rows:
        prof = profs[(ep, model)][0]
        key = f"{ep}/{model}"
        m = by_model.setdefault(key, {"endpoint": ep, "model": model, "calls": 0,
                                      "prompt_tokens": 0, "completion_tokens": 0, "cost": None})
        m["calls"] += n
        m["prompt_tokens"] += pt
        m["completion_tokens"] += ct
        if prof.cost_in is None and prof.cost_out is None:
            unpriced_calls += n
            continue
        cost = (pt * (prof.cost_in or 0) + ct * (prof.cost_out or 0)) / 1_000_000
        m["cost"] = round((m["cost"] or 0) + cost, 6)
        by_class[cls] = by_class.get(cls, 0.0) + cost
        by_day[day] = by_day.get(day, 0.0) + cost
        total += cost
    return {
        "hours": hours, "total": round(total, 4), "unpriced_calls": unpriced_calls,
        "by_class": {k: round(v, 4) for k, v in sorted(by_class.items())},
        "by_day": {k: round(v, 4) for k, v in sorted(by_day.items())},
        "by_model": sorted(by_model.values(), key=lambda m: -(m["cost"] or 0)),
    }
