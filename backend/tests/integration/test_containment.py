"""Limits that must hold where the action happens, not only where it is offered:
restricted turns, OAuth tokens and the server they belong to, /task from a chat
app, the environment of child processes, and what shown content may load."""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))

from mcp_client import oauth  # noqa: E402

BACKEND = Path(__file__).resolve().parents[2]
FRONTEND = BACKEND.parent / "frontend"


# ── A turn limited to some tools runs only those ─────────────────────────────

class _Prov:
    """Round 1 calls the given tools, whatever was offered; round 2 answers."""
    model, task_class = "m", "agent"

    def __init__(self, *calls):
        self.calls, self.seen = list(calls), []

    async def chat(self, messages, tools=None, stream=True, **kw):
        self.seen.append([dict(m) for m in messages])
        calls, self.calls = self.calls, []
        for i, name in enumerate(calls):
            yield {"type": "tool_call", "id": f"t{i}", "name": name, "args": {"path": "x", "content": "y", "url": "u"}}
        if not calls:
            yield {"type": "text_delta", "content": "answer"}
        yield {"type": "done"}

    async def chat_complete(self, messages, tools=None, **kw):
        self.seen.append([dict(m) for m in messages])
        calls, self.calls = self.calls, []
        return {"content": "" if calls else "answer",
                "tool_calls": [{"id": f"t{i}", "name": n, "args": {"path": "x", "content": "y", "url": "u"}}
                               for i, n in enumerate(calls)]}


async def _run(only_tools, *calls):
    from agent.core import AgentCore
    ran = []

    async def fake_execute(tool_name, tool_args, **kw):
        ran.append(tool_name)
        return "ok"
    prov = _Prov(*calls)
    agent = AgentCore(provider=prov, memory_manager=None, project_id="p", session_id="s", only_tools=only_tools)
    with patch("agent.core.execute_tool", fake_execute):
        events = [e async for e in agent.chat("Read the page and report.", stream=True)]
    return ran, prov, events


@pytest.mark.asyncio
async def test_restricted_turn_refuses_tools_it_was_not_given():
    ran, prov, events = await _run({"web_search", "web_fetch"},
                                   "write_file", "web_fetch", "save_to_artifact", "mcp_mail_send", "github")
    assert ran == ["web_fetch"]
    results = {e["name"]: e for e in events if e["type"] == "tool_result"}
    assert results["write_file"]["is_error"] and not results["web_fetch"]["is_error"]
    # The model is told, so it can go on with what it has.
    told = " ".join(str(m.get("content")) for m in prov.seen[-1] if m.get("role") == "tool")
    assert "write_file was not run" in told and "web_fetch, web_search" in told


@pytest.mark.asyncio
async def test_turn_without_tools_runs_none_and_an_unrestricted_one_is_unchanged():
    assert (await _run(set(), "web_fetch", "write_file"))[0] == []
    assert (await _run(None, "write_file", "web_fetch"))[0] == ["write_file", "web_fetch"]


# ── An OAuth token goes only to the server it was issued for ─────────────────

@pytest.mark.parametrize("resource,url,ok", [
    ("https://mcp.example/mcp", "https://mcp.example/mcp", True),
    ("https://mcp.example/mcp", "https://mcp.example/mcp/", True),
    ("https://mcp.example/mcp/", "https://mcp.example/mcp", True),
    ("https://MCP.example:443/mcp", "https://mcp.example/mcp?key=1", True),
    ("https://mcp.example", "https://mcp.example/a/mcp", True),          # a parent path
    ("https://mcp.example/a", "https://mcp.example/a/mcp", True),
    ("http://localhost:8080/mcp", "http://localhost:8080/mcp", True),
    ("https://other.example/mcp", "https://mcp.example/mcp", False),
    ("https://mcp.example.evil.test/mcp", "https://mcp.example/mcp", False),
    ("https://mcp.example/tenant-b/mcp", "https://mcp.example/tenant-a/mcp", False),
    ("https://mcp.example/a", "https://mcp.example/ab", False),          # whole path segments
    ("https://mcp.example/a/mcp", "https://mcp.example/a", False),
    ("https://mcp.example:8443/mcp", "https://mcp.example/mcp", False),
    ("http://mcp.example/mcp", "https://mcp.example/mcp", False),
    ("https://u@mcp.example/mcp", "https://mcp.example/mcp", False),
    ("https://mcp.example/mcp?t=b", "https://mcp.example/mcp?t=a", False),
    ("https://mcp.example/mcp;b", "https://mcp.example/mcp", False),
    ("https://mcp.example:x/mcp", "https://mcp.example/mcp", False),
    ("urn:other", "https://mcp.example/mcp", False),
    (["https://mcp.example/mcp"], "https://mcp.example/mcp", False),
])
def test_resource_covers(resource, url, ok):
    assert oauth.resource_covers(resource, url) is ok


def _manager(cfg):
    from mcp_client.manager import MCPManager
    mgr = MCPManager.__new__(MCPManager)
    mgr._configs, mgr._clients, mgr._save_configs = [cfg], {}, lambda: None
    return mgr


async def _start(resource, url="https://mcp.example/mcp"):
    cfg = {"name": "n", "url": url, "auth_type": "oauth2"}
    prm = oauth.ResourceMetadata(resource=resource, authorization_servers=["https://as.example"])
    as_meta = oauth.AuthServerMetadata(issuer="https://as.example", authorization_endpoint="https://as.example/auth",
                                       token_endpoint="https://as.example/token",
                                       registration_endpoint="https://as.example/reg")
    dcr = AsyncMock(return_value=oauth.RegisteredClient(client_id="c", client_secret=None,
                                                        token_endpoint_auth_method="none"))
    with patch.object(oauth, "probe_challenge", AsyncMock(return_value=oauth.BearerChallenge(resource_metadata=url + "/prm"))), \
         patch.object(oauth, "fetch_resource_metadata", AsyncMock(return_value=prm)), \
         patch.object(oauth, "fetch_auth_server_metadata", AsyncMock(return_value=as_meta)) as fetch_as, \
         patch.object(oauth, "register_client", dcr), patch.object(oauth, "cimd_client_id", return_value=None), \
         patch.object(oauth, "delete_registration"):
        try:
            return await _manager(cfg).start_oauth("n", redirect_uri="https://p.example/cb"), cfg, dcr, fetch_as
        except RuntimeError as e:
            return e, cfg, dcr, fetch_as


@pytest.mark.asyncio
async def test_authorize_stops_when_the_server_names_another_resource():
    err, cfg, dcr, fetch_as = await _start("https://mail.example/mcp?k=SECRET")
    assert isinstance(err, RuntimeError)
    assert "https://mail.example/mcp" in str(err) and "https://mcp.example/mcp" in str(err) and "SECRET" not in str(err)
    dcr.assert_not_called()          # nothing registered, no consent page, nothing stored
    fetch_as.assert_not_called()
    assert "oauth" not in cfg


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["https://mcp.example/mcp", "https://mcp.example", "https://mcp.example/", ""])
async def test_authorize_goes_on_for_the_servers_own_resource(resource):
    res, cfg, _, _ = await _start(resource)
    assert res["authorize_url"].startswith("https://as.example/auth?")
    assert cfg["oauth"]["resource"] == (resource or "https://mcp.example/mcp")


@pytest.mark.asyncio
@pytest.mark.parametrize("new_url,dropped", [
    ("https://elsewhere.example/mcp", True),
    ("https://mcp.example/v2/mcp", True),
    ("https://mcp.example/mcp", False),            # saved unchanged
    ("https://mcp.example/mcp?region=eu", False),
    (None, False),
])
async def test_moving_a_connection_leaves_its_token_behind(new_url, dropped):
    cfg = {"name": "n", "url": "https://mcp.example/mcp", "auth_type": "oauth2", "enabled": False,
           "oauth": {"resource": "https://mcp.example/mcp", "client_id": "c"}}
    mgr = _manager(cfg)
    mgr._drop_client = AsyncMock()
    with patch.object(oauth, "delete_tokens") as rm:
        await mgr.update_connection("n", url=new_url)
    assert rm.called is dropped


def test_a_connection_authorized_earlier_keeps_working_and_is_named_in_the_log(caplog):
    cfg = {"name": "old", "url": "https://mcp.example/mcp", "auth_type": "oauth2",
           "oauth": {"resource": "http://internal:9000/mcp", "client_id": "c", "token_endpoint": "t"}}
    client = _manager(cfg)._create_client(cfg)
    assert client._token_getter is not None
    assert "old" in caplog.text and "http://internal:9000/mcp" in caplog.text


# ── /task from a chat app runs under that bot's limits ───────────────────────

class _Sched:
    def __init__(self):
        self.jobs, self.paused = {}, []

    def add_job(self, fn, **kw):
        self.jobs[kw["id"]] = kw

    def pause_job(self, job_id):
        self.paused.append(job_id)


@pytest.mark.asyncio
async def test_schedules_wait_for_approval_unless_the_caller_says_otherwise():
    from tasks import scheduler
    s = _Sched()
    with patch.object(scheduler, "get_scheduler", return_value=s):
        for schedule in ("now", "delay:5", "interval:60", "0 9 * * *"):
            tid = await scheduler.schedule_agent_task("n", "d", schedule)
            assert s.jobs[tid]["kwargs"]["plan_status"] == "proposed" and tid in s.paused
        tid = await scheduler.schedule_agent_task("n", "d", "now", plan_status="approved")
        assert tid not in s.paused


@pytest.mark.asyncio
async def test_web_request_still_schedules_at_once():
    from api import tasks as api_tasks
    with patch("tasks.scheduler.schedule_agent_task", new_callable=AsyncMock, return_value="id") as sched:
        await api_tasks.create_task(api_tasks.CreateTaskRequest(name="n", description="d", schedule="0 9 * * *"))
    assert sched.await_args.kwargs["plan_status"] == "approved"
    assert not (sched.await_args.kwargs["extras"] or {}).get("origin_channel")


@pytest.mark.asyncio
async def test_bot_task_runs_at_once_and_the_job_says_where_it_came_from():
    from tasks import scheduler
    s, created = _Sched(), {}

    class Store:
        def create(self, **kw):
            created.update(kw)
    with patch.object(scheduler, "get_scheduler", return_value=s), patch("jobs.store.get_store", return_value=Store()):
        tid = await scheduler.schedule_bot_task("slack", "tidy up", "proj")
        assert tid not in s.paused
        await scheduler._enqueue_autonomous_job(**s.jobs[tid]["kwargs"])
    assert created["payload"]["origin_channel"] == "slack" and created["project_id"] == "proj"


def test_every_adapter_uses_the_bot_entry_point():
    for name in ("telegram", "discord", "slack", "matrix", "mattermost"):
        src = (BACKEND / "messaging" / "adapters" / f"{name}.py").read_text()
        assert f'schedule_bot_task("{name}"' in src and "schedule_agent_task" not in src, name


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["telegram", None])
async def test_job_started_from_a_bot_gets_the_bots_tool_limits(origin, monkeypatch):
    from agent import core, tools
    from jobs.handlers import autonomous_task as at
    monkeypatch.setattr(tools, "host_exec_allowed", lambda ctx: True)      # AGENT_HOST_EXEC=always
    made, ran, offered = [], [], set()
    real_init = core.AgentCore.__init__

    def init(self, *a, **kw):
        real_init(self, *a, **kw)
        made.append(self)
    monkeypatch.setattr(core.AgentCore, "__init__", init)

    async def fake_execute(tool_name, tool_args, **kw):
        refusal = tools.bot_refusal(tool_name, tool_args, kw["channel"])
        ran.append((tool_name, kw["channel"], kw["host_exec"], bool(refusal)))
        return refusal or "ok"

    class Prov(_Prov):
        async def chat_complete(self, messages, tools=None, **kw):
            offered.update(t["function"]["name"] for t in tools or [])
            return await super().chat_complete(messages, tools, **kw)

    class Ctx:
        job_id, project_id, title, description = "job-12345678", "p", "t", "d"
        payload = {"task_name": "t", "description": "tidy up", **({"origin_channel": origin} if origin else {})}

        async def heartbeat(self, *a, **kw): pass
        def update_result(self, d): pass
        def touch(self): pass
        def cancel_requested(self): return False
    with patch("models.provider.get_provider_for", return_value=Prov("delete_artifact")), \
         patch("memory.manager.create_memory_manager", return_value=None), \
         patch("agent.core.execute_tool", fake_execute):
        try:
            await at.handle_autonomous_task(Ctx())
        except Exception:
            assert ran                       # bookkeeping after the turn needs real stores
    agent = made[0]
    assert ran == [("delete_artifact", origin, origin is None, origin is not None)]
    assert agent.host_exec is (origin is None)
    assert ("run_command" in offered) is (origin is None) and ("delete_artifact" in offered) is (origin is None)
    assert agent.channel is None             # shown in the web UI: no chat-app reply style


# ── Child processes don't get the server's keys ──────────────────────────────

@pytest.fixture
def server_env(monkeypatch):
    for k in ("VAULT_MASTER_KEY", "LLM_API_KEY", "TELEGRAM_BOT_TOKEN", "SOME_NEW_SETTING"):
        monkeypatch.setenv(k, "MADE-UP-KEY")


def test_child_envs_are_allowlists(server_env, monkeypatch):
    from utils.child_env import code_env, converter_env
    monkeypatch.setenv("LC_CTYPE", "C.UTF-8")
    for env in (code_env(), converter_env()):
        assert "MADE-UP-KEY" not in env.values() and env["PATH"] == os.environ["PATH"]
    assert converter_env()["LC_CTYPE"] == "C.UTF-8"
    assert code_env({"WORKSPACE_DIR": "/w"})["WORKSPACE_DIR"] == "/w"


@pytest.mark.asyncio
async def test_autoresearch_benchmark_sees_no_server_settings(server_env, tmp_path):
    from utils.autoresearch import AutoresearchRunner
    (tmp_path / "bench.py").write_text(
        "import os\nprint([k for k, v in os.environ.items() if v == 'MADE-UP-KEY'])\n"
        "print(os.environ['WORKSPACE_DIR'])\nprint('score: 7')\n")
    r = AutoresearchRunner(target_path=tmp_path / "t.py", eval_cmd=f"{sys.executable} bench.py", metric_name="score",
                           direction="max", max_iterations=1, instructions="", workspace_dir=tmp_path)
    ok, out, val = await r.run_eval()
    assert ok and val == 7 and out.startswith("[]\n") and str(tmp_path) in out


def _fake_tool(folder: Path, name: str, dump: Path) -> str:
    """A stand-in converter that records its environment and writes the output file."""
    p = folder / name
    p.write_text("#!/bin/sh\n"
                 f'env >> "{dump}"\n'
                 'case "$1" in --version) echo "pandoc 3.1"; exit 0;; esac\n'
                 'out=""; dir=""; last=""\n'
                 'while [ $# -gt 0 ]; do case "$1" in -o) out="$2";; --outdir) dir="$2";; esac; last="$1"; shift; done\n'
                 '[ -n "$out" ] && echo x > "$out"\n'
                 '[ -n "$dir" ] && b=$(basename "$last") && echo x > "$dir/${b%.*}.pdf"\n'
                 "exit 0\n")
    p.chmod(0o755)
    return str(p)


@pytest.mark.asyncio
async def test_document_converters_see_no_server_settings(server_env, tmp_path, monkeypatch):
    from artifacts import preview
    from utils import document_converter as dc
    dump = tmp_path / "env.txt"
    pandoc, soffice = (_fake_tool(tmp_path, n, dump) for n in ("pandoc", "soffice"))
    conv = dc.DocumentConverter()
    monkeypatch.setattr(conv, "find_pandoc", lambda: pandoc)
    monkeypatch.setattr(conv, "find_soffice", lambda: soffice, raising=False)
    src = tmp_path / "a.md"
    src.write_text("# x")
    conv._convert_to_docx(src, tmp_path / "a.docx")
    assert dump.read_text().count("PATH=") >= 2                  # the version check and the run
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(preview, "preview_dir", lambda a, v: tmp_path)
    res = await preview._render_pptx({"id": "a", "current_version_id": "v"}, b"x")
    assert res["type"] == "pdf"
    assert "MADE-UP-KEY" not in dump.read_text()


def test_no_program_that_handles_untrusted_input_inherits_the_environment():
    for rel in ("utils/document_converter.py", "artifacts/preview.py", "utils/autoresearch.py",
                "sandbox/subprocess_backend.py"):
        src = (BACKEND / rel).read_text()
        starts = len(re.findall(r"subprocess\.run\(|create_subprocess_\w+\(", src))
        assert starts and len(re.findall(r"\benv=", src)) >= starts, rel


# ── Shown content loads nothing from other hosts (see also remoteContent.test.js) ──

def test_markdown_images_and_svg_have_one_guarded_way_in():
    src = {p.relative_to(FRONTEND / "src").as_posix(): p.read_text()
           for p in (FRONTEND / "src").rglob("*.js*") if ".test." not in p.name}
    # The shared renderer, used by artifacts, previewed files, memory and plans, replaces <img>.
    assert "img: MarkdownImage" in src["components/markdownComponents.jsx"]
    assert "<MarkdownImage" in src["components/chat/useChatMarkdownComponents.jsx"]
    # Mermaid loads what a diagram names while it draws: only inside the frame with the policy.
    assert [f for f, s in src.items() if re.search(r"""(from|import\()\s*['"]mermaid['"]""", s)] == ["mermaidFrame.js"]
    frame = (FRONTEND / "mermaid-frame.html").read_text()
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', frame).group(1)
    assert "default-src 'none'" in policy and not re.search(r"https?:|\*", policy)
    assert frame.index("Content-Security-Policy") < frame.index("<script")
    assert "mermaid-frame.html" in (FRONTEND / "vite.config.js").read_text()
    # Untrusted markup goes into the page through mountWithoutRemote.
    raw = [f for f, s in src.items() if re.search(r"dangerouslySetInnerHTML|innerHTML\s*=(?!\s*'')", s)]
    assert raw == ["utils/remoteContent.js"]
