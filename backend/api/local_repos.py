"""Local code repositories (integrations/local_repos.py) for the Repository tab.

Routes (mounted under /api):
  GET    /projects/{project_id}/local-repos                    list
  POST   /projects/{project_id}/local-repos                    create {name}
  GET    /projects/{project_id}/local-repos/{name}/log         recent commits
  POST   /projects/{project_id}/local-repos/{name}/sync        re-mirror HEAD into artifacts
  POST   /projects/{project_id}/local-repos/{name}/publish     push the history to GitHub and link it
  POST   /projects/{project_id}/local-repos/{name}/unlink      forget the GitHub link (repo stays)

Publishing is a person's action: the agent has no tool for it.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from integrations import local_repos as lr
from utils.paths import check_project_id

logger = logging.getLogger(__name__)
router = APIRouter()


def _project(project_id: str) -> str:
    try:
        return check_project_id(project_id)
    except Exception:
        raise HTTPException(400, "invalid project id")


@router.get("/projects/{project_id}/local-repos")
async def list_local_repos(project_id: str) -> dict[str, Any]:
    return {"repos": await lr.list_repos(_project(project_id))}


class CreateLocalRepo(BaseModel):
    name: str = Field(min_length=1, max_length=63)


@router.post("/projects/{project_id}/local-repos")
async def create_local_repo(project_id: str, req: CreateLocalRepo) -> dict[str, Any]:
    pid = _project(project_id)
    try:
        if lr.exists(pid, req.name):
            raise HTTPException(409, f"A local repo named {req.name!r} already exists.")
        await lr.ensure(pid, req.name)
        return await lr.info(pid, req.name)
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))


@router.get("/projects/{project_id}/local-repos/{name}/log")
async def local_repo_log(project_id: str, name: str, limit: int = 20) -> dict[str, Any]:
    try:
        return {"commits": await lr.log(_project(project_id), name, limit)}
    except lr.LocalRepoError as e:
        raise HTTPException(404, str(e))


@router.post("/projects/{project_id}/local-repos/{name}/sync")
async def sync_local_repo(project_id: str, name: str) -> dict[str, Any]:
    try:
        stats = await lr.sync_to_artifacts(_project(project_id), name, edited_by="user")
    except lr.LocalRepoError as e:
        raise HTTPException(404, str(e))
    return {**stats, "summary": lr.mirror_summary(stats)}


class PublishRequest(BaseModel):
    connection_id: str
    owner: str
    repo: str
    confirm_sensitive: bool = False


@router.post("/projects/{project_id}/local-repos/{name}/publish")
async def publish_local_repo(project_id: str, name: str, req: PublishRequest) -> dict[str, Any]:
    from api.connections import get_connection, get_token, mark_error, mark_used
    from integrations.github import GitHubAuthError, GitHubError, GitHubForbidden, GitHubNotFound
    from integrations.github_push import sensitive_files
    pid = _project(project_id)
    try:
        d = lr.repo_dir(pid, name)
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))
    if not (d / ".git").is_dir():
        raise HTTPException(404, f"No local repo named {name!r} in this project.")
    flagged = sensitive_files(lr.tree_files(d))
    if flagged and not req.confirm_sensitive:
        raise HTTPException(409, {"message": "These files look like they contain credentials.",
                                  "sensitive": flagged})
    conn = get_connection(req.connection_id)
    token = get_token(req.connection_id) if conn else None
    if not token:
        raise HTTPException(400, "GitHub connection not found or has no token; add one in Connections.")
    try:
        res = await lr.publish(pid, name, connection_id=req.connection_id, owner=req.owner,
                               repo=req.repo, token=token)
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))
    except GitHubAuthError as e:
        mark_error(req.connection_id, str(e))
        raise HTTPException(400, f"GitHub rejected the token: {e}")
    except GitHubForbidden as e:
        raise HTTPException(403, f"GitHub refused (the token may lack write access to {req.owner}/{req.repo}): {e}")
    except GitHubNotFound as e:
        raise HTTPException(404, f"GitHub: {req.owner}/{req.repo} not found or not visible to this token ({e}).")
    except GitHubError as e:
        raise HTTPException(400, f"GitHub error: {e}")
    except ValueError as e:                     # owner/repo name validation
        raise HTTPException(400, str(e))
    mark_used(req.connection_id)
    return {**res, "info": await lr.info(pid, name)}


@router.post("/projects/{project_id}/local-repos/{name}/unlink")
async def unlink_local_repo(project_id: str, name: str) -> dict[str, Any]:
    pid = _project(project_id)
    try:
        await lr.unlink(pid, name)
        return await lr.info(pid, name)
    except lr.LocalRepoError as e:
        raise HTTPException(404, str(e))
