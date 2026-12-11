# Using the local Qwen model from other repos

A handoff for agents working in other repos (addr2plan first). It covers what is set up on
this machine, the three ways a repo can use it, and an addr2plan integration plan whose
call pattern has been checked against the live model.

## What is set up on this machine

| Piece | Value |
|---|---|
| Runtime | Ollama 0.40.21, per-user install, tray app starts at login |
| Model | `qwen3.8:27b` (Q4_K_M, 17 GB, vision + thinking), 100% in the RTX 3090's VRAM |
| Endpoint | `http://127.0.0.1:11434`, which serves the Anthropic Messages API at `/v1/messages` (tools, streaming, images) |
| Server settings (user env vars) | `OLLAMA_CONTEXT_LENGTH=65536`, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m` |
| Speed | ~115 tok/s generation on short prompts; ~1,100 tok/s prefill; ~5 s reload after 30 min idle |
| Claude Code integration | `local-worker` MCP server at user scope (every repo); see [local-worker.md](local-worker.md) |

Claude Manager's Ollama dot opens the setup and status dialog.

## Three ways a repo can use it

### 1. While coding: delegate from Opus (nothing to do per repo)

The `local-worker` MCP server is registered at user scope, so it is already available in
every repo, addr2plan included. In a new Claude Code session, ask Opus to delegate a task:

> Delegate to the local worker: …, test command `uv run pytest -q`, then review and merge.

The worker runs in its own git worktree with the internet blocked. In addr2plan, run it
from `backend/` or give it the backend test command, e.g.
`cd backend && uv run pytest -q`. See [local-worker.md](local-worker.md).

### 2. A whole Claude Code session on Qwen (direct evaluation)

- **Claude Manager:** pick **Local (Qwen)** in the Launch Tiled model picker.
- **Terminal:** `ollama launch claude --model qwen3.8:27b`
- **By hand (cmd):**
  ```
  set ANTHROPIC_BASE_URL=http://127.0.0.1:11434&& set ANTHROPIC_AUTH_TOKEN=ollama&& set ANTHROPIC_API_KEY=&& claude --model qwen3.8:27b
  ```

`ANTHROPIC_AUTH_TOKEN` takes precedence over your normal Claude login, so the session
reaches only Ollama.

### 3. An app's own LLM features (the addr2plan pattern)

Any code that shells out to `claude -p` can run on the local model by giving **that
subprocess** this environment. Nothing else in the command changes:

```python
LOCAL_MODEL = "qwen3.8:27b"
LOCAL_ENV = {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:11434",
    "ANTHROPIC_AUTH_TOKEN": "ollama",     # beats the operator's Claude login
    "ANTHROPIC_API_KEY": "",              # never send a real key to the local server
    "ANTHROPIC_MODEL": LOCAL_MODEL,
    "ANTHROPIC_DEFAULT_OPUS_MODEL": LOCAL_MODEL,    # aliases too, so background
    "ANTHROPIC_DEFAULT_SONNET_MODEL": LOCAL_MODEL,  # calls can't fall through
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": LOCAL_MODEL,   # to the cloud
    "CLAUDE_CODE_SUBAGENT_MODEL": LOCAL_MODEL,
}
subprocess.run([...claude -p ... "--model", LOCAL_MODEL ...], env={**os.environ, **LOCAL_ENV})
```

Pass `--model qwen3.8:27b` as well. The `modelUsage` keys in the JSON envelope name the
model that actually answered; check them to confirm a call stayed local.

For code that uses the Anthropic SDK directly, the equivalent is
`AsyncAnthropic(base_url="http://127.0.0.1:11434", api_key="ollama")`. Plain `messages.create`
with tools works (5/5 correct tool calls measured). **Not verified:** the structured-output
`messages.parse(..., output_format=...)` path. Prefer the CLI path or prompt-for-JSON until
that has been tested.

## addr2plan: integration plan

The call pattern below was checked on 2026-12-11. A script reproducing addr2plan's
`claude_code.build_args` / `_run` exactly ran against local Qwen: system prompt via
`--system-prompt-file`, prompt via stdin, `--setting-sources ""`, `--strict-mcp-config`,
`--no-session-persistence`, `--exclude-dynamic-system-prompt-sections`, JSON output.

| Call | Result |
|---|---|
| Text, JSON-schema answer (the `complete()` shape) | valid JSON, **4.1 s**, `modelUsage` = `qwen3.8:27b` only |
| Image via `--tools Read` (the `complete_with_image()` shape) | read the PNG and returned valid JSON with correct text from it, **24.2 s**, 2 turns, `qwen3.8:27b` only |

### Changes (all in `backend/src/addr2plan/systems/`)

1. **`llm.py`:** treat an `ollama:` prefix as "local model". Example:
   `ADDR2PLAN_MODEL_PHOTO=ollama:qwen3.8:27b`. Add `is_local(model) -> bool` and
   `local_name(model) -> str` (strips the prefix), and `OLLAMA_URL`
   (`ADDR2PLAN_OLLAMA_URL`, default `http://127.0.0.1:11434`).
2. **`claude_code.py`:**
   - `build_args`: pass `local_name(model)` to `--model`.
   - `_run`: when `is_local(model)`, call `create_subprocess_exec(..., env={**os.environ, **LOCAL_ENV})`
     with `LOCAL_ENV` as above. Otherwise leave the env untouched.
   - `last_usage`: set `total_cost_usd` to `0.0` for local calls. Claude Code prices
     unknown models from its own table and reported **$0.008** for a free local call, which
     would count against `ADDR2PLAN_LLM_DAILY_USD`.
3. **`claude.py` `_use_claude_code()`:** return `True` whenever the task's model is local.
   The API path's `messages.parse` + `output_format` is unverified against Ollama, and the
   CLI path already does prompt-for-JSON + Pydantic validation.
4. **`usage.py`:** log local calls with `backend="local"` and cost 0, so caps and reports
   separate free calls from paid ones.
5. **Tests** (`tests/test_claude_code.py`):
   - `build_args` strips the prefix.
   - `_run` passes `LOCAL_ENV` only for local models.
   - Local calls record cost 0.
   - `_use_claude_code()` forces the CLI path for local models.

   Mock the subprocess as the existing tests do. No live model is needed.

### Before switching a task to local

- **Measure quality on real data first.** Run the photo (nameplate) and chat eval sets on
  both models and compare. Speed and locality are proven; accuracy on addr2plan's own
  inputs is not.
- **Photo is the natural first candidate.** It's a high-volume, bounded extraction task.
  Chat quality is more visible to users.
- **Timeouts:** addr2plan's 180 s `_TIMEOUT_S` is ample when warm (4–24 s). A cold model
  load adds about 5 s, or up to about 45 s on the very first load after boot.
- **Throughput:** `OLLAMA_NUM_PARALLEL=1`, so concurrent requests queue. That's fine for
  one operator and not for a public deployment. The local model is a dev and operator-box
  option, not a hosted backend.
- **Fallback:** if Ollama is down, the local call fails fast (connection refused).
  Consider falling back to the cloud model and logging it, rather than failing the request.

## Checking that a call was local

- The JSON envelope's `modelUsage` keys contain only `qwen3.8:27b`.
- `%LOCALAPPDATA%\Ollama\server.log` gains a `POST "/v1/messages?beta=true"` line from
  127.0.0.1 for each request.
- `nvidia-smi` utilization rises during the call.
