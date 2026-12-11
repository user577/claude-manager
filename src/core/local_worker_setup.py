"""Set up the local Qwen worker: Ollama, the model, and the MCP registration.

The worker itself is src/core/local_worker_server.py (stdlib-only, so it runs
under any Python). This module is the app side: it copies that file to a
stable place under the config dir, registers it with Claude Code at user
scope so every session can delegate to it, and tunes the Ollama server.

Every step is idempotent and safe to repeat.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.constants import BASE_DIR, CONFIG_DIR

MCP_NAME = "local-worker"
DEFAULT_MODEL = "qwen3.8:27b"
DEFAULT_CONTEXT = 65536

INSTALL_DIR = CONFIG_DIR / "local-worker"
INSTALLED_SERVER = INSTALL_DIR / "server.py"

# Ollama server settings, stored as user environment variables (what the
# Ollama Windows app reads at start). Flash attention plus a q8_0 KV cache
# roughly halves the cache's VRAM, which is what lets a 64K context sit next
# to the 17 GB model on a 24 GB card. One request at a time: a second
# parallel slot would split that context and VRAM in two.
def ollama_server_env(context: int = DEFAULT_CONTEXT) -> dict[str, str]:
    return {
        "OLLAMA_CONTEXT_LENGTH": str(context),
        "OLLAMA_FLASH_ATTENTION": "1",
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_KEEP_ALIVE": "30m",
    }


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(args, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def server_source() -> Path:
    """Where the worker's source ships: next to this file, or in the bundle."""
    here = Path(__file__).with_name("local_worker_server.py")
    return here if here.exists() else BASE_DIR / "local_worker_server.py"


def ollama_exe() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    return str(default) if default.exists() else None


def find_python() -> str | None:
    """A Python 3.10+ that will still exist next month.

    Not a project .venv (it can be deleted or rebuilt) and not the Microsoft
    Store stub in WindowsApps (it opens the Store instead of running).
    """
    candidates = []
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p:
            candidates.append(p)
    if not getattr(sys, "frozen", False):
        candidates.append(str(Path(sys.base_prefix) / "python.exe"))
    py = shutil.which("py")
    if py:
        r = _run([py, "-3", "-c", "import sys; print(sys.executable)"], timeout=20)
        if r.returncode == 0:
            candidates.append(r.stdout.strip())
    for c in candidates:
        low = c.lower()
        if "windowsapps" in low or f"{os.sep}.venv{os.sep}" in low or not Path(c).exists():
            continue
        r = _run([c, "-c", "import sys; print(sys.version_info >= (3, 10))"], timeout=20)
        if r.returncode == 0 and r.stdout.strip() == "True":
            return c
    return None


def install_server() -> Path:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(server_source(), INSTALLED_SERVER)
    return INSTALLED_SERVER


def mcp_add_args(python: str, model: str, context: int) -> list[str]:
    # The name goes first: -e is variadic and would swallow it as a value.
    return [
        "claude", "mcp", "add", MCP_NAME, "--scope", "user",
        "-e", f"LOCAL_WORKER_MODEL={model}",
        "-e", f"LOCAL_WORKER_CONTEXT={context}",
        "--", python, str(INSTALLED_SERVER),
    ]


def register(model: str = DEFAULT_MODEL, context: int = DEFAULT_CONTEXT) -> tuple[bool, str]:
    """Install the server file and (re)register it with Claude Code."""
    python = find_python()
    if not python:
        return False, "No Python 3.10+ found (a system install, not a .venv)."
    claude = shutil.which("claude")
    if not claude:
        return False, "`claude` is not on PATH."
    install_server()
    _run([claude, "mcp", "remove", "--scope", "user", MCP_NAME], timeout=60)
    args = mcp_add_args(python, model, context)
    args[0] = claude
    r = _run(args, timeout=60)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()
    return True, f"Registered {MCP_NAME} ({python} {INSTALLED_SERVER})"


def is_registered() -> bool:
    claude = shutil.which("claude")
    if not claude:
        return False
    r = _run([claude, "mcp", "get", MCP_NAME], timeout=60)
    return r.returncode == 0


def apply_ollama_env(context: int = DEFAULT_CONTEXT) -> list[str]:
    """Persist the Ollama server settings as user env vars (setx)."""
    done = []
    for key, value in ollama_server_env(context).items():
        r = _run(["setx", key, value], timeout=30)
        if r.returncode == 0:
            os.environ[key] = value
            done.append(f"{key}={value}")
    return done


def restart_ollama() -> bool:
    """Restart the Ollama tray app so it picks up new environment settings."""
    exe = ollama_exe()
    if not exe:
        return False
    for image in ("ollama app.exe", "ollama.exe"):
        _run(["taskkill", "/IM", image, "/F"], timeout=30)
    time.sleep(2)
    app = Path(exe).with_name("ollama app.exe")
    if app.exists():
        # Through Explorer, exactly as the user would start it. Started as our
        # own child, the tray app comes up but its `ollama serve` never does.
        # Explorer has already taken the setx values (setx broadcasts them).
        subprocess.Popen(["explorer.exe", str(app)])
    else:
        env = {**os.environ, **ollama_server_env(int(os.environ.get(
            "OLLAMA_CONTEXT_LENGTH", DEFAULT_CONTEXT)))}
        subprocess.Popen([exe, "serve"], env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=_NO_WINDOW)
    return True
