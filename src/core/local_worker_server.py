"""Local Qwen worker: an MCP server that lets an Opus session delegate coding
tasks to a model running in Ollama on this machine.

Why an MCP tool and not a subagent: a subagent's `model:` field only picks a
model id on the session's own endpoint (api.anthropic.com), so it cannot point
at Ollama. This server instead runs a separate, headless `claude -p` whose
only endpoint is the local Ollama server. The orchestrating session keeps its
own model and auth untouched.

Each task runs in its own git worktree on its own branch, so parallel workers
never write into each other's files or into the orchestrator's checkout. When
the worker finishes, the server commits what it changed on that branch, runs
the caller's test command itself (so test results never rest on the model's
word), and returns a JSON summary. The orchestrator reviews the branch and
decides whether to merge it.

Locality is enforced rather than assumed. The worker gets `--bare`, which never
reads the Claude OAuth login or keychain, an API key that only Ollama accepts,
and by default a dead HTTPS proxy, so any request bound for the internet
(Anthropic included) fails while localhost still works. Every result reports
which model answered and how much of it sat in VRAM.

Standalone on purpose: stdlib only, no imports from the rest of the app, so it
runs under any Python 3.10+ and can be copied out of the frozen build. Claude
Manager installs it to %LOCALAPPDATA%\\ClaudeManager\\local-worker\\ and
registers it with `claude mcp add --scope user local-worker`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SERVER_NAME = "local-worker"
SERVER_VERSION = "1.0.0"

OLLAMA_URL = os.environ.get("LOCAL_WORKER_OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_MODEL = os.environ.get("LOCAL_WORKER_MODEL", "qwen3.8:27b")
# Must match the context Ollama actually serves (OLLAMA_CONTEXT_LENGTH), so
# Claude Code compacts before Ollama would silently truncate the prompt.
CONTEXT_TOKENS = int(os.environ.get("LOCAL_WORKER_CONTEXT", "65536"))

_APPDATA = Path(os.environ.get("LOCALAPPDATA") or Path.home())
WORKTREE_ROOT = Path(os.environ.get(
    "LOCAL_WORKER_WORKTREES", _APPDATA / "ClaudeManager" / "worktrees"))
LOG_DIR = Path(os.environ.get(
    "LOCAL_WORKER_LOGS", _APPDATA / "ClaudeManager" / "local-worker" / "runs"))

# Discard port: connections are refused at once, so blocked traffic fails fast.
DEAD_PROXY = "http://127.0.0.1:9"

WORKER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash"
# Things a worker never needs and must not do from inside its worktree.
DENIED_TOOLS = [
    "Bash(git push:*)", "Bash(git remote:*)", "Bash(git worktree:*)",
    "Bash(git checkout:*)", "Bash(git switch:*)", "Bash(git reset:*)",
    "Bash(git rebase:*)", "Bash(git commit:*)", "Bash(gh:*)",
    "Bash(rm -rf:*)", "Bash(del /s:*)", "Bash(rmdir /s:*)",
    "Bash(Remove-Item:*)", "Bash(format:*)", "Bash(shutdown:*)",
    "Bash(curl:*)", "Bash(wget:*)", "Bash(Invoke-WebRequest:*)",
]

# Build and test by-products a worker's runs leave behind in repos that do not
# ignore them; never worth committing on its branch.
JUNK_EXCLUDES = [f":(exclude,glob){p}" for p in (
    "**/__pycache__/**", "**/*.pyc", "**/.pytest_cache/**", "**/node_modules/**",
    "**/.mypy_cache/**", "**/.ruff_cache/**",
)]

ROLES = {
    "implement": (
        "You are the implementation worker. Make the requested change with the "
        "smallest diff that fully does it. Match the code style around you. "
        "Add or update tests where the project has them."
    ),
    "debug": (
        "You are the debugging worker. Reproduce the failure first, find the "
        "root cause, then make the smallest fix. State the root cause plainly. "
        "Do not paper over symptoms or weaken tests."
    ),
    "test": (
        "You are the testing worker. Write or extend tests for the requested "
        "behaviour, run them, and report exactly what passed and failed. Do "
        "not change production code unless the task says to."
    ),
}

REPORT_FORMAT = """\
End your final message with this block and nothing after it:
STATUS: done | partial | blocked
SUMMARY: <two or three sentences on what you changed and why>
FILES: <comma-separated paths you changed>
TESTS: <each command you ran -> its result, or "not run">
NOTES: <anything unfinished, risky, or the orchestrator should check>"""


def _worker_prompt(task: str, role: str, worktree: Path) -> str:
    return (
        f"{ROLES[role]}\n\n"
        f"You work in a git worktree at {worktree}. Stay inside it. Do not "
        "commit, push, switch branches or touch remotes: the orchestrator "
        "reviews and merges your work. Do not delete files you did not create "
        "unless the task requires it. Never claim a test passed unless you ran "
        "it and saw it pass. If the project has a CLAUDE.md or AGENTS.md, read "
        "it first and follow it.\n\n"
        f"TASK:\n{task}\n\n{REPORT_FORMAT}"
    )


# --- helpers ------------------------------------------------------------------

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(args, cwd=None, timeout=60, env=None, shell=False) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, cwd=cwd, env=env, shell=shell, timeout=timeout,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
    )


def _git(repo, *args, timeout=60) -> subprocess.CompletedProcess:
    return _run(["git", "-C", str(repo), *args], timeout=timeout)


def _http_json(path: str, payload: dict | None = None, timeout: float = 5.0):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        OLLAMA_URL + path, data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    # The worker's dead proxy must never apply to our own localhost calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _tail(text: str, lines: int = 40) -> str:
    parts = (text or "").strip().splitlines()
    return "\n".join(parts[-lines:])


def ollama_state(model: str = DEFAULT_MODEL) -> dict:
    """What Ollama is serving right now, including the VRAM split per model."""
    state: dict = {"reachable": False, "url": OLLAMA_URL, "model": model}
    try:
        state["version"] = _http_json("/api/version").get("version", "")
        state["reachable"] = True
    except Exception as e:
        state["error"] = f"Ollama not reachable at {OLLAMA_URL}: {e}"
        return state
    try:
        tags = _http_json("/api/tags").get("models", [])
        state["model_pulled"] = any(
            m.get("name") == model or m.get("model") == model for m in tags)
    except Exception:
        state["model_pulled"] = None
    try:
        loaded = []
        for m in _http_json("/api/ps").get("models", []):
            size, vram = m.get("size", 0), m.get("size_vram", 0)
            loaded.append({
                "name": m.get("name"),
                "context_length": m.get("context_length"),
                "size_gb": round(size / 1e9, 2),
                "vram_gb": round(vram / 1e9, 2),
                "gpu_percent": round(100 * vram / size, 1) if size else None,
            })
        state["loaded"] = loaded
    except Exception:
        state["loaded"] = None
    return state


def gpu_state() -> dict | None:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = _run(["nvidia-smi",
                    "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                    "--format=csv,noheader,nounits"], timeout=10).stdout
        name, used, total, util = [x.strip() for x in out.splitlines()[0].split(",")]
        return {"name": name, "memory_used_mb": int(used),
                "memory_total_mb": int(total), "utilization_percent": int(util)}
    except Exception:
        return None


def _ensure_ollama() -> str | None:
    """Start `ollama serve` if it is installed but not running. Error or None."""
    if ollama_state().get("reachable"):
        return None
    exe = shutil.which("ollama")
    if not exe:
        return ("Ollama is not running and the `ollama` command was not found. "
                "Install it (winget install Ollama.Ollama) or start the Ollama app.")
    subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     creationflags=_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0))
    for _ in range(30):
        time.sleep(1)
        if ollama_state().get("reachable"):
            return None
    return "Started `ollama serve` but it did not answer within 30 s."


def worker_env(model: str, allow_network: bool) -> dict:
    """Environment for the headless worker: Ollama is its only endpoint."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDECODE"))
           and k not in ("AWS_BEARER_TOKEN_BEDROCK",)}
    env.update({
        "ANTHROPIC_BASE_URL": OLLAMA_URL,
        # Ollama ignores the value but Claude Code needs one; under --bare
        # this is the ONLY credential Claude Code reads.
        "ANTHROPIC_API_KEY": "ollama",
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(CONTEXT_TOKENS),
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
        # A local 27B model is slow on a long prompt; do not let the client
        # give up on the first response.
        "API_TIMEOUT_MS": "1800000",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
    })
    if not allow_network:
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy",
                    "ALL_PROXY", "all_proxy"):
            env[key] = DEAD_PROXY
    return env


def worker_argv(claude: str, prompt: str, model: str, max_turns: int) -> list[str]:
    return [
        claude, "-p", prompt,
        "--bare",
        "--strict-mcp-config",          # no MCP servers: no recursion, no cloud tools
        "--setting-sources", "project",  # skip user settings (env, hooks, model)
        "--tools", WORKER_TOOLS,
        "--disallowedTools", *DENIED_TOOLS,
        "--permission-mode", "bypassPermissions",
        "--model", model,
        "--max-turns", str(max_turns),
        "--output-format", "json",
    ]


def _start_worker(argv: list[str], cwd: Path, env: dict) -> subprocess.Popen:
    return subprocess.Popen(
        argv, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
    )


def _kill_tree(proc: subprocess.Popen):
    if os.name == "nt":
        _run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=30)
    else:
        proc.kill()


def _parse_report(text: str) -> dict:
    report = {}
    for key in ("STATUS", "SUMMARY", "FILES", "TESTS", "NOTES"):
        m = re.search(rf"^\s*\**{key}\**\s*:\s*(.*?)(?=^\s*\**(?:STATUS|SUMMARY|FILES|TESTS|NOTES)\**\s*:|\Z)",
                      text or "", re.S | re.M)
        if m:
            report[key.lower()] = m.group(1).strip()
    return report


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "repo"


# --- tools --------------------------------------------------------------------

def tool_status(args: dict) -> dict:
    model = args.get("model") or DEFAULT_MODEL
    claude = shutil.which("claude")
    return {
        "ollama": ollama_state(model),
        "gpu": gpu_state(),
        "claude_cli": claude,
        "worktree_root": str(WORKTREE_ROOT),
        "context_tokens": CONTEXT_TOKENS,
        "open_worktrees": sorted(p.name for p in WORKTREE_ROOT.glob("*") if p.is_dir())
        if WORKTREE_ROOT.exists() else [],
    }


def tool_run_task(args: dict) -> dict:
    task = (args.get("task") or "").strip()
    repo = Path(args.get("repo_path") or "")
    role = args.get("role") or "implement"
    model = args.get("model") or DEFAULT_MODEL
    base_ref = args.get("base_ref") or "HEAD"
    max_turns = int(args.get("max_turns") or 40)
    timeout_s = int(float(args.get("timeout_minutes") or 30) * 60)
    test_command = (args.get("test_command") or "").strip()
    allow_network = bool(args.get("allow_network", False))

    if not task:
        return {"status": "error", "error": "task is empty"}
    if role not in ROLES:
        return {"status": "error", "error": f"role must be one of {sorted(ROLES)}"}
    if not repo.is_absolute() or not repo.is_dir():
        return {"status": "error", "error": f"repo_path must be an existing absolute folder: {repo}"}
    top = _git(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return {"status": "error", "error": f"not a git repo: {repo}"}
    repo = Path(top.stdout.strip())
    base = _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    if base.returncode != 0:
        return {"status": "error", "error": f"unknown base_ref {base_ref!r}"}
    base_commit = base.stdout.strip()

    claude = shutil.which("claude")
    if not claude:
        return {"status": "error", "error": "`claude` CLI not found on PATH"}
    err = _ensure_ollama()
    if err:
        return {"status": "error", "error": err}
    state = ollama_state(model)
    if state.get("model_pulled") is False:
        return {"status": "error",
                "error": f"model {model} is not pulled. Run: ollama pull {model}"}

    run_id = f"{role}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    branch = f"local-worker/{run_id}"
    worktree = WORKTREE_ROOT / f"{_slug(repo.name)}-{run_id}"
    WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    add = _git(repo, "worktree", "add", "-b", branch, str(worktree), base_commit,
               timeout=300)
    if add.returncode != 0:
        return {"status": "error", "error": f"git worktree add failed: {add.stderr.strip()}"}

    dirty = _git(repo, "status", "--porcelain").stdout.strip()
    result: dict = {
        "status": "error", "run_id": run_id, "role": role, "model": model,
        "repo": str(repo), "worktree": str(worktree), "branch": branch,
        "base_commit": base_commit,
        "note_uncommitted_in_repo": bool(dirty),
        "network_blocked": not allow_network,
    }
    log_path = LOG_DIR / f"{run_id}.json"
    started = time.monotonic()
    proc = _start_worker(
        worker_argv(claude, _worker_prompt(task, role, worktree), model, max_turns),
        worktree, worker_env(model, allow_network))
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        stdout, stderr = proc.communicate()
    result["duration_s"] = round(time.monotonic() - started, 1)
    result["exit_code"] = proc.returncode

    out: dict = {}
    try:
        out = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except (json.JSONDecodeError, IndexError):
        result["raw_output_tail"] = _tail(stdout)
    final_text = out.get("result") or ""
    result["worker_report"] = _parse_report(final_text)
    result["worker_final_message"] = final_text[-4000:]
    result["turns"] = out.get("num_turns")
    result["is_error"] = out.get("is_error")
    # Which model(s) actually answered, as Claude Code itself recorded them.
    usage = out.get("modelUsage") or {}
    result["models_that_answered"] = sorted(usage)
    result["tokens"] = {
        k: sum(int(v.get(k, 0) or 0) for v in usage.values())
        for k in ("inputTokens", "outputTokens")
    } if usage else out.get("usage")
    if stderr.strip():
        result["stderr_tail"] = _tail(stderr, 20)

    # Commit whatever the worker left, so the orchestrator reviews a branch,
    # not a loose working tree, and nothing is lost on a timeout.
    _git(worktree, "add", "-A", "--", ".", *JUNK_EXCLUDES)
    changed = _git(worktree, "diff", "--cached", "--name-status").stdout.strip()
    result["files_changed"] = changed.splitlines() if changed else []
    if changed:
        subject = task.splitlines()[0][:60]
        msg = (f"local-worker({role}): {subject}\n\n"
               f"Model: {model} via Ollama. Run {run_id}."
               + ("\nStopped by timeout: work may be partial." if timed_out else ""))
        commit = _run(["git", "-C", str(worktree),
                       "-c", "user.name=Local Qwen worker",
                       "-c", "user.email=local-worker@localhost",
                       "commit", "--no-verify", "-q", "-m", msg], timeout=120)
        if commit.returncode != 0:
            result["commit_error"] = commit.stderr.strip()
        result["diffstat"] = _git(
            worktree, "diff", "--stat", f"{base_commit}..HEAD").stdout.strip()
    result["head_commit"] = _git(worktree, "rev-parse", "HEAD").stdout.strip()

    # Run the tests ourselves, so the result does not rest on the model's word.
    if test_command:
        try:
            t = _run(test_command, cwd=str(worktree), timeout=1800, shell=True)
            result["tests"] = {"command": test_command, "exit_code": t.returncode,
                               "passed": t.returncode == 0,
                               "output_tail": _tail(t.stdout + "\n" + t.stderr)}
        except subprocess.TimeoutExpired:
            result["tests"] = {"command": test_command, "passed": False,
                               "error": "timed out after 30 min"}

    after = ollama_state(model)
    result["locality"] = {
        "endpoint": OLLAMA_URL,
        "anthropic_auth_used": False,  # --bare + Ollama-only API key
        "internet_blocked_by_dead_proxy": not allow_network,
        "ollama_loaded": after.get("loaded"),
        "gpu": gpu_state(),
    }

    if timed_out:
        result["status"] = "timeout"
    elif proc.returncode != 0 or out.get("is_error"):
        result["status"] = "failed"
    else:
        result["status"] = (result["worker_report"].get("status") or "done").split()[0].lower()
    result["next_steps"] = (
        f"Review: git -C \"{repo}\" diff {base_commit[:12]}..{branch}. "
        f"Accept: git -C \"{repo}\" merge --squash {branch} (or cherry-pick). "
        "Then call discard_worktree with this run's worktree."
    )
    log_path.write_text(json.dumps(
        {**result, "stdout": stdout, "stderr": stderr}, indent=2), encoding="utf-8")
    result["log"] = str(log_path)
    return result


def tool_discard_worktree(args: dict) -> dict:
    path = Path(args.get("worktree") or "")
    try:
        path = path.resolve()
        path.relative_to(WORKTREE_ROOT.resolve())
    except (ValueError, OSError):
        return {"status": "error", "error": f"not a local-worker worktree: {path}"}
    if not path.exists():
        return {"status": "error", "error": f"no such worktree: {path}"}
    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    repo = Path(common).parent if common else None
    rm = _git(repo or path, "worktree", "remove", "--force", str(path), timeout=120)
    if rm.returncode != 0:
        return {"status": "error", "error": rm.stderr.strip()}
    out = {"status": "removed", "worktree": str(path)}
    if args.get("delete_branch") and repo and branch.startswith("local-worker/"):
        d = _git(repo, "branch", "-D", branch)
        out["branch_deleted"] = branch if d.returncode == 0 else d.stderr.strip()
    else:
        out["branch_kept"] = branch
    return out


TOOLS = {
    "status": (tool_status, {
        "description": (
            "Health of the local Qwen worker: whether Ollama is up, the model is "
            "pulled and loaded, how much of it sits in GPU VRAM, and which "
            "worker worktrees are still open."),
        "inputSchema": {"type": "object", "properties": {
            "model": {"type": "string", "description": f"Ollama model (default {DEFAULT_MODEL})"},
        }},
    }),
    "run_task": (tool_run_task, {
        "description": (
            "Delegate a self-contained coding task to a local Qwen model running "
            "on this machine's GPU through Ollama (no cloud tokens). The worker "
            "runs headless Claude Code in a fresh git worktree on its own branch "
            "cut from base_ref, so several calls can run at once without "
            "touching each other or your checkout (uncommitted changes in the "
            "repo are NOT visible to it). Returns JSON: status, the worker's "
            "report, files changed, diffstat, the branch to review, and, if you "
            "pass test_command, the test result the server ran itself. The "
            "worker is slower and weaker than you: give it a precise, scoped "
            "task with file paths and acceptance criteria, and review its diff "
            "before merging. Good for routine implementation, mechanical "
            "refactors, writing tests, and reproducing bugs."),
        "inputSchema": {
            "type": "object",
            "required": ["task", "repo_path"],
            "properties": {
                "task": {"type": "string", "description": "Precise task: what to change, where, and how to tell it is done."},
                "repo_path": {"type": "string", "description": "Absolute path of the git repo."},
                "role": {"type": "string", "enum": sorted(ROLES), "default": "implement"},
                "base_ref": {"type": "string", "default": "HEAD", "description": "Commit or branch to start from."},
                "test_command": {"type": "string", "description": "Shell command the server runs in the worktree afterwards, e.g. 'uv run pytest -q'."},
                "max_turns": {"type": "integer", "default": 40},
                "timeout_minutes": {"type": "number", "default": 30},
                "allow_network": {"type": "boolean", "default": False, "description": "Let the worker reach the internet (e.g. to install packages). Off by default."},
                "model": {"type": "string", "description": f"Ollama model (default {DEFAULT_MODEL})."},
            },
        },
    }),
    "discard_worktree": (tool_discard_worktree, {
        "description": (
            "Remove a worker's worktree after you have merged or rejected its "
            "branch. Keeps the branch unless delete_branch is true."),
        "inputSchema": {
            "type": "object", "required": ["worktree"],
            "properties": {
                "worktree": {"type": "string"},
                "delete_branch": {"type": "boolean", "default": False},
            },
        },
    }),
}


INSTRUCTIONS = f"""\
local-worker runs coding tasks on a local model ({DEFAULT_MODEL} in Ollama on \
this machine's GPU), at no cloud token cost. You stay the orchestrator: you \
plan, decide architecture, review every worker diff, and own the final merge.

Delegate with run_task when a piece of work is routine and can be specified \
precisely: mechanical edits across files, boilerplate, writing tests for \
existing behaviour, reproducing a bug, a small well-scoped feature. Keep \
design decisions, security-sensitive code, subtle concurrency, and anything \
you could not judge from a diff for yourself.

Each run gets its own worktree and branch, so independent tasks can be \
delegated in parallel (issue several run_task calls at once). The worker \
cannot see uncommitted changes, so commit or describe what it needs. Pass \
test_command so the server runs the tests itself. Read the returned branch \
diff before merging (git merge --squash or cherry-pick), then call \
discard_worktree. If a run fails or times out, its partial work is still \
committed on the branch; retry with a narrower task or do it yourself. Call \
status first if you are unsure the local model is up."""


# --- MCP stdio transport (JSON-RPC 2.0, one message per line) -----------------

_write_lock = threading.Lock()


def _send(msg: dict):
    line = json.dumps(msg, ensure_ascii=False)
    with _write_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _call_tool(req_id, params: dict):
    name = params.get("name")
    entry = TOOLS.get(name)
    if entry is None:
        _send({"jsonrpc": "2.0", "id": req_id,
               "error": {"code": -32602, "message": f"unknown tool {name}"}})
        return
    try:
        out = entry[0](params.get("arguments") or {})
        is_error = out.get("status") == "error"
    except Exception as e:  # never let one task take the server down
        out, is_error = {"status": "error", "error": f"{type(e).__name__}: {e}"}, True
    _send({"jsonrpc": "2.0", "id": req_id, "result": {
        "content": [{"type": "text", "text": json.dumps(out, indent=2)}],
        "isError": is_error,
    }})


def handle(msg: dict):
    method, req_id = msg.get("method"), msg.get("id")
    if req_id is None:
        return  # notification
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
        _send({"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }})
    elif method == "tools/list":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": [
            {"name": n, **spec} for n, (_, spec) in TOOLS.items()]}})
    elif method == "tools/call":
        # Each call on its own thread, so parallel delegations run in parallel.
        threading.Thread(target=_call_tool, args=(req_id, msg.get("params") or {}),
                         daemon=True).start()
    elif method == "ping":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        _send({"jsonrpc": "2.0", "id": req_id,
               "error": {"code": -32601, "message": f"method not found: {method}"}})


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line))
        except json.JSONDecodeError:
            _send({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "parse error"}})


if __name__ == "__main__":
    main()
