"""Jobs API — list / get / enqueue / cancel / retry / delete."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from jobs.store import get_store, JobNotFound
from jobs.handlers import known_types

logger = logging.getLogger(__name__)
router = APIRouter()


class CreateJobRequest(BaseModel):
    job_type: str
    project_id: str = "default"
    title: str | None = None
    description: str | None = None
    payload: dict[str, Any] | None = None
    timeout_seconds: int | None = None
    max_attempts: int = 1
    schedule_id: str | None = None
    # Per-task routing override: {"mode": "auto"|"manual", "profile",
    # "sensitivity", "urgency"}. Without it the task follows the global
    # routing setting (llm_config/policy.py).
    routing: dict[str, Any] | None = None


ROUTING_PAYLOAD_KEY = "_routing"


def routing_payload(block: dict[str, Any] | None) -> dict[str, Any]:
    """Validated routing block as a payload fragment (HTTP 400 if bad)."""
    if not block:
        return {}
    from llm_config import context
    try:
        context.validate_block(block, source="api")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {ROUTING_PAYLOAD_KEY: {k: v for k, v in block.items() if v is not None}}


@router.get("/jobs")
async def list_jobs(
    project_id: str | None = Query(default=None),
    job_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    include_system: bool = Query(default=True),
    started_within_hours: int | None = Query(default=None, ge=1, le=720),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    statuses = [status] if status else None
    started_within = timedelta(hours=started_within_hours) if started_within_hours else None
    items = get_store().list(
        project_id=project_id, job_type=job_type, statuses=statuses,
        started_within=started_within, include_system=include_system,
        limit=limit, offset=offset,
    )
    return {"jobs": items, "count": len(items), "known_types": known_types()}


def _project_name(project_id: str | None) -> str | None:
    """Display name for the job detail (UI review #32); None if unknown."""
    if not project_id:
        return None
    try:
        from api.projects import _load_projects
        p = _load_projects().get(project_id)
        return (p or {}).get("name") or None
    except Exception:
        return None


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    j = get_store().get_or_none(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    j["project_name"] = _project_name(j.get("project_id"))
    return j


# Job types a client may create directly. Internal types (image_extraction)
# are enqueued by the backend itself with payloads it builds — accepting
# them here would let a request choose payload fields those handlers trust.
CREATABLE_JOB_TYPES = ("autonomous_task", "iteration_loop", "coding_task")


@router.post("/jobs")
async def create_job(req: CreateJobRequest) -> dict[str, Any]:
    if req.job_type not in CREATABLE_JOB_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"job_type must be one of {', '.join(CREATABLE_JOB_TYPES)}",
        )
    payload = dict(req.payload or {})
    payload.update(routing_payload(req.routing))
    return get_store().create(
        job_type=req.job_type, project_id=req.project_id,
        title=req.title, description=req.description,
        payload=payload or req.payload, timeout_seconds=req.timeout_seconds,
        max_attempts=req.max_attempts, schedule_id=req.schedule_id,
    )


class CancelJobRequest(BaseModel):
    reason: str | None = None


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, req: CancelJobRequest | None = None) -> dict[str, str]:
    reason = ((req.reason or "").strip() if req else "") or "Cancelled by the user"
    if not get_store().cancel(job_id, reason=reason):
        raise HTTPException(status_code=400, detail="job not cancellable")
    return {"status": "cancel_requested", "id": job_id}


@router.post("/jobs/{job_id}/rerun")
async def rerun_job(job_id: str) -> dict[str, Any]:
    """Queue a new job with the same type, payload, title, schedule binding
    and timeout as a finished one (completed/failed/cancelled/stalled).
    The original row stays as history; the new one links to it via
    parent_job_id. Returns the new job."""
    try:
        new_job = get_store().rerun(job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail="job not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return new_job

@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str) -> dict[str, str]:
    if not get_store().delete(job_id):
        raise HTTPException(status_code=404, detail="job not found")
    return {"status": "deleted", "id": job_id}
