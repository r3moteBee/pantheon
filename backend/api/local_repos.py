"""Repo folders (integrations/local_repos.py) for the Artifacts page.

Routes (mounted under /api):
  GET    /projects/{project_id}/local-repos                    list
  POST   /projects/{project_id}/local-repos                    create {name}
  GET    /projects/{project_id}/local-repos/{name}/log         recent commits
  POST   /projects/{project_id}/local-repos/{name}/sync        re-mirror HEAD into artifacts
  POST   /projects/{project_id}/local-repos/{name}/publish     push the history to GitHub and link it
  POST   /projects/{project_id}/local-repos/{name}/unlink      forget the GitHub link (repo stays)
  POST   /projects/{project_id}/local-repos/{name}/pull        fetch + fast-forward a linked repo, re-mirror
  POST   /projects/{project_id}/local-repos/clone              connect a GitHub repo: clone it as a linked repo folder
  POST   /projects/{project_id}/local-repos/from-folder        make the artifact folder <slug>/<name>/ a repo

Publishing and connecting are a person's actions: the agent has no tool for them.
Old project repo bindings are migrated to linked repo folders when the list is read.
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
    pid = _project(project_id)
    await lr.ensure_migrated(pid)
    return {"repos": await lr.list_repos(pid)}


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


def _token_for(connection_id: str) -> str:
    from api.connections import get_connection, get_token
    token = get_token(connection_id) if get_connection(connection_id) else None
    if not token:
        raise HTTPException(400, "GitHub connection not found or has no token; add one in Connections.")
    return token


class CloneRequest(BaseModel):
    connection_id: str
    owner: str
    repo: str
    name: str | None = None


@router.post("/projects/{project_id}/local-repos/clone")
async def clone_repo(project_id: str, req: CloneRequest) -> dict[str, Any]:
    from api.connections import mark_used
    pid = _project(project_id)
    token = _token_for(req.connection_id)
    try:
        res = await lr.clone(pid, req.name or req.repo, connection_id=req.connection_id, owner=req.owner,
                             repo=req.repo, token=token)
    except (lr.LocalRepoError, ValueError) as e:
        raise HTTPException(400, str(e).replace(token, "********"))
    mark_used(req.connection_id)
    return {**res, "info": await lr.info(pid, res["name"])}


@router.post("/projects/{project_id}/local-repos/{name}/pull")
async def pull_repo(project_id: str, name: str) -> dict[str, Any]:
    pid = _project(project_id)
    try:
        d = lr.repo_dir(pid, name)
        lk = await lr.link(d) if (d / ".git").is_dir() else None
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))
    if not lk:
        raise HTTPException(400, f"{name} is not linked to GitHub.")
    token = _token_for(lk["connection_id"]) if lk.get("connection_id") else None
    try:
        res = await lr.pull(pid, name, token)
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))
    return {**res, "info": await lr.info(pid, name)}


class FromFolderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=63)


@router.post("/projects/{project_id}/local-repos/from-folder")
async def repo_from_folder(project_id: str, req: FromFolderRequest) -> dict[str, Any]:
    pid = _project(project_id)
    try:
        res = await lr.from_folder(pid, req.name)
    except lr.LocalRepoError as e:
        raise HTTPException(400, str(e))
    return {**res, "info": await lr.info(pid, res["name"])}
