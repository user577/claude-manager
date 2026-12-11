# Local worker: Opus delegates routine coding to Qwen on the local GPU

Opus stays the model of every Claude Code session. A `local-worker` MCP server, registered
at user scope, gives each session three tools. `run_task` hands a scoped coding task to
`qwen3.8:27b` running in Ollama on the RTX 3090. The worker does the task in its own git
worktree and branch, and returns a JSON report. Opus reviews the branch and decides whether
to merge it.

```
Opus session (cloud)                    local-worker MCP server (python, stdio)
  │ run_task(task, repo, role, tests) ─►  git worktree add  …/worktrees/<repo>-<run>  -b local-worker/<run>
  │                                       claude -p --bare --model qwen3.8:27b   (headless child)
  │                                          └─► http://127.0.0.1:11434/v1/messages ─► Ollama ─► RTX 3090
  │                                       git commit on the branch; run test_command itself
  │ ◄── JSON: status, report, files, diffstat, tests, locality, branch
  │ git diff / review / merge --squash
  │ discard_worktree(worktree)
```

Two related guides:
- To run a whole session on Qwen, pick **Local (Qwen)** in the Launch Tiled model picker.
- For other repos, including an app's own LLM features (addr2plan), see
  [local-model-integration.md](local-model-integration.md).

## Why it is built this way

- **A subagent cannot do this.** A subagent's `model:` field picks a model ID on the
  session's own endpoint, which is `api.anthropic.com`, so it cannot point at Ollama.
  Pointing the whole session at Ollama would replace Opus. A separate headless
  `claude -p` process with its own environment is the simplest way to put a different
  endpoint behind a tool call. It also gives the worker Claude Code's own file, edit and
  shell tools, with no custom agent loop to maintain.
- **Ollama speaks Claude Code's API natively.** Since Ollama 0.14 it serves the Anthropic
  Messages API at `/v1/messages`, including tool calling, so no translation proxy is needed.
- **The server is one stdlib-only Python file**
  ([`src/core/local_worker_server.py`](../src/core/local_worker_server.py)). It runs under
  any Python 3.10+ and has no dependencies to break.

## Guarantees and how each is enforced

| Guarantee | Mechanism |
|---|---|
| Opus remains the orchestrator | Nothing about the main session changes; the worker is only a tool it may call. |
| Worker requests run locally, never at Anthropic | `--bare` (never reads the Claude OAuth login or keychain); `ANTHROPIC_BASE_URL=http://127.0.0.1:11434`; the only credential is `ANTHROPIC_API_KEY=ollama`; every model alias maps to the local model; `HTTPS_PROXY` points at a dead port (`127.0.0.1:9`), so any internet request fails while localhost works. |
| Workers don't overwrite each other or you | Each run gets a new worktree under `%LOCALAPPDATA%\ClaudeManager\worktrees\` and a new branch `local-worker/<role>-<time>-<id>`. Your checkout is never touched. |
| Test results are real | With `test_command` set, the server runs the tests itself in the worktree and reports the exit code and output. It doesn't rely on what the model says. |
| Nothing is lost on failure | Whatever the worker left is committed on its branch, even after a timeout. The full stdout and stderr go to `%LOCALAPPDATA%\ClaudeManager\local-worker\runs\<run>.json`. |
| No recursion, no cloud tools | `--strict-mcp-config` with no servers; only `Read, Edit, Write, Glob, Grep, Bash` are enabled. |
| No destructive or outward actions | Denied: `git push/remote/worktree/checkout/switch/reset/rebase/commit`, `gh`, `rm -rf`, `curl/wget`, and similar. Committing is done by the server; merging is Opus's job. |
| Opus approves the final result | The worker only produces a branch. Merging happens in the Opus session, after review. |

## Tools

| Tool | Purpose |
|---|---|
| `status` | Ollama up? Model pulled and loaded? VRAM split (`gpu_percent`), GPU memory, open worker worktrees. |
| `run_task` | `task`, `repo_path` (required); `role` = `implement` / `debug` / `test`; `base_ref` (default `HEAD`); `test_command`; `max_turns` (40); `timeout_minutes` (30); `allow_network` (false); `model`. |
| `discard_worktree` | Remove a worker worktree after merge or rejection; `delete_branch` optional. Refuses any path outside the worker root. |

The server also sends MCP `instructions` that tell Opus when delegation fits and when it
doesn't: routine, well-specified work goes to the worker; design, security-sensitive code
and anything that can't be judged from a diff stay with Opus. Several `run_task` calls in
one turn run in parallel.

**Note:** the worker sees only committed work. Uncommitted changes in your checkout are not
in its worktree (the result flags `note_uncommitted_in_repo`).

## Setup (Claude Manager does all of it)

Click the Ollama dot in the toolbar to open **Local Worker (Ollama)**:

1. **Install Ollama:** `winget install Ollama.Ollama` (per user, no admin).
2. **Pull Model:** `ollama pull qwen3.8:27b` (17 GB, Q4_K_M; needs Ollama 0.32.12+).
3. **Tune Server:** sets user environment variables, then restarts the Ollama tray app:

   | Variable | Value | Why |
   |---|---|---|
   | `OLLAMA_CONTEXT_LENGTH` | `65536` | Claude Code's system prompt and tools take several thousand tokens; 16K leaves too little room for real work |
   | `OLLAMA_FLASH_ATTENTION` | `1` | Required for a quantized KV cache |
   | `OLLAMA_KV_CACHE_TYPE` | `q8_0` | Halves the KV cache's VRAM |
   | `OLLAMA_NUM_PARALLEL` | `1` | One request at a time, so the context isn't split in two |
   | `OLLAMA_KEEP_ALIVE` | `30m` | Keeps the model loaded between delegations |

4. **Register with Claude Code:** copies the server to
   `%LOCALAPPDATA%\ClaudeManager\local-worker\server.py`, then runs
   `claude mcp add local-worker --scope user -e LOCAL_WORKER_MODEL=… -e LOCAL_WORKER_CONTEXT=… -- <python> <server.py>`.
5. **Run Self-Test:** delegates a real bug fix in a throwaway repo with the internet
   blocked. It passes only if the server-run test passes and the only model that answered
   was the local one.

Manual equivalent: `claude mcp get local-worker` shows the registration;
`claude mcp remove local-worker -s user` undoes it.

## Benchmarks (RTX 3090 24 GB, 128 GB RAM, Ollama 0.40.21, measured 2026-12-11)

`qwen3.8:27b` (Q4_K_M, 17 GB). Warm runs; the very first load from a cold disk took 43 s.

| | 32K context | 64K context |
|---|---|---|
| Model load (warm disk) | 4.9–5.2 s | 5.4–5.5 s |
| Resident size / in VRAM | 16.94 / 16.94 GB (100% GPU) | 17.24 / 17.24 GB (100% GPU) |
| GPU memory added | ~18.6 GB | ~19.2–19.7 GB |
| Time to first token, short prompt | 0.14–0.15 s | 0.15 s |
| Generation, short prompt | 121 tok/s | 114–117 tok/s |
| Prefill, 16.3K-token prompt | 697–1190 tok/s | 1088–1130 tok/s |
| Time to first token after 16.3K prompt | 13.8–23.5 s | 14.5–15.0 s |
| Generation after 16.3K prompt | 62 tok/s | 62 tok/s |

64K fits fully in VRAM, costs about 1 GB more than 32K, and runs at the same speed, so it
is the default. No CPU offload at either size. Tool calling through `/v1/messages`: 5/5
requests returned a correct `tool_use` block.

Other GPU users (games, SolidCraft, browsers) share the remaining ~5 GB. If they push the
model partly out of VRAM, `status` shows `gpu_percent` below 100 and generation slows
sharply.

End-to-end self-test: Qwen found and fixed a planted bug in 7 turns and 15 s. The
server-run test passed, the GPU ran at up to 99% for the duration, and the only model in
Claude Code's own usage record was `qwen3.8:27b`.

## How to prove a run was local

Each `run_task` result carries a `locality` block and `models_that_answered`. To check
independently:

- **Ollama's request log:** every worker call appears as
  `POST "/v1/messages?beta=true"` from 127.0.0.1 in `%LOCALAPPDATA%\Ollama\server.log`.
- **GPU:** `nvidia-smi` utilization rises for the duration of the run.
- **Network:** the worker's internet is blocked by the dead proxy, so a cloud call could
  not have succeeded.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Ollama not reachable` | Start the Ollama app; the server also tries `ollama serve` itself. |
| `model … is not pulled` | Pull Model in the dialog, or `ollama pull qwen3.8:27b`. |
| Pull ends in `digest mismatch` | Ollama discards the bad blob. Pull again: on this machine the third attempt verified (hardware checks were clean). |
| Tray app runs but the server never answers after Tune Server | The app must be started as Explorer starts it; the dialog does this. By hand: quit Ollama from the tray and start it from the Start menu. |
| Worker is slow or weak on a task | Narrow the task: name files and functions and give acceptance criteria. Or have Opus do it. |
| `gpu_percent` < 100 | Close GPU-heavy apps, or drop to 32K context (Tune Server). |
| Leftover worktrees | `status` lists them; `discard_worktree`, or `git worktree prune` in the repo. |

## Recovery

A crash or interruption never touches your checkout. The worker's partial work is on its
`local-worker/*` branch. The run log in `local-worker\runs\` has the full transcript. Opus
can review and merge the partial branch, or rerun the task with a narrower scope.
