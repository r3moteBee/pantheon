"""Local code repositories: coding projects stored in Pantheon itself.

A local repo is a real git repository inside the project workspace at
``repos/local/<name>/``. The git tools, ``run_command`` and coding tasks work
in it exactly like in a GitHub checkout, and every commit is mirrored into the
artifact store under ``<project slug>/<name>/`` (``sync_to_artifacts``), so the
code shows on the Artifacts page with version history, downloads as a zip and
can be built with run_build. Nothing leaves the instance until the user
publishes the repo to GitHub (``publish``, the GitHub button on its Artifacts folder), which pushes the
whole history and links the repo to that GitHub repository; from then on
``git_push_pr(repo=...)`` opens PRs there.

The link is kept in the repo's own git config (``pantheon.remote``,
``pantheon.connection``, ``pantheon.defaultBranch``) and ``remote.origin.url``
(always the token-free https URL; credentials go in via ``_git_auth_env``).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent.tools import workspace as _ws
from utils import safe_git
from utils.paths import is_vcs_path, is_within

logger = logging.getLogger(__name__)

LOCAL_DIR = "local"                       # <workspace>/repos/local/<name>/
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
MAX_MIRROR_FILES = 2000                   # files mirrored per sync
MAX_MIRROR_BYTES = 5 * 1024 * 1024        # per file (the artifact store's text limit)
_SOURCE_KIND = "local_repo"
_AUTHOR = ["-c", "user.name=Pantheon Agent", "-c", "user.email=agent@pantheon.local"]


class LocalRepoError(Exception):
    """A user-facing problem with a local repo (bad name, missing repo, push refused…)."""


# ── names and paths ─────────────────────────────────────────────────────────

def validate_name(name: str | None) -> str:
    n = (name or "").strip().strip("/")
    if not _NAME_RE.match(n) or n.endswith(".git") or ".." in n:
        raise LocalRepoError(
            f"Invalid local repo name {name!r}: use 1-63 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit (e.g. 'MazeGame').")
    return n


def suggest_name(text: str | None) -> str:
    """A repo name from a task title: 'Maze Game Development' -> 'maze-game-development'."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", (text or "").strip().lower()).strip("-")[:40].strip("-")
    return s or "code"


def local_root(project_id: str | None) -> Path:
    return _ws._get_workspace_base(project_id) / "repos" / LOCAL_DIR


def repo_dir(project_id: str | None, name: str) -> Path:
    n = validate_name(name)
    root = local_root(project_id)
    d = root / n
    if not is_within(d, root) or d.resolve() == root.resolve():
        raise LocalRepoError(f"Local repo path escapes the workspace: {name}")
    return d


def exists(project_id: str | None, name: str) -> bool:
    try:
        return (repo_dir(project_id, name) / ".git").is_dir()
    except LocalRepoError:
        return False


def names(project_id: str | None) -> list[str]:
    """Local repo names in the project (sorted). Never raises."""
    try:
        root = local_root(project_id)
        if not root.is_dir():
            return []
        return sorted(p.name for p in root.iterdir()
                      if p.is_dir() and not p.is_symlink() and (p / ".git").is_dir() and _NAME_RE.match(p.name))
    except Exception:
        logger.debug("listing local repos failed for %s", project_id, exc_info=True)
        return []


def workspace_rel(project_id: str | None, name: str) -> str:
    return f"repos/{LOCAL_DIR}/{validate_name(name)}"


def artifact_prefix(project_id: str | None, name: str) -> str:
    from artifacts.store import project_slug
    return f"{project_slug(project_id or 'default')}/{validate_name(name)}/"


async def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    return await _ws._run_git_cmd(args, cwd, env=env)


async def _git_ok(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    code, out, err = await _git(args, cwd, env)
    if code != 0:
        raise LocalRepoError(f"git {args[0]} failed: {err or out}")
    return out


# ── create / inspect ────────────────────────────────────────────────────────

async def ensure(project_id: str | None, name: str) -> tuple[Path, bool]:
    """Open the local repo, creating it (branch main, one empty commit) if needed.
    Returns (path, created)."""
    d = repo_dir(project_id, name)
    if (d / ".git").is_dir():
        _ws._install_precommit_hook(d)
        return d, False
    if d.exists() and any(d.iterdir()):
        raise LocalRepoError(f"{workspace_rel(project_id, name)}/ exists but is not a git repository.")
    d.mkdir(parents=True, exist_ok=True)
    await _git_ok(["init", "-q", "-b", "main"], d)
    await _git_ok(["config", "user.email", "agent@pantheon.local"], d)
    await _git_ok(["config", "user.name", "Pantheon Agent"], d)
    _ws._install_precommit_hook(d)
    await _git_ok(["commit", "-q", "--allow-empty", "-m", f"Create {d.name}"], d)
    return d, True


async def _config(d: Path, key: str) -> str | None:
    code, out, _ = await _git(["config", "--get", key], d)
    return (out.strip() or None) if code == 0 else None


async def link(d: Path) -> dict[str, str] | None:
    """The GitHub repo this local repo was published to, or None."""
    remote = await _config(d, "pantheon.remote")
    if not remote or "/" not in remote:
        return None
    owner, repo = remote.split("/", 1)
    return {"owner": owner, "repo": repo,
            "connection_id": await _config(d, "pantheon.connection") or "",
            "default_branch": await _config(d, "pantheon.defaultBranch") or "main"}


def link_sync(d: Path) -> dict[str, str] | None:
    """link() for synchronous callers (api.connections.get_project_repo_for_tools)."""
    try:
        out = safe_git.run_git(["config", "--get-regexp", r"^pantheon\."], d, text=True, timeout=10).stdout
    except Exception:
        return None
    cfg = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    remote = cfg.get("pantheon.remote", "")
    if "/" not in remote:
        return None
    owner, repo = remote.split("/", 1)
    return {"owner": owner, "repo": repo, "connection_id": cfg.get("pantheon.connection", ""),
            "default_branch": cfg.get("pantheon.defaultbranch") or cfg.get("pantheon.defaultBranch") or "main"}


def linked_repos(project_id: str | None) -> list[tuple[str, dict[str, str]]]:
    """(name, link) for every local repo linked to GitHub. Never raises."""
    out = []
    for n in names(project_id):
        try:
            lk = link_sync(local_root(project_id) / n)
        except Exception:
            lk = None
        if lk:
            out.append((n, lk))
    return out


async def _write_link(d: Path, *, connection_id: str, owner: str, repo: str, default_branch: str) -> None:
    await _git_ok(["config", "pantheon.remote", f"{owner}/{repo}"], d)
    await _git_ok(["config", "pantheon.connection", connection_id], d)
    await _git_ok(["config", "pantheon.defaultBranch", default_branch], d)
    url = remote_url(owner, repo)
    code, _, _ = await _git(["remote", "get-url", "origin"], d)
    await _git_ok(["remote", "set-url" if code == 0 else "add", "origin", url], d)


async def info(project_id: str | None, name: str) -> dict[str, Any]:
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    problem = await asyncio.to_thread(safe_git.repo_problem, d)
    if problem:                                        # say so, don't show an empty repo
        raise LocalRepoError(problem)
    _, branch, _ = await _git(["branch", "--show-current"], d)
    _, head, _ = await _git(["log", "-1", "--format=%h%x09%cI%x09%s"], d)
    sha, date, subject = (head.split("\t", 2) + ["", "", ""])[:3]
    _, count, _ = await _git(["rev-list", "--count", "HEAD"], d)
    _, files, _ = await _git(["ls-files"], d)
    _, dirty, _ = await _git(["status", "--porcelain"], d)
    return {"name": d.name, "path": workspace_rel(project_id, d.name) + "/",
            "artifact_folder": artifact_prefix(project_id, d.name),
            "branch": branch.strip() or "(detached)",
            "head": {"sha": sha, "date": date, "subject": subject},
            "commits": int(count) if count.strip().isdigit() else 0,
            "files": len([f for f in files.splitlines() if f.strip()]),
            "dirty": bool(dirty.strip()), "linked": await link(d)}


async def list_repos(project_id: str | None) -> list[dict[str, Any]]:
    out = []
    for n in names(project_id):
        try:
            out.append(await info(project_id, n))
        except Exception as e:
            out.append({"name": n, "error": str(e)})
    return out


async def log(project_id: str | None, name: str, limit: int = 20) -> list[dict[str, str]]:
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    limit = max(1, min(int(limit or 20), 200))
    _, out, _ = await _git(["log", f"-{limit}", "--format=%h%x09%cI%x09%an%x09%s"], d)
    rows = []
    for line in out.splitlines():
        sha, date, author, subject = (line.split("\t", 3) + ["", "", "", ""])[:4]
        rows.append({"sha": sha, "date": date, "author": author, "subject": subject})
    return rows


async def commit_all(d: Path, message: str) -> bool:
    """Commit every change in the working tree. False when there was nothing to commit."""
    _, dirty, _ = await _git(["status", "--porcelain"], d)
    if not dirty.strip():
        return False
    await _git_ok(["add", "-A"], d)
    # Repo hooks don't run for Pantheon's own commits, so check here what the
    # pre-commit guard checks for run_command and people.
    code, hits, _ = await _git(["grep", "--cached", "-nE", "^(<{7}|>{7})( |$)"], d)
    if code == 0 and hits.strip():
        raise LocalRepoError("Refusing to commit unresolved merge-conflict markers:\n" + hits[:1500])
    await _git_ok([*_AUTHOR, "commit", "-q", "-m", message], d)
    return True


# ── artifact mirror ─────────────────────────────────────────────────────────

def _content_type(path: str, data: bytes) -> str:
    from agent.tools.artifacts import _EXT_TYPES
    ext = Path(path).suffix.lower()
    if ext in _EXT_TYPES:
        return _EXT_TYPES[ext]
    try:
        data.decode("utf-8")
        return "text/plain"
    except UnicodeDecodeError:
        return "application/octet-stream"


async def sync_to_artifacts(project_id: str | None, name: str, *, edited_by: str = "local-repo") -> dict[str, Any]:
    """Mirror the checked-out commit (HEAD) into artifacts under <slug>/<name>/.

    Unchanged files are skipped (sha256), changed ones get a new artifact
    version, files gone from HEAD are removed if this mirror created them.
    Uncommitted edits are not mirrored: commit first."""
    from artifacts.store import get_store
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    project = project_id or "default"
    prefix = artifact_prefix(project, d.name)
    _, head, _ = await _git(["rev-parse", "--short", "HEAD"], d)
    code, tree, err = await _git(["ls-tree", "-r", "-z", "--long", "HEAD"], d)
    if code != 0:
        raise LocalRepoError(f"git ls-tree failed: {err}")
    entries = []
    for rec in tree.split("\0"):
        if not rec.strip():
            continue
        meta, _, path = rec.partition("\t")
        parts = meta.split()
        if len(parts) < 4 or parts[1] != "blob":
            continue                                   # submodules, symlinks are mode 120000 blobs (kept)
        size = int(parts[3]) if parts[3].isdigit() else 0
        entries.append((path, parts[2], size))
    store = get_store()
    stats = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0, "skipped": [], "head": head.strip(),
             "folder": prefix}
    keep: set[str] = set()
    for path, blob_sha, size in entries:
        if len(keep) >= MAX_MIRROR_FILES:
            stats["skipped"].append(f"{path} (over {MAX_MIRROR_FILES} files)")
            continue
        if size > MAX_MIRROR_BYTES:
            stats["skipped"].append(f"{path} ({size:,} bytes)")
            continue
        proc = await asyncio.create_subprocess_exec(
            *safe_git.git_argv(["cat-file", "blob", blob_sha]), cwd=str(d), env=safe_git.git_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        data, _ = await proc.communicate()
        if proc.returncode != 0:
            stats["skipped"].append(f"{path} (unreadable)")
            continue
        apath = prefix + path
        keep.add(apath)
        existing = store.get_by_path(project, apath)
        sha = hashlib.sha256(data).hexdigest()
        src = {"kind": _SOURCE_KIND, "repo": d.name, "commit": stats["head"]}
        # The folder is the repo: files already there (made before it became a
        # repo, or pushed from it) are adopted, so deleting them in git removes them.
        owned = existing and (existing.get("source") or {}).get("kind") == _SOURCE_KIND
        if existing and existing.get("sha256") == sha:
            if not owned:
                store.set_source(existing["id"], src)
            stats["unchanged"] += 1
            continue
        ctype = _content_type(path, data)
        try:
            if existing:
                store.update(existing["id"], content=data, edited_by=edited_by,
                             edit_summary=f"{d.name} @ {stats['head']}")
                if not owned:
                    store.set_source(existing["id"], src)
                stats["updated"] += 1
            else:
                store.create(project_id=project, path=apath, content=data, content_type=ctype,
                             title=path.rsplit("/", 1)[-1], tags=["code", f"repo:{d.name}"],
                             source=src, edited_by=edited_by)
                stats["created"] += 1
        except ValueError as e:                        # e.g. over the text size limit
            stats["skipped"].append(f"{path} ({e})")
    for a in store.list(project_id=project, path_prefix=prefix, limit=10_000):
        src = a.get("source") or {}
        if (a["path"].startswith(prefix) and a["path"] not in keep
                and src.get("kind") == _SOURCE_KIND and src.get("repo") == d.name):
            store.soft_delete(a["id"])
            stats["removed"] += 1
    return stats


def mirror_summary(stats: dict[str, Any]) -> str:
    bits = [f"{stats[k]} {k}" for k in ("created", "updated", "removed") if stats.get(k)]
    s = f"artifacts {stats['folder']} at {stats['head']}: " + (", ".join(bits) or "no changes")
    if stats.get("skipped"):
        s += f"; skipped {len(stats['skipped'])} (" + "; ".join(stats["skipped"][:5]) + ")"
    return s


# ── publish to GitHub ───────────────────────────────────────────────────────

def remote_url(owner: str, repo: str) -> str:
    """Token-free clone URL of a GitHub repo (tests point it at a local bare repo)."""
    return f"https://github.com/{owner}/{repo}.git"


def tree_files(d: Path) -> dict[str, bytes]:
    """Working-tree copies of the tracked files (for the credential check before a publish)."""
    out = safe_git.run_git(["ls-files", "-z"], d).stdout
    files = {}
    for rel in out.decode(errors="replace").split("\0"):
        p = d / rel
        if rel and p.is_file() and not p.is_symlink() and p.stat().st_size <= MAX_MIRROR_BYTES:
            files[rel] = p.read_bytes()
    return files


async def publish(project_id: str | None, name: str, *, connection_id: str, owner: str, repo: str,
                  token: str) -> dict[str, Any]:
    """Push the local repo's history to GitHub and link the two.

    Empty GitHub repo: the current branch is pushed as its default branch.
    Repo that already holds this history (published before): the current
    branch goes up as a new branch with a PR. Repo with unrelated history:
    its default branch is merged into a new branch (--allow-unrelated-histories)
    and that branch is pushed with a PR; a conflicting merge is aborted."""
    from integrations.github import GitHubClient, validate_owner, validate_repo_name
    validate_owner(owner)
    validate_repo_name(repo)
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    _ws._scrub_git_config(d)
    url = remote_url(owner, repo)
    env = _ws._git_auth_env(token)
    client = GitHubClient(token)
    meta = await client.get_repo(owner, repo)
    default = meta.get("default_branch") or "main"
    _, cur, _ = await _git(["branch", "--show-current"], d)
    cur = cur.strip()
    if not cur:
        raise LocalRepoError("The local repo is on a detached HEAD; check out a branch first.")
    _, dirty, _ = await _git(["status", "--porcelain"], d)
    if dirty.strip():
        raise LocalRepoError("The local repo has uncommitted changes; commit them first.")

    def _redact(s: str) -> str:
        return s.replace(token, "********") if token else s

    code, refs, err = await _git(["ls-remote", "--heads", url], d, env)
    if code != 0:
        raise LocalRepoError(f"Could not reach {owner}/{repo}: {_redact(err or refs)}")
    result: dict[str, Any] = {"owner": owner, "repo": repo, "default_branch": default,
                              "html_url": f"https://github.com/{owner}/{repo}"}
    if not refs.strip():
        code, out, err = await _git(["push", url, f"HEAD:refs/heads/{default}"], d, env)
        if code != 0:
            raise LocalRepoError(f"Push failed: {_redact(err or out)}")
        result.update({"mode": "initial", "branch": default, "pr_url": None})
    else:
        code, out, err = await _git(["fetch", "-q", url, f"+refs/heads/{default}:refs/remotes/origin/{default}"], d, env)
        if code != 0:
            raise LocalRepoError(f"Fetch failed: {_redact(err or out)}")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        branch = f"pantheon/{d.name}-{stamp}"
        related = (await _git(["merge-base", "HEAD", f"origin/{default}"], d))[0] == 0
        await _git_ok(["checkout", "-q", "-b", branch], d)
        mode = "branch"
        try:
            if not related:
                code, out, err = await _git(
                    [*_AUTHOR, "merge", "--no-edit", "--allow-unrelated-histories", "-m",
                     f"Merge {owner}/{repo}@{default} into {d.name}", f"origin/{default}"], d)
                if code != 0:
                    await _git(["merge", "--abort"], d)
                    raise LocalRepoError(
                        f"{owner}/{repo} already has files that conflict with this repo ({_redact(err or out)[:300]}). "
                        "Publish to an empty repository (Create new) or resolve it in a coding task.")
                mode = "merged-unrelated"
            code, out, err = await _git(["push", url, f"{branch}:refs/heads/{branch}"], d, env)
            if code != 0:
                raise LocalRepoError(f"Push failed: {_redact(err or out)}")
        except BaseException:
            await _git(["checkout", "-q", cur], d)
            await _git(["branch", "-D", branch], d)
            raise
        await _git(["checkout", "-q", cur], d)
        if mode == "merged-unrelated":                 # bring the merge onto the local branch too
            await _git(["merge", "-q", "--ff-only", branch], d)
        pr = await client.create_pr(owner, repo, title=f"Publish {d.name} from Pantheon", head=branch,
                                    base=default, body=f"Local repo `{d.name}` published from Pantheon.")
        result.update({"mode": mode, "branch": branch, "pr_url": pr.get("html_url"),
                       "pr_number": pr.get("number")})
    await _write_link(d, connection_id=connection_id, owner=owner, repo=repo, default_branch=default)
    await _git(["fetch", "-q", "origin"], d, env)
    return result


async def unlink(project_id: str | None, name: str) -> None:
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    for key in ("pantheon.remote", "pantheon.connection", "pantheon.defaultBranch"):
        await _git(["config", "--unset", key], d)
    await _git(["remote", "remove", "origin"], d)


# ── connect (clone) / pull / adopt a folder ─────────────────────────────────

async def clone(project_id: str | None, name: str, *, connection_id: str, owner: str, repo: str,
                token: str | None) -> dict[str, Any]:
    """Clone a GitHub repo into a new local repo folder, linked to it, and mirror it to artifacts."""
    from integrations.github import GitHubClient, validate_owner, validate_repo_name
    validate_owner(owner)
    validate_repo_name(repo)
    d = repo_dir(project_id, name)
    if d.exists():
        raise LocalRepoError(f"A local repo or folder named {d.name!r} already exists in this project.")
    default = "main"
    if token:
        try:
            default = (await GitHubClient(token).get_repo(owner, repo)).get("default_branch") or "main"
        except Exception as e:
            raise LocalRepoError(f"Could not read {owner}/{repo} on GitHub: {e}")
    env = _ws._git_auth_env(token)
    d.parent.mkdir(parents=True, exist_ok=True)
    code, out, err = await _git(["clone", "-q", remote_url(owner, repo), str(d)], d.parent, env)
    if code != 0:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
        msg = (err or out).replace(token, "********") if token else (err or out)
        raise LocalRepoError(f"Clone of {owner}/{repo} failed: {msg}")
    await _finish_import(d, connection_id=connection_id, owner=owner, repo=repo, default_branch=default)
    stats = await sync_to_artifacts(project_id, d.name, edited_by="user")
    return {"name": d.name, "mirror": mirror_summary(stats)}


async def _finish_import(d: Path, *, connection_id: str, owner: str, repo: str, default_branch: str) -> None:
    await _git_ok(["config", "user.email", "agent@pantheon.local"], d)
    await _git_ok(["config", "user.name", "Pantheon Agent"], d)
    _ws._scrub_git_config(d)
    _ws._install_precommit_hook(d)
    await _write_link(d, connection_id=connection_id, owner=owner, repo=repo, default_branch=default_branch)
    code, _, _ = await _git(["rev-parse", "--verify", "-q", "HEAD"], d)
    if code != 0:                                   # empty GitHub repo: give it a first commit
        await _git_ok(["checkout", "-q", "-b", default_branch], d)
        await _git_ok([*_AUTHOR, "commit", "-q", "--allow-empty", "-m", f"Create {d.name}"], d)


async def pull(project_id: str | None, name: str, token: str | None) -> dict[str, Any]:
    """Fetch the linked GitHub repo and fast-forward the current branch, then re-mirror."""
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        raise LocalRepoError(f"No local repo named {name!r} in this project.")
    lk = await link(d)
    if not lk:
        raise LocalRepoError(f"{d.name} is not linked to GitHub.")
    env = _ws._git_auth_env(token)
    code, out, err = await _git(["fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*"], d, env)
    if code != 0:
        msg = (err or out).replace(token, "********") if token else (err or out)
        raise LocalRepoError(f"Fetch from {lk['owner']}/{lk['repo']} failed: {msg}")
    _, branch, _ = await _git(["branch", "--show-current"], d)
    branch = branch.strip()
    note = ""
    if branch and (await _git(["rev-parse", "--verify", "-q", f"origin/{branch}"], d))[0] == 0:
        code, out, err = await _git(["merge", "-q", "--ff-only", f"origin/{branch}"], d)
        note = (f"{branch} is up to date with GitHub" if code == 0 else
                f"{branch} has local commits that aren't on GitHub, so it was left as it is")
    else:
        note = f"{branch or 'HEAD'} has no matching branch on GitHub; fetched only"
    stats = await sync_to_artifacts(project_id, d.name, edited_by="user")
    return {"note": note, "mirror": mirror_summary(stats)}


async def from_folder(project_id: str | None, name: str) -> dict[str, Any]:
    """Make the top-level artifact folder <slug>/<name>/ a local repo: its files become the first commit."""
    from artifacts.store import get_store
    project = project_id or "default"
    name = validate_name(name)
    if exists(project, name):
        raise LocalRepoError(f"{name} is already a repo.")
    store = get_store()
    prefix = artifact_prefix(project, name)
    rows = [a for a in store.list(project_id=project, path_prefix=prefix, limit=MAX_MIRROR_FILES + 1)
            if a["path"].startswith(prefix)]
    if not rows:
        raise LocalRepoError(f"No artifacts in {prefix}.")
    if len(rows) > MAX_MIRROR_FILES:
        raise LocalRepoError(f"{prefix} has more than {MAX_MIRROR_FILES} files.")
    d, _ = await ensure(project, name)
    for a in rows:
        full = store.get(a["id"])
        rel = full["path"][len(prefix):]
        target = (d / rel).resolve()
        if not is_within(target, d) or is_vcs_path(target.relative_to(d.resolve()).as_posix()):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if full.get("content") is not None:
            target.write_text(full["content"], encoding="utf-8")
        elif full.get("blob_path"):
            target.write_bytes(store._load_blob(full["blob_path"]))
    await commit_all(d, f"Import {name} from Artifacts")
    stats = await sync_to_artifacts(project, name, edited_by="user")
    return {"name": name, "files": len(rows), "mirror": mirror_summary(stats)}


# ── migration: project repo bindings -> linked repo folders ──────────────────

_MIGRATE_LOCKS: dict[str, Any] = {}


async def migrate_binding(project_id: str) -> str | None:
    """Locked per project: startup and the lazy calls in the tools can overlap."""
    lock = _MIGRATE_LOCKS.setdefault(project_id, asyncio.Lock())
    async with lock:
        return await _migrate_binding(project_id)


async def _migrate_binding(project_id: str) -> str | None:
    """Turn the project's old GitHub binding (api/connections project_repo_bindings)
    into a linked local repo: the existing checkout repos/<owner>__<repo>/ is moved
    if there is one, else the repo is cloned. The binding row is removed only once
    that worked, so a failure (GitHub unreachable) is retried next time. Returns
    the repo folder name, or None when there was nothing to migrate."""
    import shutil
    from api.connections import _connect, get_project_binding, get_token
    b = get_project_binding(project_id)
    if not b:
        return None
    owner, repo = b["owner"], b["repo"]
    default = b.get("default_branch") or "main"
    cands = [repo, f"{repo}-{owner}"]
    name = None
    for c in cands:
        try:
            c = validate_name(c[:63])
        except LocalRepoError:
            continue
        d = repo_dir(project_id, c)
        if (d / ".git").is_dir():
            lk = link_sync(d)
            if lk and (lk["owner"], lk["repo"]) == (owner, repo):
                name = c                          # already migrated (crash before the row was deleted)
                break
            continue
        if not d.exists():
            name = c
            break
    if not name:
        raise LocalRepoError(f"No free folder name for {owner}/{repo}.")
    d = repo_dir(project_id, name)
    if not (d / ".git").is_dir():
        old = _ws._get_workspace_base(project_id) / "repos" / f"{owner}__{repo}"
        if (old / ".git").is_dir() and not old.is_symlink():
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(d))
            await _finish_import(d, connection_id=b["connection_id"], owner=owner, repo=repo, default_branch=default)
        else:
            token = get_token(b["connection_id"]) if b.get("connection_id") else None
            env = _ws._git_auth_env(token)
            d.parent.mkdir(parents=True, exist_ok=True)
            code, out, err = await _git(["clone", "-q", remote_url(owner, repo), str(d)], d.parent, env)
            if code != 0:
                shutil.rmtree(d, ignore_errors=True)
                msg = (err or out).replace(token, "********") if token else (err or out)
                raise LocalRepoError(f"Clone of {owner}/{repo} failed: {msg}")
            await _finish_import(d, connection_id=b["connection_id"], owner=owner, repo=repo, default_branch=default)
    try:
        await sync_to_artifacts(project_id, name, edited_by="migration")
    except Exception:
        logger.warning("migrate_binding: mirroring %s failed for project %s", name, project_id, exc_info=True)
    with _connect() as conn:
        conn.execute("DELETE FROM project_repo_bindings WHERE project_id = ?", (project_id,))
    logger.info("Migrated repo binding %s/%s of project %s to repo folder %s", owner, repo, project_id, name)
    return name


async def ensure_migrated(project_id: str | None) -> None:
    """migrate_binding for one project, never raising (tools call it lazily)."""
    try:
        await migrate_binding(project_id or "default")
    except Exception:
        logger.warning("repo binding migration failed for %s (will retry)", project_id, exc_info=True)


async def migrate_all() -> list[str]:
    """Migrate every project's binding (startup). Never raises."""
    try:
        from api.connections import _connect
        with _connect() as conn:
            pids = [r[0] for r in conn.execute("SELECT project_id FROM project_repo_bindings").fetchall()]
    except Exception:
        logger.warning("repo binding migration: could not list bindings", exc_info=True)
        return []
    done = []
    for pid in pids:
        try:
            n = await migrate_binding(pid)
            if n:
                done.append(f"{pid}:{n}")
        except Exception:
            logger.warning("repo binding migration failed for %s (will retry)", pid, exc_info=True)
    return done
