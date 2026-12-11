"""Local Worker dialog: set up and check the local Qwen coding worker.

Opened from the Ollama dot in the toolbar. Walks through the whole chain:
Ollama installed and running, the model pulled, the server tuned for a long
context, the MCP server registered with Claude Code, and an end-to-end test
that delegates a real fix to the local model with the internet blocked.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout,
)

from src.core import local_worker_server as lws
from src.core import local_worker_setup as setup
from src.gui.widgets.log_output import LogOutput

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _Job(QThread):
    """Run one setup step off the UI thread, streaming progress lines."""
    progress = Signal(str)
    done = Signal(bool, str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            ok, msg = self._fn(self.progress.emit)
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        self.done.emit(ok, msg)


def _stream(args, emit) -> int:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    last = ""
    for raw in proc.stdout:
        # Progress bars redraw with \r; show only lines that changed.
        line = raw.strip().split("\r")[-1].strip()
        if line and line != last and "%" not in line[-6:]:
            emit(line)
        last = line
    return proc.wait()


def make_selftest_repo(root: Path) -> Path:
    """A tiny repo with one failing test, for the end-to-end check."""
    repo = root / "local-worker-selftest"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n"
        "    assert add(2, 3) == 5\n    assert add(-1, 1) == 0\n",
        encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=selftest", "-c", "user.email=selftest@localhost",
                  "commit", "-q", "-m", "Self-test fixture with a failing test"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True,
                       capture_output=True, creationflags=_NO_WINDOW)
    return repo


class LocalWorkerDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Local Worker (Ollama)")
        self.resize(640, 560)
        self._job: _Job | None = None

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Lets your Opus sessions hand routine coding tasks to a local model "
            "on this GPU. Opus stays in charge; each task runs in its own git "
            "worktree, and the result comes back as a branch for Opus to review."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QGridLayout()
        form.addWidget(QLabel("Model:"), 0, 0)
        self.model_edit = QLineEdit(settings.local_model or setup.DEFAULT_MODEL)
        form.addWidget(self.model_edit, 0, 1)
        form.addWidget(QLabel("Context:"), 1, 0)
        self.ctx_combo = QComboBox()
        for label, value in (("32K", 32768), ("64K (recommended)", 65536)):
            self.ctx_combo.addItem(label, value)
        self.ctx_combo.setCurrentIndex(1)
        form.addWidget(self.ctx_combo, 1, 1)
        layout.addLayout(form)

        self.status_label = QLabel("Checking...")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.RichText)
        layout.addWidget(self.status_label)

        row1 = QHBoxLayout()
        row2 = QHBoxLayout()
        self.buttons = []
        for row, label, slot, tip in (
            (row1, "Install Ollama", self._install, "winget install Ollama.Ollama (per user, no admin)"),
            (row1, "Pull Model", self._pull, "ollama pull <model>"),
            (row1, "Tune Server", self._tune,
             "Set context length, flash attention and a q8_0 KV cache as user "
             "environment variables, then restart Ollama"),
            (row2, "Register with Claude Code", self._register,
             "claude mcp add --scope user local-worker ..."),
            (row2, "Run Self-Test", self._selftest,
             "Delegate a real bug fix to the local model with the internet "
             "blocked, and check that the server-run test passes"),
            (row2, "Refresh", self._refresh, "Re-check status"),
        ):
            b = QPushButton(label)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            row.addWidget(b)
            self.buttons.append(b)
        layout.addLayout(row1)
        layout.addLayout(row2)

        self.log = LogOutput()
        self.log.setMaximumHeight(16777215)
        layout.addWidget(self.log, 1)

        self._refresh()

    # --- plumbing ---------------------------------------------------------

    def _model(self) -> str:
        return self.model_edit.text().strip() or setup.DEFAULT_MODEL

    def _start(self, fn, on_done=None):
        if self._job is not None and self._job.isRunning():
            self.log.log_info("Another step is still running")
            return
        self.settings.local_model = self._model()
        self.settings.save()
        for b in self.buttons:
            b.setEnabled(False)
        self._job = _Job(fn, self)
        self._job.progress.connect(self.log.log_info)
        self._job.done.connect(lambda ok, msg: self._finished(ok, msg, on_done))
        self._job.start()

    def _finished(self, ok: bool, msg: str, on_done):
        (self.log.log_ok if ok else self.log.log_err)(msg)
        for b in self.buttons:
            b.setEnabled(True)
        if on_done:
            on_done()

    def closeEvent(self, event):
        if self._job is not None and self._job.isRunning():
            self._job.wait(100)  # a long pull keeps running; nothing to clean up
        super().closeEvent(event)

    # --- status -----------------------------------------------------------

    def _refresh(self):
        model = self._model()

        def check(emit):
            s = lws.tool_status({"model": model})
            s["registered"] = setup.is_registered()
            s["ollama_exe"] = setup.ollama_exe()
            self._last_status = s
            return True, "Status checked"
        self._start(check, self._show_status)

    def _show_status(self):
        s = getattr(self, "_last_status", None)
        if not s:
            return
        o, g = s["ollama"], s.get("gpu")

        def mark(flag):
            return ('<span style="color:#4ec963">yes</span>' if flag
                    else '<span style="color:#f44747">no</span>')
        loaded = o.get("loaded") or []
        load_txt = ", ".join(
            f"{m['name']} {m['vram_gb']}/{m['size_gb']} GB in VRAM ({m['gpu_percent']}%)"
            f", ctx {m.get('context_length')}" for m in loaded) or "nothing loaded"
        lines = [
            f"Ollama installed: {mark(s.get('ollama_exe'))}"
            f" &nbsp; running: {mark(o.get('reachable'))} {o.get('version', '')}",
            f"Model {o['model']} pulled: {mark(o.get('model_pulled'))} &nbsp; {load_txt}",
            f"Registered with Claude Code: {mark(s.get('registered'))}",
        ]
        if g:
            lines.append(f"GPU: {g['name']}, {g['memory_used_mb']}/{g['memory_total_mb']} MB used")
        if s.get("open_worktrees"):
            lines.append(f"Open worker worktrees: {len(s['open_worktrees'])}")
        self.status_label.setText("<br>".join(lines))

    # --- steps ------------------------------------------------------------

    def _install(self):
        def step(emit):
            if setup.ollama_exe():
                return True, "Ollama is already installed"
            code = _stream(["winget", "install", "-e", "--id", "Ollama.Ollama",
                            "--accept-package-agreements",
                            "--accept-source-agreements",
                            "--disable-interactivity"], emit)
            return code == 0, f"winget exited with {code}"
        self._start(step, self._refresh)

    def _pull(self):
        model = self._model()

        def step(emit):
            exe = setup.ollama_exe()
            if not exe:
                return False, "Install Ollama first"
            emit(f"Pulling {model} (about 17 GB for qwen3.8:27b)...")
            code = _stream([exe, "pull", model], emit)
            return code == 0, f"Pulled {model}" if code == 0 else f"ollama pull exited with {code}"
        self._start(step, self._refresh)

    def _tune(self):
        ctx = self.ctx_combo.currentData()

        def step(emit):
            for line in setup.apply_ollama_env(ctx):
                emit(f"set {line}")
            emit("Restarting Ollama...")
            if not setup.restart_ollama():
                return False, "Ollama not found"
            import time
            for _ in range(30):
                time.sleep(1)
                if lws.ollama_state().get("reachable"):
                    return True, "Ollama restarted with the new settings"
            return False, "Ollama did not come back within 30 s"
        self._start(step, self._refresh)

    def _register(self):
        model, ctx = self._model(), self.ctx_combo.currentData()

        def step(emit):
            ok, msg = setup.register(model, ctx)
            if ok:
                emit("New Claude Code sessions will see the local-worker tools.")
            return ok, msg
        self._start(step, self._refresh)

    def _selftest(self):
        model, ctx = self._model(), self.ctx_combo.currentData()

        def step(emit):
            python = setup.find_python()
            if not python:
                return False, "No Python 3.10+ found for the test command"
            lws.CONTEXT_TOKENS = ctx
            root = Path(tempfile.mkdtemp(prefix="cm-selftest-"))
            repo = make_selftest_repo(root)
            emit(f"Delegating a bug fix to {model} (first run loads the model)...")
            r = lws.tool_run_task({
                "task": "test_calc.py fails: add() in calc.py returns the wrong "
                        "result. Fix add() so the tests pass. Do not edit the test.",
                "repo_path": str(repo), "role": "debug", "model": model,
                "test_command": f'"{python}" -c "import test_calc; test_calc.test_add(); print(\'tests passed\')"',
                "max_turns": 15, "timeout_minutes": 15,
            })
            emit(json.dumps({k: r.get(k) for k in (
                "status", "duration_s", "models_that_answered", "files_changed",
                "tests", "locality")}, indent=1))
            if r.get("worktree"):
                lws.tool_discard_worktree({"worktree": r["worktree"], "delete_branch": True})
            shutil.rmtree(root, ignore_errors=True)
            tests_ok = (r.get("tests") or {}).get("passed")
            answered = r.get("models_that_answered") or []
            local_only = answered and all(m == model for m in answered)
            if tests_ok and local_only:
                return True, (f"Self-test passed: {model} fixed the bug in "
                              f"{r.get('duration_s')} s with the internet blocked")
            return False, f"Self-test failed: status={r.get('status')} error={r.get('error', '')}"
        self._start(step, self._refresh)
