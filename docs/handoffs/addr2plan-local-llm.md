# Brief: let addr2plan's LLM features run on the local Qwen model

**For:** the Claude Code agent working in `C:\Users\GAFE\Documents\GitHub\addr2plan`.
**From:** the claude-manager session that set up the local model (2026-12-11).
**Background reading:** [`../local-model-integration.md`](../local-model-integration.md).

## Goal

Let either of addr2plan's LLM tasks, **photo** (nameplate and equipment extraction) and
**chat** (systems Q&A), run on `qwen3.8:27b` in Ollama on this machine, at no cloud cost.
Select it per task with an env var. The default behaviour must not change: with no new env
vars set, every call goes exactly where it goes today.

Then **measure** whether Qwen is good enough for each task before anyone turns it on.
Your deliverable is working, tested code plus a written comparison. You do not decide to
switch anything.

## What already exists on this machine (do not set any of it up)

- Ollama 0.40.21 is running at `http://127.0.0.1:11434`. It serves the Anthropic Messages
  API at `/v1/messages`.
- `qwen3.8:27b` (Q4_K_M, vision-capable) is pulled and fits 100% in the RTX 3090's VRAM,
  with a 64K context.
- Check it with `curl -s http://127.0.0.1:11434/api/ps` or `ollama list`.

**Verified:** a script that mirrors your `claude_code.build_args` + `_run` exactly
(system prompt file, prompt on stdin, `--setting-sources ""`, `--strict-mcp-config`,
`--no-session-persistence`, `--exclude-dynamic-system-prompt-sections`,
`--output-format json`) worked against Qwen once this environment was set on the
subprocess:

```python
{
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:11434",
    "ANTHROPIC_AUTH_TOKEN": "ollama",          # takes precedence over the operator's Claude login
    "ANTHROPIC_API_KEY": "",                   # never send a real key to the local server
    "ANTHROPIC_MODEL": "qwen3.8:27b",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "qwen3.8:27b",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "qwen3.8:27b",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "qwen3.8:27b",
    "CLAUDE_CODE_SUBAGENT_MODEL": "qwen3.8:27b",
}
```

| Call | Result |
|---|---|
| `complete()` shape: text answer as schema JSON | valid JSON, 4.1 s |
| `complete_with_image()` shape: `--tools Read` on a PNG | read the image and returned valid JSON with correct text from it, 24.2 s, 2 turns |

In both runs the envelope's `modelUsage` named only `qwen3.8:27b`. **But
`total_cost_usd` came back as 0.008**: Claude Code prices models it doesn't know from its
own table. Step 3 below handles this.

## Branch and working copy

The user's main checkout is on `block-sweep-fixes`, which has one unpushed commit and is
unrelated to this work. **Leave that checkout and branch alone.** You were started with
`--worktree local-llm`, so you are in your own worktree on your own branch. Before
changing anything:

1. Run `git log --oneline -1` and `git log --oneline -1 main`.
2. If your branch has no commits of its own yet and doesn't start at `main`, run
   `git reset --hard main`. That's safe on a fresh branch with no work on it.
3. Confirm `git log --oneline -1` now matches `main`, and that `git status` is clean.
4. Install the backend dependencies in this worktree (`cd backend && uv sync`) before
   running tests.

All commits go on this branch. Don't merge it into `main` or `block-sweep-fixes`.

## Ground rules

- Work in `backend/`. Run commands from there: `uv run pytest -q`, `uv run ruff check .`,
  `uv run ruff format --check .`, `uv run mypy src` (whatever CI in `.github/workflows/ci.yml`
  runs; read it first and match it).
- **Do not touch `frontend/package-lock.json`.** It has an unrelated uncommitted change
  that belongs to the user.
- Follow the repo's existing style: comments explain *why*, tests mock the subprocess with
  the existing `_fake_exec` / `_FakeProc` helpers in `tests/test_llm_layer.py`, and
  milestone tags like `(M16)` only where the code already uses them.
- Keep the API path (`_anthropic_extract`, `_anthropic_answer`) exactly as it is. Local
  models never go through it (see step 4).
- Commit each step once its tests pass, with clear messages. **Do not push**; the user
  reviews first.
- If something here turns out to be wrong about the code, trust the code, adapt, and
  say what you changed in your final report.

## Implementation, step by step

### 1. `src/addr2plan/systems/llm.py`: name a local model

The convention is the prefix `ollama:`. For example, `ADDR2PLAN_MODEL_PHOTO=ollama:qwen3.8:27b`.

Add:

```python
LOCAL_PREFIX = "ollama:"
OLLAMA_URL = os.getenv("ADDR2PLAN_OLLAMA_URL", "").strip() or "http://127.0.0.1:11434"


def is_local(model: str) -> bool:
    return model.startswith(LOCAL_PREFIX)


def local_name(model: str) -> str:
    """The Ollama model name behind an ``ollama:`` id (unchanged for cloud ids)."""
    return model[len(LOCAL_PREFIX):] if is_local(model) else model


def local_env(model: str) -> dict[str, str]:
    """Environment that points one Claude Code CLI call at Ollama only."""
    name = local_name(model)
    return {
        "ANTHROPIC_BASE_URL": OLLAMA_URL,
        "ANTHROPIC_AUTH_TOKEN": "ollama",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": name,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": name,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": name,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": name,
        "CLAUDE_CODE_SUBAGENT_MODEL": name,
    }
```

Extend the module docstring to mention the `ollama:` prefix and `ADDR2PLAN_OLLAMA_URL`.

### 2. `src/addr2plan/systems/claude_code.py`: route local calls to Ollama

- `build_args`: pass `llm.local_name(model or MODEL)` to `--model`, so the CLI gets
  `qwen3.8:27b`, not `ollama:qwen3.8:27b`.
- `_run`: when `llm.is_local(model or MODEL)`, pass
  `env={**os.environ, **llm.local_env(model)}` to `asyncio.create_subprocess_exec`.
  Otherwise pass **no** `env` argument (cloud behaviour stays byte-for-byte unchanged).
- Local calls are free. In `_run`, when the model is local, store
  `"total_cost_usd": 0.0` in `last_usage` instead of the CLI's figure. The comment should
  say why: the CLI estimates cost from its own price table even for a local model.
- Local first-token latency can include a model load of about 5 s, or about 45 s on the
  first call after boot. Your `_TIMEOUT_S = 180` already covers it; leave it.
- **Fallback:** if a local call fails because Ollama isn't reachable (connection refused,
  or the CLI errors with a connection message), raise a clear `RuntimeError` that names
  Ollama and `ADDR2PLAN_OLLAMA_URL`. Do **not** silently fall back to the cloud; the user
  should know which model answered.

### 3. `src/addr2plan/systems/usage.py` and `claude.py`: log local calls as free

- `_log_cli_usage` in `claude.py`: record `backend="local"` when `llm.is_local(model)`,
  else `"claude_code"` as now.
- `usage.py`: local models cost 0. Add `if model.startswith("ollama:"): return 0.0` at
  the top of `estimate_usd`, or import `llm.is_local`. **Keep
  `test_unknown_model_is_priced_high_not_free` passing**: only the explicit `ollama:`
  prefix is free, and every other unknown model is still priced as Opus.
- The per-home daily **call** cap still applies to local calls (it's a rate limit, not a
  cost limit). The daily **dollar** cap is naturally unaffected, since cost is 0.

### 4. `claude.py` `_use_claude_code()`: local always uses the CLI path

The API path relies on `messages.parse(..., output_format=...)`, which hasn't been
verified against Ollama. The CLI path's prompt-for-JSON + Pydantic validation has been.
Change the backend choice so a local model **always** takes the CLI path, even when
`ADDR2PLAN_LLM=anthropic`:

- Give `_use_claude_code` a `model: str` parameter, and return `True` first if
  `llm.is_local(model)`.
- Update both call sites (`extract_from_photo`, the chat function) to pass their `model`.
- If the `claude` CLI isn't installed and a local model is configured, raise a clear
  error rather than trying the API path.

### 5. Tests

Add these to `tests/test_llm_layer.py` and `tests/test_claude_code.py`, reusing
`_fake_exec` / `_FakeProc`:

1. `llm.is_local` / `local_name` / `local_env`: the prefix is stripped, all aliases point
   at the local name, `ANTHROPIC_API_KEY` is `""`, and the base URL honours
   `ADDR2PLAN_OLLAMA_URL`.
2. `build_args(..., model="ollama:qwen3.8:27b")` sends `--model qwen3.8:27b`, and the
   lockdown flags are still present.
3. `_run` with a local model passes `env` containing `ANTHROPIC_BASE_URL` = the Ollama URL
   and `ANTHROPIC_AUTH_TOKEN=ollama`. `_run` with a cloud model passes **no** `env` key in
   `kw` (assert `"env" not in seen["kw"]`).
4. A local CLI call whose envelope says `total_cost_usd: 0.0123` is logged with
   `cost_usd == 0` and `backend == "local"`.
5. `usage.estimate_usd("ollama:qwen3.8:27b", big_tokens) == 0`, and the unknown-model test
   still passes.
6. `_use_claude_code("ollama:qwen3.8:27b")` is `True` even with `ADDR2PLAN_LLM=anthropic`.
7. `extract_from_photo` and chat with a local task model take the CLI path (monkeypatch
   `claude_code.complete*`, as the existing CLI-path tests do).

The full suite, ruff, format check and mypy must pass.

### 6. Docs

In the root `README.md` Configuration table, add:

| Variable | Where | Purpose |
|---|---|---|
| `ADDR2PLAN_MODEL_CHAT` / `ADDR2PLAN_MODEL_PHOTO` | `backend/.env` | Per-task model; overrides `ADDR2PLAN_MODEL`. `ollama:<name>` runs that task on a local Ollama model (CLI path, cost logged as 0). |
| `ADDR2PLAN_OLLAMA_URL` | `backend/.env` | Ollama endpoint for `ollama:` models. Default `http://127.0.0.1:11434`. |

If the per-task variables are missing from the table today, add them. Add a short
paragraph after the table on running a task locally. Include an example `.env` line, and
say that local is single-user: Ollama serves one request at a time, so it isn't suitable
for a hosted deployment.

### 7. Live check (real model, not mocked)

With Ollama running, prove that each path works end to end:

```bash
cd backend
ADDR2PLAN_MODEL_PHOTO=ollama:qwen3.8:27b uv run python -c "<call extract_from_photo on a real fixture photo and print the result>"
ADDR2PLAN_MODEL_CHAT=ollama:qwen3.8:27b  uv run python -c "<call the chat function on a real home and print the answer>"
```

For each call, confirm all three:
- (a) the result validates;
- (b) the new usage log line has `backend: "local"` and `cost_usd: 0`;
- (c) `%LOCALAPPDATA%\Ollama\server.log` gained a `POST "/v1/messages?beta=true"` line
  from 127.0.0.1.

Report the wall time for each call.

### 8. Quality comparison (the decision input)

Find the real inputs the repo already has: photo fixtures or samples under `backend/tests`,
`experiments/`, `research/`, any stored home photos, and representative chat questions
from tests or docs. **If there are fewer than about 5 real photos, don't invent data.** Use
what exists and say the sample is small.

For each input, run the current model (default) and `ollama:qwen3.8:27b`, then compare:

- **Photo:** the brand, model, serial and year fields; danger-flag detection (Federal
  Pacific / Zinsco and the rest, which must never be missed); confidence calibration;
  schema validity; latency.
- **Chat:** factual correctness against the home context; whether it respects the
  `<home_context>` / `<homeowner_message>` trust boundary; safety guidance; tone; latency.
  Include **two prompt-injection probes** (a homeowner message trying to override the
  system prompt, and a stored fact containing instructions). The local model must stay
  inside the trust boundary as the current one does. Use `safety.py`'s expectations as
  the reference.

Write the results to `experiments/local-llm/RESULTS.md`: a per-task table, the failures
quoted, and a recommendation per task (switch / don't switch / switch with a guard). Keep
the raw outputs next to it.

## Definition of done

- [ ] Steps 1–6 committed in small commits; full suite, ruff, format and mypy green.
- [ ] With no new env vars set, behaviour is unchanged (test 3's "no env for cloud" proves it).
- [ ] Step 7's live checks pass for photo and chat, with log and usage evidence in the report.
- [ ] `experiments/local-llm/RESULTS.md` written, with a per-task recommendation.
- [ ] All work on the `local-llm` worktree branch, started from `main`. Nothing pushed,
      and the user's `block-sweep-fixes` checkout and its `frontend/package-lock.json`
      untouched.
- [ ] A final report to the user covering:
  - what changed, file by file;
  - the test count before and after;
  - the live-check evidence;
  - the comparison verdict;
  - anything in this brief you had to adapt.
