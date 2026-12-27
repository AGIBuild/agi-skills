# Target CLI Adapters, Schemas & Gotchas

## Contents
1. [Target Comparison Matrix](#1-target-comparison-matrix)
2. [Verified Output Schemas](#2-verified-output-schemas)
3. [Permission & Sandbox Profiles](#3-permission--sandbox-profiles)
4. [Troubleshooting & Recovery](#4-troubleshooting--recovery)

---

## 1. Target Comparison Matrix

| Target (`--target`) | Binary | Session Creation & Resume | Native Output Format | Native Tool Deny |
| --- | --- | --- | --- | --- |
| `cursor` | `cursor-agent` | `create-chat` -> `--resume <chatId>` | Single JSON object (`type: "result"`) | None (use `--read-only` or hooks) |
| `copilot` | `copilot` | Auto UUID in `session.start` / `result` -> `--resume <uuid>` | JSONL stream (`session.start`, `assistant.message`, `result`) | `--deny-tool <rule>` (repeatable) |
| `claude` | `claude` | Auto `session_id` in `result` -> `--resume <session_id>` | Single JSON object (`type: "result"`) | `--disallowedTools <csv>` |
| `codex` | `codex` | `exec --json` -> `thread.started.thread_id` -> `exec resume <id>` | JSONL stream (`thread.started`, `item.completed`, `turn.completed`) | None (use `--sandbox read-only` or hooks) |

### Why Not `code chat` for Copilot?
VS Code's CLI (`code chat -m agent -r "<prompt>"`) injects text into an open VS Code window, but exits immediately without returning the model's answer to `stdout` and without exposing turn-completion markers. Use `--target copilot` (GitHub Copilot CLI) for reliable closed-loop automation.

---

## 2. Verified Output Schemas

### Normalized `agent_controller.py send` Output
All targets are normalized onto the same JSON contract on `stdout`:

```json
{
  "ok": true,
  "target": "copilot",
  "transport": "headless",
  "workspace": "/abs/path/to/repo",
  "session_id": "fa6702f3-b2fb-4a05-9b9e-c5aede1a7548",
  "created_session": false,
  "reply": "Assistant text reply...",
  "truncated": false,
  "duration_ms": 18240,
  "exit_code": 0,
  "model": "mai-code-2-flash",
  "usage": {}
}
```

### Target-Specific Nuances Handled Automatically
- **Cursor (`cursor-agent`):** Runs `cursor-agent create-chat` before Turn 1 so the chat ID is known even if Turn 1 times out, then passes `-p --output-format json --resume <id> --workspace <dir> --trust`.
- **Copilot (`copilot`):** Parses JSONL line-by-line, extracts `sessionId` from `session.start.data.sessionId` or `result.sessionId`, prefers the final `assistant.message` with `data.phase == "final_answer"` (falling back to last non-empty `assistant.message` or concatenated `assistant.message_delta`), and passes `--no-ask-user` + `stdin=DEVNULL` to prevent interactive hangs.
- **Claude (`claude`):** Runs in `cwd=<workspace>` with `-p <prompt> --output-format json` and `--resume <session_id>`.
- **Codex (`codex`):** Uses `codex exec --json -C <workspace>` on Turn 1 and `codex exec resume <thread_id> --json` on Turn 2+, reading `thread_id` from `thread.started` and final text from `item.completed` (`item.type == "agent_message"`).

---

## 3. Permission & Sandbox Profiles

### Profile A: Safe Probe / Read-Only Analysis (Recommended Default)
Pass `--read-only`:
- `cursor` -> `--mode ask`
- `copilot` -> `--deny-tool shell --deny-tool write`
- `claude` -> `--permission-mode plan`
- `codex` -> `--sandbox read-only`

### Profile B: Scoped Autonomous Execution (Write-Guarded)
When driving workflows (such as Product Harness or local artifact generation) that must edit local files but must **never** write to external systems:
- **Copilot:** Combine `--allow-all` with explicit `--deny-tool` rules (Copilot evaluates `--deny-tool` with precedence over `--allow-all-tools`):
  ```bash
  python3 scripts/agent_controller.py send \
    --target copilot \
    --workspace /path/to/workspace \
    --allow-all \
    --deny-tool 'mcp:confluence*' \
    --deny-tool 'mcp:github*create*' \
    --prompt-file /tmp/turn1.txt
  ```
- **Cursor:** Combine `--allow-all --approve-mcps` with a workspace `PreToolUse` guard hook when external MCP writes must be hard-blocked.
- **Claude:** Combine `--allow-all` with `--deny-tool` (forwarded to `--disallowedTools`).

---

## 4. Troubleshooting & Recovery

| Symptom | Root Cause | Fix |
| --- | --- | --- |
| `exit_code: 2` (`timed out after 240s`) on Copilot | Slow MCP server initialization (built-in or `~/.copilot/mcp-config.json`) or complex multi-tool turn | Pass `--disable-builtin-mcps` and repeatable `--disable-mcp-server <name>` for unused MCPs, or raise `--timeout 360`. |
| Copilot `--resume` fails or starts fresh session | Passed human session name instead of UUID | Always pass the exact UUID returned in `session_id` from Turn 1. |
| `Target CLI '...' not found on PATH` | Binary installed outside default PATH or not installed | Run `discover` to see installed CLIs; install the target CLI or switch `--target`. |
| Auth error (`not logged in` / 401) | Target CLI has no active login token | Have the user authenticate interactively once (`cursor-agent login`, `copilot login`, `claude login`, `codex login`). |
| Reply truncated in `stdout` | Reply exceeded `--max-reply-chars` (default `24000`) | Read the full file path reported in `reply_file`, or pass `--output-file <path>` / `--max-reply-chars 0`. |
