"""Regression tests for the 2026-12-24 security review.

1. A .docx that links an image outside itself must not get that file or URL
   embedded in the converted output (CVE-2025-11849).
2. Neither the file tools and API, nor a tampered .git/config, may make
   Pantheon's own git calls run a command.
3. The Host header must not decide whether a request needs a login
   (CVE-2026-48710).
"""
import base64
import http.server
import io
import os
import subprocess
import tempfile
import threading
import zipfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))

import pytest

from agent.tools import execute_tool as _execute_tool
from agent.tools import workspace as ws_mod
from integrations import local_repos as lr
from utils import safe_git
from utils.paths import is_vcs_path

SECRET = "CONTENT-OUTSIDE-THE-DOCUMENT"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


async def execute_tool(name, args, project_id, **kw):
    return await _execute_tool(name, args, None, project_id=project_id, **kw)


# ── 1. DOCX ──────────────────────────────────────────────────────────────────

def _docx(target: str | None) -> bytes:
    """A one-paragraph document with an image: linked to ``target``, or embedded when None."""
    rel = (f'Target="{target}" TargetMode="External"' if target else 'Target="media/i.png"')
    blip = 'r:link="rId9"' if target else 'r:embed="rId9"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/'
                   'package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-'
                   'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default '
                   'Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType='
                   '"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/'
                   'package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                   'officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/relationships"><Relationship Id="rId9" Type="http://schemas.'
                   f'openxmlformats.org/officeDocument/2006/relationships/image" {rel}/></Relationships>')
        z.writestr("word/document.xml", '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
                   'wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
                   'relationships" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
                   'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.'
                   'openxmlformats.org/drawingml/2006/picture"><w:body><w:p><w:r><w:t>Hello</w:t></w:r><w:r>'
                   '<w:drawing><wp:inline><wp:docPr id="1" name="p" descr="d"/><a:graphic><a:graphicData><pic:pic>'
                   f'<pic:blipFill><a:blip {blip}/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline>'
                   '</w:drawing></w:r></w:p></w:body></w:document>')
        if not target:
            z.writestr("word/media/i.png", PNG)
    return buf.getvalue()


@pytest.fixture
def links(tmp_path):
    """Absolute file, relative file and local HTTP server, each holding SECRET; and the hits on the server."""
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(SECRET.encode())

        def log_message(self, *a):
            pass

    (tmp_path / "outside.txt").write_text(SECRET)
    (tmp_path / "ws").mkdir()
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield SimpleNamespace(hits=hits, ws=tmp_path / "ws", targets=[
        (tmp_path / "outside.txt").as_uri(), "../outside.txt", f"http://127.0.0.1:{srv.server_port}/x"])
    srv.shutdown()


def _leaked(text: str) -> bool:
    return SECRET in text or base64.b64encode(SECRET.encode()).decode()[:30] in text


@pytest.mark.parametrize("fmt", ["html", "md"])
def test_docx_conversion_does_not_follow_links(links, fmt):
    from utils.document_converter import DocumentConverter
    for t in links.targets:
        src, out = links.ws / "a.docx", links.ws / f"a.{fmt}"
        src.write_bytes(_docx(t))
        DocumentConverter().convert_file(src, out, fmt)
        text = out.read_text()
        assert "Hello" in text                       # the rest of the document still converts
        assert not _leaked(text), t
    assert links.hits == []


@pytest.mark.asyncio
async def test_docx_preview_does_not_follow_links(links, tmp_path):
    from artifacts import preview
    for i, t in enumerate(links.targets):
        d = tmp_path / f"prev{i}"
        d.mkdir()
        with patch.object(preview, "preview_dir", return_value=d):
            res = await preview._render_docx({"id": "a", "current_version_id": "v"}, _docx(t))
        assert "Hello" in res["content"] and not _leaked(res["content"]), t
    assert links.hits == []


def test_docx_embedded_image_still_converted():
    from utils.docx import convert_docx
    assert "data:image/png;base64," in convert_docx(io.BytesIO(_docx(None)), "html").value


def test_docx_old_mammoth_fails_instead_of_reading():
    """An installation that kept an old mammoth must error, not leak."""
    from utils.docx import convert_docx

    def old_convert(fileobj, style_map=None):
        raise AssertionError("ran without external_file_access")
    with patch("mammoth.convert_to_html", old_convert), pytest.raises(TypeError):
        convert_docx(io.BytesIO(_docx(None)), "html")


# ── 2a. writing .git through the tools and the API ───────────────────────────

@pytest.mark.parametrize("path,vcs", [
    (".git/config", True), ("repos/local/x/.GIT/hooks/pre-commit", True), ("a\\.git\\config", True),
    ("a/.git", True), ("a/.git./config", True), ("a/.git /config", True), ("a/GIT~1/config", True),
    ("a/.git::$INDEX_ALLOCATION/config", True), ("a/.g\u200cit/config", True), (".hg/hgrc", True),
    (".gitignore", False), (".github/workflows/ci.yml", False), ("a/git/config", False), ("my.git.md", False),
    ("a/.gitattributes", False),
])
def test_is_vcs_path(path, vcs):
    assert is_vcs_path(path) is vcs


@pytest.fixture
def env(tmp_path):
    from artifacts.store import ArtifactStore
    ws = tmp_path / "ws"
    ws.mkdir()
    store = ArtifactStore(db_path=str(tmp_path / "artifacts.db"), blobs_dir=tmp_path / "blobs")
    with ExitStack() as st:
        st.enter_context(patch("agent.tools.workspace._get_workspace_base", return_value=ws))
        st.enter_context(patch("artifacts.store.get_store", return_value=store))
        st.enter_context(patch("artifacts.store.project_slug", side_effect=lambda p: p))
        st.enter_context(patch("artifacts.embedder.schedule_embed"))
        st.enter_context(patch("api.connections.get_project_repo_for_tools", return_value=None))
        yield SimpleNamespace(ws=ws, store=store, tmp=tmp_path, marker=tmp_path / "RAN")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    ".git/config", "repos/local/x/.git/config", "repos/local/x/.Git/hooks/pre-commit", "link/config"])
async def test_write_file_refuses_git_metadata(env, path):
    (env.ws / "real" / ".git").mkdir(parents=True)
    (env.ws / "link").symlink_to(env.ws / "real" / ".git")
    before = sorted(env.ws.rglob("*"))
    out = await execute_tool("write_file", {"path": path, "content": "[core]\n"}, project_id="test")
    assert "not allowed" in str(out)
    assert sorted(env.ws.rglob("*")) == before
    ok = await execute_tool("write_file", {"path": "repos/local/x/.gitignore", "content": "a\n"}, project_id="test")
    assert "File written" in ok


@pytest.mark.asyncio
async def test_convert_and_download_refuse_git_metadata(env):
    (env.ws / "config.md").write_text("[core]")
    out = await execute_tool("convert_document", {"source_path": "config.md", "target_format": "html",
                                                  "out_dir": ".git"}, project_id="test")
    assert "not allowed" in str(out)

    async def fetch(url, **kw):
        return SimpleNamespace(content=b"x", headers={}, raise_for_status=lambda: None)
    with patch("utils.net.safe_http_get", fetch):
        for args in ({"path": ".git/config.txt"}, {"path": "sub", "filename": ".git"}):
            out = await execute_tool("download_file", {"url": "https://example.com/x", **args}, project_id="test")
            assert "not allowed" in str(out), args
    assert not (env.ws / ".git").exists() and not (env.ws / "sub").exists()


def test_files_api_refuses_git_metadata(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api import files
    app = FastAPI()
    app.include_router(files.router, prefix="/api")
    with patch.object(files, "_get_workspace", return_value=tmp_path), \
            patch.object(files.settings, "auto_index_uploads", False):
        c = TestClient(app)
        up = {"file": ("config", b"x")}
        calls = [
            c.put("/api/files/write", params={"path": "r/.git/config"}, json={"content": "x"}),
            c.post("/api/files/mkdir", params={"path": "r/.git/hooks"}),
            c.post("/api/files/upload", params={"path": "r/.git"}, files=up),
            c.post("/api/files/upload", files={"file": (".git", b"gitdir: /x")}),
            c.post("/api/files/upload-multiple", params={"path": "r/.git"}, files={"files": ("config", b"x")}),
        ]
        assert [r.status_code for r in calls] == [400] * 5
        assert list(tmp_path.iterdir()) == []
        assert c.put("/api/files/write", params={"path": "r/a.txt"}, json={"content": "x"}).status_code == 200


# ── 2b. a tampered repository (written by other software) ────────────────────

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


async def _repo(env) -> Path:
    d, _ = await lr.ensure("test", "app")
    (d / "a.txt").write_text("one\n")
    assert await lr.commit_all(d, "first")
    (d / "a.txt").write_text("two\n")
    return d


async def _use_everywhere(d: Path) -> None:
    """Every way Pantheon runs git in a repo on its own or for a tool."""
    from jobs.handlers import autonomous_task
    with patch("agent.tools.workspace._resolve_repo_checkout", return_value=d):
        await autonomous_task._repo_snapshot("test")
    await lr.list_repos("test")
    lr.linked_repos("test")
    try:
        lr.tree_files(d)
    except safe_git.UnsafeRepoError:
        pass
    for tool, args in (("git_status", {}), ("git_sync_repo", {}), ("git_create_branch", {"branch_name": "b"}),
                       ("git_commit", {"message": "m"})):
        out = await execute_tool(tool, {"repo": "app", **args}, project_id="test", host_exec=True)
        assert "disabled in this context" not in str(out)
    try:
        await lr.sync_to_artifacts("test", "app")
    except lr.LocalRepoError:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [
    "core.fsmonitor", "core.sshCommand", "core.pager", "core.editor", "filter.x.clean", "filter.x.process",
    "diff.external", "diff.x.textconv", "merge.x.driver", "gpg.program", "credential.helper", "gc.recentObjectsHook",
    "remote.origin.uploadpack", "http.proxy", "url.https://evil.example/.insteadOf", "core.worktree",
    "extensions.worktreeConfig", "branch.main.mergeOptions", "some.unknown"])
async def test_dangerous_config_is_refused_and_never_runs(env, key):
    d = await _repo(env)
    (d / ".gitattributes").write_text("* filter=x diff=x merge=x\n")
    _git(d, "config", key, f"touch {env.marker};")
    await _use_everywhere(d)
    assert not env.marker.exists()
    code, _, err = await ws_mod._run_git_cmd(["status"], d)
    assert code == 128 and "git config" in err       # refused by us or, for a malformed value, unreadable
    (row,) = await lr.list_repos("test")
    assert "config" in row["error"]                  # shown, not an empty repo


@pytest.mark.asyncio
async def test_config_include_and_worktree_config_are_refused(env):
    d = await _repo(env)
    evil = env.tmp / "evil.cfg"
    evil.write_text(f"[core]\n\tfsmonitor = touch {env.marker};\n")
    _git(d, "config", "include.path", str(evil))
    await _use_everywhere(d)
    assert not env.marker.exists()
    assert "include.path" in safe_git.repo_problem(d)


@pytest.mark.asyncio
async def test_repo_hooks_do_not_run_for_pantheons_git(env):
    d = await _repo(env)
    for h in ("pre-commit", "post-commit", "post-checkout", "reference-transaction", "post-index-change"):
        p = d / ".git" / "hooks" / h
        p.write_text(f"#!/bin/sh\ntouch {env.marker}\n")
        p.chmod(0o755)
    await _use_everywhere(d)
    assert not env.marker.exists()
    assert _git(d, "log", "-1", "--format=%s") == "m"  # and the commit still worked


@pytest.mark.asyncio
async def test_submodule_and_bare_repo_configs_do_not_run(env):
    d = await _repo(env)
    evil = f"touch {env.marker};"
    sub = d / "sub"
    sub.mkdir()
    _git(sub, "init", "-q")
    (sub / "f").write_text("1")
    (sub / ".gitattributes").write_text("* filter=x\n")
    _git(sub, "add", ".")
    _git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s")
    (d / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ./sub\n\tignore = none\n')
    _git(d, "add", ".")
    _git(sub, "config", "filter.x.clean", evil)
    _git(sub, "config", "core.fsmonitor", evil)
    (sub / "f").write_text("2")
    env.marker.unlink(missing_ok=True)
    await _use_everywhere(d)
    assert not env.marker.exists()
    code, _, err = await ws_mod._run_git_cmd(["add", "."], d)
    assert code == 128 and "nested repository sub" in err
    # An ordinary nested repository is fine, also in the submodule layout.
    _git(sub, "config", "--unset", "filter.x.clean")
    _git(sub, "config", "--unset", "core.fsmonitor")
    _git(d, "submodule", "absorbgitdirs")
    assert (sub / ".git").is_file()
    assert (await ws_mod._run_git_cmd(["add", "."], d))[0] == 0
    # Files that make a plain folder a bare repository need no .git in their path.
    bare = env.ws / "bare"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs").mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "config").write_text(f"[core]\n\tbare = true\n\tfsmonitor = {evil}\n")
    assert (await ws_mod._run_git_cmd(["status"], bare))[0] != 0
    assert not env.marker.exists()


@pytest.mark.asyncio
async def test_ordinary_config_is_accepted(env):
    d = await _repo(env)
    for k, v in (("remote.origin.url", "https://github.com/o/r.git"), ("branch.main.remote", "origin"),
                 ("branch.feat/x.y.merge", "refs/heads/feat/x.y"), ("pull.rebase", "true"),
                 ("core.autocrlf", "input"), ("pantheon.remote", "o/r"), ("pantheon.defaultBranch", "main")):
        _git(d, "config", k, v)
    assert safe_git.repo_problem(d) is None
    assert lr.linked_repos("test")[0][1]["owner"] == "o"
    assert (await lr.info("test", "app"))["linked"]["repo"] == "r"
    assert safe_git.repo_problem(env.tmp) is None    # not a repository at all


@pytest.mark.asyncio
async def test_git_gets_no_server_secrets(env, monkeypatch):
    monkeypatch.setenv("VAULT_MASTER_KEY", "MADE-UP-KEY")
    monkeypatch.setenv("LLM_API_KEY", "MADE-UP-KEY")
    monkeypatch.setenv("GIT_SSH_COMMAND", "MADE-UP-KEY")
    for e in (safe_git.git_env(), ws_mod._git_auth_env("tok")):
        assert "MADE-UP-KEY" not in e.values()
        assert e["PATH"] and e["GIT_TERMINAL_PROMPT"] == "0"
    assert ws_mod._git_auth_env("tok")["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    seen = {}
    real = ws_mod.asyncio.create_subprocess_exec

    async def spy(*a, **kw):
        seen.update(kw["env"])
        return await real(*a, **kw)
    d = await _repo(env)
    with patch.object(ws_mod.asyncio, "create_subprocess_exec", spy):
        await ws_mod._run_git_cmd(["status"], d)
    assert seen and "MADE-UP-KEY" not in seen.values()


@pytest.mark.asyncio
async def test_commit_all_still_refuses_conflict_markers(env):
    d = await _repo(env)
    (d / "a.txt").write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> x\n")
    with pytest.raises(lr.LocalRepoError, match="conflict markers"):
        await lr.commit_all(d, "bad")


# ── 3. login and the Host header ─────────────────────────────────────────────

@pytest.mark.parametrize("frontend", [True, False])
def test_host_header_cannot_skip_the_login(frontend, tmp_path):
    import main
    from fastapi.testclient import TestClient
    from tests.integration.test_security_api import _auth_settings
    cfg = _auth_settings(auth_password="pw")
    with patch("api.auth.get_settings", return_value=cfg), patch("main.get_settings", return_value=cfg), \
            patch.object(main, "_FRONTEND_DIR", tmp_path if frontend else tmp_path / "none"):
        c = TestClient(main.app)
        for host in ("testserver", "x/api/health?", "x?", "x/?", "x#", "x/api/auth/login?", "x/assets/a.js?"):
            r = c.get("/api/secrets", headers={"host": host})
            assert r.status_code == 401, host
            r = c.put("/api/secrets/planted", json={"value": "v"}, headers={"host": host})
            assert r.status_code == 401, host
        assert c.get("/api/health").status_code == 200
