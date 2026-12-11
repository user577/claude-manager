"""The local-worker MCP server: locality guards, isolation, and the protocol.

No model is needed: the worker subprocess is replaced with a fake that edits
a file, so these run offline in CI.
"""

import json
import subprocess
from pathlib import Path

import pytest

from src.core import local_worker_server as lws
from src.core import local_worker_setup as setup


def test_worker_env_points_only_at_ollama(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real-cloud-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    env = lws.worker_env("qwen3.8:27b", allow_network=False)
    assert env["ANTHROPIC_BASE_URL"] == lws.OLLAMA_URL
    assert env["ANTHROPIC_API_KEY"] == "ollama"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert "CLAUDE_CODE_SESSION_ID" not in env
    for k in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[k] == "qwen3.8:27b"
    # Internet is unreachable, localhost is not.
    assert env["HTTPS_PROXY"] == lws.DEAD_PROXY
    assert "127.0.0.1" in env["NO_PROXY"]


def test_worker_env_network_opt_in(monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    env = lws.worker_env("m", allow_network=True)
    assert env.get("HTTPS_PROXY") != lws.DEAD_PROXY


def test_worker_argv_is_locked_down():
    argv = lws.worker_argv("claude", "do it", "qwen3.8:27b", 12)
    assert "--bare" in argv  # never reads the Claude OAuth login
    assert "--strict-mcp-config" in argv  # cannot call itself recursively
    assert argv[argv.index("--model") + 1] == "qwen3.8:27b"
    assert argv[argv.index("--max-turns") + 1] == "12"
    assert "Bash(git push:*)" in argv


def test_parse_report():
    text = ("I fixed it.\nSTATUS: done\nSUMMARY: Changed add.\nFILES: calc.py\n"
            "TESTS: pytest -> 1 passed\nNOTES: none")
    r = lws._parse_report(text)
    assert r == {"status": "done", "summary": "Changed add.", "files": "calc.py",
                 "tests": "pytest -> 1 passed", "notes": "none"}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "proj"
    r.mkdir()
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return r


@pytest.fixture
def fake_worker(monkeypatch, tmp_path):
    """Replace Ollama and the claude subprocess with a fake that edits calc.py."""
    monkeypatch.setattr(lws, "WORKTREE_ROOT", tmp_path / "wt")
    monkeypatch.setattr(lws, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(lws, "_ensure_ollama", lambda: None)
    monkeypatch.setattr(lws, "ollama_state", lambda model=None: {
        "reachable": True, "model_pulled": True, "loaded": []})
    monkeypatch.setattr(lws, "gpu_state", lambda: None)
    monkeypatch.setattr(lws.shutil, "which", lambda name: name)

    class FakeWorker:
        def __init__(self, argv, cwd, env):
            self.argv, self.returncode, self.pid = argv, 0, 0
            Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n")

        def communicate(self, timeout=None):
            return json.dumps({
                "result": "STATUS: done\nSUMMARY: fixed\nFILES: calc.py\nTESTS: not run\nNOTES: -",
                "num_turns": 3, "is_error": False,
                "modelUsage": {"qwen3.8:27b": {"inputTokens": 10, "outputTokens": 5}},
            }), ""

    monkeypatch.setattr(lws, "_start_worker", FakeWorker)


def test_run_task_isolates_work_on_a_branch(repo, fake_worker, tmp_path):
    r = lws.tool_run_task({
        "task": "fix add", "repo_path": str(repo),
        "test_command": 'python -c "from calc import add; assert add(2,3)==5"',
    })
    assert r["status"] == "done", r
    assert r["models_that_answered"] == ["qwen3.8:27b"]
    assert r["tests"]["passed"] is True
    assert any("calc.py" in f for f in r["files_changed"])
    # The orchestrator's checkout is untouched; the change lives on the branch.
    assert "a - b" in (repo / "calc.py").read_text()
    shown = subprocess.run(["git", "-C", str(repo), "show", f"{r['branch']}:calc.py"],
                           capture_output=True, text=True).stdout
    assert "a + b" in shown
    assert Path(r["worktree"]).is_relative_to(tmp_path / "wt")

    d = lws.tool_discard_worktree({"worktree": r["worktree"], "delete_branch": True})
    assert d["status"] == "removed"
    assert not Path(r["worktree"]).exists()


def test_build_junk_is_not_committed(repo, fake_worker, monkeypatch):
    class JunkWorker:
        def __init__(self, argv, cwd, env):
            self.returncode, self.pid = 0, 0
            Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n")
            Path(cwd, "__pycache__").mkdir()
            Path(cwd, "__pycache__", "calc.cpython-312.pyc").write_bytes(b"\0")

        def communicate(self, timeout=None):
            return json.dumps({"result": "STATUS: done"}), ""

    monkeypatch.setattr(lws, "_start_worker", JunkWorker)
    r = lws.tool_run_task({"task": "fix", "repo_path": str(repo)})
    assert r["files_changed"] == ["M\tcalc.py"]


def test_parallel_runs_get_separate_worktrees(repo, fake_worker):
    a = lws.tool_run_task({"task": "one", "repo_path": str(repo)})
    b = lws.tool_run_task({"task": "two", "repo_path": str(repo)})
    assert a["worktree"] != b["worktree"] and a["branch"] != b["branch"]


def test_discard_refuses_paths_outside_worktree_root(repo, fake_worker):
    r = lws.tool_discard_worktree({"worktree": str(repo)})
    assert r["status"] == "error"
    assert repo.exists()


def test_run_task_rejects_bad_input(tmp_path):
    assert lws.tool_run_task({"task": "", "repo_path": str(tmp_path)})["status"] == "error"
    assert lws.tool_run_task({"task": "x", "repo_path": "relative"})["status"] == "error"
    assert lws.tool_run_task({"task": "x", "repo_path": str(tmp_path),
                              "role": "architect"})["status"] == "error"


def test_mcp_handshake(capsys):
    lws.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"}})
    lws.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert lines[0]["result"]["serverInfo"]["name"] == "local-worker"
    assert "instructions" in lines[0]["result"]
    names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert names == {"status", "run_task", "discard_worktree"}


def test_mcp_add_registers_at_user_scope():
    args = setup.mcp_add_args("C:/Python312/python.exe", "qwen3.8:27b", 65536)
    assert args[:6] == ["claude", "mcp", "add", "local-worker", "--scope", "user"]
    assert "LOCAL_WORKER_MODEL=qwen3.8:27b" in args
    assert args[args.index("--") + 1:] == ["C:/Python312/python.exe",
                                           str(setup.INSTALLED_SERVER)]


def test_server_source_ships():
    assert setup.server_source().exists()
